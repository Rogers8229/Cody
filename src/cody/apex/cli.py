"""`cody apex ...` — the $150 APEX-MICRO desk, paper trading only.

    cody apex analyze <address> [--chain solana|base]   full pipeline + memo + JSON
    cody apex analyze --snapshot intel.json              replay a saved snapshot
    cody apex scan [--limit 5]                           top setups from DexScreener
    cody apex review                                     run the Judge on paper positions
    cody apex snapshot <address> --out intel.json        save fetched data
    cody apex collect                                    download real candles
    cody apex backtest [--synthetic]                     replay them through the desk
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import feeds
from .config import ApexConfig, ApexConfigError
from .backtest import VARIANTS, calibration, run_backtest, write_outputs
from .history import (collect_geckoterminal, dataset_addresses, load_datasets,
                      synthetic_tokens)
from .intel import TokenIntel
from .judge import judge_tick
from .ledger import Ledger
from .pipeline import Decision, analyze, decision_matrix, trade_memo

DEFAULT_CONFIG = "config/apex.yaml"
DEFAULT_LEDGER = "outputs/apex_ledger.json"
DEFAULT_DATA = "outputs/apex_data/solana.json.gz"


def _cfg(args) -> ApexConfig:
    path = args.apex_config
    if path == DEFAULT_CONFIG and not Path(path).exists():
        path = None
    return ApexConfig.load(path)


def _intel(args, cfg: ApexConfig) -> TokenIntel:
    if args.snapshot:
        intel = TokenIntel.from_dict(json.loads(Path(args.snapshot).read_text()))
    else:
        if not args.address:
            raise SystemExit("give a token address or --snapshot")
        intel = feeds.build_intel(args.chain, args.address, cfg.leaders)
    if getattr(args, "sentiment", None):
        intel.merge_sentiment(json.loads(Path(args.sentiment).read_text()))
    return intel


def cmd_analyze(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger.load(args.ledger, cfg.bankroll.start_usd)
    intel = _intel(args, cfg)
    d = analyze(intel, cfg, balance=ledger.balance(), cash=ledger.cash)
    matrix = decision_matrix(d, cfg)
    if not args.json_only:
        print(trade_memo(d, cfg))
        print()
    print("```json\n" + json.dumps(matrix, indent=2) + "\n```" if not args.json_only
          else json.dumps(matrix, indent=2))
    if args.record and d.action == "BUY":
        pos = ledger.open(intel.symbol, intel.chain, intel.address, intel.price_usd,
                          d.sizing.size_usd, cfg.executor.gas_usd_per_tx,
                          d.plan.expected_impact if d.plan else 0.0,
                          d.sizing.tier or "", d.rug_risk, d.win_probability or 0.0)
        ledger.save()
        print(f"\nPaper position {pos.id} opened: ${pos.cost_usd:.2f} of {pos.symbol}. "
              f"Ledger: {ledger.path}")
    return 0


def cmd_snapshot(args) -> int:
    cfg = _cfg(args)
    intel = feeds.build_intel(args.chain, args.address, cfg.leaders)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(intel.to_dict(), indent=2))
    print(f"saved {intel.symbol} snapshot to {args.out}"
          + (f" (gaps: {'; '.join(intel.data_gaps)})" if intel.data_gaps else ""))
    return 0


def cmd_scan(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger.load(args.ledger, cfg.bankroll.start_usd)
    chains = tuple(args.chains)
    found = feeds.discover(chains)
    print(f"discovered {len(found)} promoted/new tokens on {', '.join(chains)}")
    # cheap filters first: market-cap band and the Scout trigger, from one
    # batched DexScreener call per chain; forensics only on the survivors
    cands: list[TokenIntel] = []
    for chain in chains:
        addrs = [a for c, a in found if c == chain]
        for addr, pair in feeds.batch_pairs(chain, addrs).items():
            i = TokenIntel(symbol="?", chain=chain, address=addr,
                           timestamp=feeds.now_iso(), price_usd=0, market_cap_usd=0,
                           liquidity_usd=0)
            feeds.apply_pair(i, pair)
            if cfg.scout.min_market_cap_usd <= i.market_cap_usd <= cfg.scout.max_market_cap_usd:
                cands.append(i)
    from .agents import volume_velocity_pct
    cands.sort(key=lambda i: volume_velocity_pct(i) or -1e9, reverse=True)
    print(f"{len(cands)} inside the ${cfg.scout.min_market_cap_usd:,.0f}-"
          f"${cfg.scout.max_market_cap_usd:,.0f} band; running the full pipeline on "
          f"the top {min(args.limit, len(cands))} by volume velocity\n")
    decisions: list[Decision] = []
    for i in cands[:args.limit]:
        full = feeds.build_intel(i.chain, i.address, cfg.leaders)
        decisions.append(analyze(full, cfg, balance=ledger.balance(), cash=ledger.cash))
        time.sleep(2.5)            # stay inside GeckoTerminal's free rate limit
    order = {"BUY": 0, "ABORT": 1, "PASS": 2, "REJECT": 3}
    decisions.sort(key=lambda d: (order[d.action], -(d.win_probability or 0), d.rug_risk))
    print("| # | token | chain | MC | vol vel | rug risk | win prob | action | why |")
    print("|---|-------|-------|----|---------|----------|----------|--------|-----|")
    for n, d in enumerate(decisions, 1):
        i = d.intel
        vv = volume_velocity_pct(i)
        why = d.reasons[0] if d.reasons else ""
        print(f"| {n} | ${i.symbol} | {i.chain} | ${i.market_cap_usd:,.0f} | "
              f"{'n/a' if vv is None else f'{vv:+.0f}%'} | **{d.rug_risk:.0f}** | "
              f"**{'n/a' if d.win_probability is None else f'{d.win_probability:.1f}%'}** | "
              f"{d.action} | {why[:70]} |")
    if args.memos:
        for d in decisions:
            print("\n" + trade_memo(d, cfg))
    return 0


def cmd_review(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger.load(args.ledger, cfg.bankroll.start_usd)
    if not ledger.positions:
        print(f"no paper positions in {args.ledger}. Bankroll ${ledger.cash:.2f}.")
        return 0
    marks: dict[str, float] = {}
    now = time.time()
    for pos in ledger.open_positions:
        intel = feeds.build_intel(pos.chain, pos.address, cfg.leaders)
        from .agents import forensicist
        rug = forensicist(intel, cfg).metrics["rug_risk"] if intel.price_usd else None
        acts = judge_tick(pos, cfg.judge, intel.price_usd, now, rug_risk=rug,
                          rug_spike_exit=cfg.forensics.rug_spike_exit,
                          leader_change_5m=intel.leader_change_5m,
                          gas_usd=cfg.executor.gas_usd_per_tx)
        for a in acts:
            ledger.book_proceeds(a.proceeds_usd)
            print(f"[JUDGE] {pos.symbol} {a.rule}: sold {a.sell_qty:.6g} @ "
                  f"{a.price:.6g} -> ${a.proceeds_usd:.2f} ({a.note})")
        if pos.closed and pos.close_reason in ("stop_loss", "rug_spike"):
            lesson = ledger.post_mortem(pos, {
                "rug_risk_now": rug, "flags_now": intel.risk_flags[:6],
                "top10_now": intel.top10_holder_pct,
                "lp_locked_now": intel.lp_locked_pct,
                "buy_share_5m": (intel.buys_5m / (intel.buys_5m + intel.sells_5m)
                                 if intel.buys_5m + intel.sells_5m else None)})
            print(f"[POST-MORTEM] {json.dumps(lesson)}")
        marks[pos.id] = intel.price_usd or pos.entry_price
    bal = ledger.balance(marks)
    print("\n| id | token | tier | cost | now value | P&L | status |")
    print("|----|-------|------|------|-----------|-----|--------|")
    for p in ledger.positions:
        price = marks.get(p.id, p.entry_price)
        print(f"| {p.id} | ${p.symbol} | {p.tier} | ${p.cost_usd:.2f} | "
              f"${p.proceeds_usd + p.mark_value(price):.2f} | "
              f"{p.pnl_usd(price):+.2f} | {'closed: ' + p.close_reason if p.closed else 'open'} |")
    print(f"\nBankroll **${bal:.2f}** (cash ${ledger.cash:.2f}) vs start "
          f"${ledger.start_usd:.2f}: {bal / ledger.start_usd - 1:+.1%}")
    ledger.save()
    return 0


def cmd_collect(args) -> int:
    exclude: set[str] = set()
    for path in args.exclude_from or []:
        exclude |= dataset_addresses(path)
    collect_geckoterminal(args.out, max_pools=args.pools, max_hours=args.hours,
                          min_age_h=args.min_age, max_age_h=args.max_age,
                          interval_s=args.interval, fresh=args.fresh, exclude=exclude)
    return 0


def cmd_backtest(args) -> int:
    cfg = _cfg(args)
    if args.gas is not None:
        cfg.executor.gas_usd_per_tx = args.gas
    leader = None
    if args.synthetic:
        tokens = synthetic_tokens(days=args.days, seed=args.seed)
        meta = {"source": f"Cody synthetic market (seed {args.seed}, {args.days} days)",
                "selection": "every synthetic launch: pumps, rugs, honeypots, flat, slow",
                "assumptions": "market cap = 4x launch liquidity, moving with price; "
                               "no intrabar range (one price per minute); holder "
                               "network and deployer history unknown (10 rug points); "
                               "buyer-count condition off"}
        out = args.out or "outputs/apex_backtest/synthetic"
    else:
        missing = [d for d in args.data if not Path(d).exists()]
        if missing:
            raise SystemExit(f"no dataset at {', '.join(missing)}. Run `cody apex "
                             f"collect` first, or use --synthetic.")
        tokens, leader, metas = load_datasets(args.data)
        collected = ", ".join(m.get("collected_at", "?") for m in metas)
        meta = {"source": f"{metas[0].get('source', '?')} 1-minute candles, "
                          f"{metas[0].get('network', '?')}, "
                          f"{len(metas)} dataset(s) collected {collected}",
                "selection": " | ".join(m.get("selection", "") for m in metas),
                "assumptions": "forensic gates assumed passed with rug risk 10; "
                               "buyer-count condition off; no social data; "
                               "liquidity scaled from today's depth as sqrt(price); "
                               "entries fill at the next candle's open; stops before "
                               "take-profits inside a candle"}
        if args.out:
            out = args.out
        elif args.data == [DEFAULT_DATA]:
            out = "outputs/apex_backtest/real"
        else:
            out = "outputs/apex_backtest/" + "+".join(
                Path(d).name.split(".")[0] for d in args.data)
    if not tokens:
        raise SystemExit("dataset has no tokens")
    t_lo = min(t.t0 for t in tokens)
    t_hi = max(t.t_end for t in tokens)
    meta["tokens"] = f"{len(tokens)} ({sum(len(t) for t in tokens):,} token-minutes)"
    meta["costs"] = f"${cfg.executor.gas_usd_per_tx:.2f} gas per transaction"
    meta["window"] = f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_lo))} to " \
                     f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_hi))} UTC"
    results = []
    for v in args.variants:
        results.append(run_backtest(tokens, cfg, leader=leader, variant=v,
                                    cooldown_min=args.cooldown))
    cal = calibration(tokens, cfg, every=args.calibration_every) \
        if args.calibration_every > 0 else None
    path = write_outputs(out, results, cal, meta)
    print((path / "report.md").read_text())
    print(f"\nwritten: {path}/report.md, report.json, trades_*.csv, equity_*.csv")
    return 0


def add_parser(sub) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--apex-config", default=DEFAULT_CONFIG)
    common.add_argument("--ledger", default=DEFAULT_LEDGER)
    a = sub.add_parser("apex", help="APEX-MICRO $150 meme-coin desk (paper only)")
    asub = a.add_subparsers(dest="apex_cmd", required=True)

    an = asub.add_parser("analyze", parents=[common], help="run the six-agent pipeline on one token")
    an.add_argument("address", nargs="?")
    an.add_argument("--chain", default="solana", choices=["solana", "base"])
    an.add_argument("--snapshot", help="analyze a saved TokenIntel JSON instead")
    an.add_argument("--sentiment", help="JSON with Oracle inputs you gathered")
    an.add_argument("--json-only", action="store_true")
    an.add_argument("--record", action="store_true",
                    help="open a paper position in the ledger if the action is BUY")
    an.set_defaults(func=cmd_analyze)

    sn = asub.add_parser("snapshot", parents=[common], help="fetch and save a token's data")
    sn.add_argument("address")
    sn.add_argument("--chain", default="solana", choices=["solana", "base"])
    sn.add_argument("--out", required=True)
    sn.set_defaults(func=cmd_snapshot)

    sc = asub.add_parser("scan", parents=[common], help="rank current DexScreener tokens")
    sc.add_argument("--limit", type=int, default=5)
    sc.add_argument("--chains", nargs="+", default=["solana", "base"])
    sc.add_argument("--memos", action="store_true")
    sc.set_defaults(func=cmd_scan)

    rv = asub.add_parser("review", parents=[common], help="mark paper positions and apply exit rules")
    rv.set_defaults(func=cmd_review)

    co = asub.add_parser("collect", parents=[common],
                         help="download real 1-minute candles for a backtest")
    co.add_argument("--out", default="outputs/apex_data/solana.json.gz")
    co.add_argument("--pools", type=int, default=60)
    co.add_argument("--hours", type=float, default=48.0,
                    help="how much of each pool's life to download, from creation")
    co.add_argument("--min-age", type=float, default=2.0)
    co.add_argument("--max-age", type=float, default=72.0)
    co.add_argument("--interval", type=float, default=7.0,
                    help="seconds between requests (GeckoTerminal rate-limits hard)")
    co.add_argument("--fresh", action="store_true",
                    help="ignore the download cache and list pools again")
    co.add_argument("--exclude-from", nargs="*", metavar="DATASET",
                    help="skip every token in these earlier datasets")
    co.set_defaults(func=cmd_collect)

    bt = asub.add_parser("backtest", parents=[common],
                         help="replay candles through the six agents and the Judge")
    bt.add_argument("--data", nargs="+", default=[DEFAULT_DATA],
                    help="one or more datasets from `apex collect`; several are pooled")
    bt.add_argument("--synthetic", action="store_true",
                    help="use Cody's synthetic market instead of real candles")
    bt.add_argument("--days", type=int, default=30)
    bt.add_argument("--seed", type=int, default=7)
    bt.add_argument("--variants", nargs="+", default=list(VARIANTS),
                    choices=list(VARIANTS))
    bt.add_argument("--cooldown", type=int, default=30,
                    help="minutes before re-entering a token after an exit")
    bt.add_argument("--calibration-every", type=int, default=10,
                    help="sample the Quant every N minutes per token (0 = skip)")
    bt.add_argument("--gas", type=float, default=None,
                    help="override gas per transaction in USD (config: 0.50)")
    bt.add_argument("--out", default=None)
    bt.set_defaults(func=cmd_backtest)


def run(args) -> int:
    try:
        return args.func(args)
    except ApexConfigError as exc:
        print("apex config error:", exc, file=sys.stderr)
        return 1
