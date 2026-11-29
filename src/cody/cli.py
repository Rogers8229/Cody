"""Command line interface.

    python -m cody backtest --config config/default.yaml
    python -m cody fmea
    python -m cody doctor
    python -m cody live --confirm      # guarded, refuses without a signer
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .backtest.simulator import Simulator
from .config import Config, ConfigError
from .report import write_report
from .risk import fmea_table


def _load_config(path: str) -> Config:
    return Config.load(path)


def _print_summary(result) -> None:
    cm = result.combined_metrics
    print("\nCody — backtest summary")
    print("=" * 62)
    print(f"  starting equity : ${cm.starting_equity:,.2f}")
    print(f"  final equity    : ${cm.final_equity:,.2f}")
    print(f"  total return    : {cm.total_return * 100:,.2f}%")
    print(f"  max drawdown    : {cm.max_drawdown * 100:,.2f}%")
    print(f"  sharpe / sortino: {cm.sharpe:.2f} / {cm.sortino:.2f}")
    print(f"  win rate        : {cm.win_rate * 100:.1f}%")
    print(f"  profit factor   : {cm.profit_factor:.2f}")
    print(f"  trades          : {cm.trades}")
    print("-" * 62)
    print(f"  {'strategy':10} {'return':>10} {'maxDD':>8} {'sharpe':>8} "
          f"{'trades':>7} {'end':>12}")
    for sid, r in result.results.items():
        m = r.metrics
        print(f"  {sid.value:10} {m.total_return * 100:9.2f}% "
              f"{m.max_drawdown * 100:7.2f}% {m.sharpe:8.2f} "
              f"{m.trades:7d} ${r.ending_equity:11,.2f}")
    print("=" * 62)


def cmd_backtest(args) -> int:
    cfg = _load_config(args.config)
    if args.days:
        cfg.backtest.days = args.days
    if args.seed is not None:
        cfg.backtest.seed = args.seed
    if args.equity:
        cfg.backtest.start_equity_usd = args.equity
    cfg.validate()
    sim = Simulator(cfg)
    result = sim.run()
    _print_summary(result)
    paths = write_report(result, args.out)
    print("\n  report :", paths["html"])
    print("  json   :", paths["json"])
    print("  trades :", paths["trades"])
    return 0


def cmd_fmea(args) -> int:
    print(f"\n{'bot':9} {'RPN':>5} {'S':>2} {'L':>2} {'D':>2}  failure mode")
    print("-" * 78)
    for f in fmea_table():
        print(f"{f.bot.value:9} {f.rpn:5d} {f.severity:2d} {f.likelihood:2d} "
              f"{f.detectability:2d}  {f.name}")
        print(f"{'':9} mitigation: {f.mitigation}")
        print(f"{'':9} test      : {f.test}\n")
    return 0


def cmd_doctor(args) -> int:
    print("Cody doctor")
    print("-" * 40)
    try:
        cfg = _load_config(args.config)
    except ConfigError as exc:
        print("config: FAIL", exc)
        return 1
    print("config: OK")
    total = sum(s.capital_pct for s in (cfg.gambler, cfg.house, cfg.spy)
                if s.enabled)
    print(f"enabled capital: {total:.0%}")
    print(f"risk per trade : {cfg.risk.risk_per_trade_pct:.1%}")
    print(f"max position   : {cfg.risk.max_position_pct:.1%}")
    print(f"max chase      : {cfg.risk.max_chase_pct:.0%}")
    print(f"safety factor  : {cfg.risk.safety_factor:.1f}x")
    print(f"live dry_run   : {cfg.live.dry_run}")
    print("gates          : contract, chase, feed_lag, exposure")
    print("breakers       : consecutive_loss, drawdown, daily_loss, "
          "feed_lag, liquidity_drop")
    return 0


def cmd_live(args) -> int:
    cfg = _load_config(args.config)
    print("LIVE MODE")
    print("-" * 40)
    if not args.confirm:
        print("refused: pass --confirm to acknowledge real-money risk")
        return 2
    if cfg.live.dry_run:
        print("config has live.dry_run = true; refusing to send real orders.")
        print("set live.dry_run = false only after a paper track record.")
        return 2
    print("live signing is intentionally not bundled. Wire a signer into")
    print("cody.live.executor.LiveExecutor and run the test suite first.")
    return 2


def cmd_desk(args) -> int:
    import csv
    from .desk import Desk, DeskRules, PairMarket, RuleBook, RuleError
    from .desk.rules import parse_amend

    try:
        rules = DeskRules.load(args.rules)
        amendments = {}
        for item in args.amend or []:
            day_s, kv = item.split(":", 1) if ":" in item else ("2", item)
            day = int(day_s)
            if day in amendments:
                raise RuleError(f"one change per day: day {day} already amended")
            amendments[day] = parse_amend(kv)
    except (RuleError, ValueError) as exc:
        print("rule error:", exc, file=sys.stderr)
        return 1

    tape = PairMarket(days=args.days, seed=args.seed).generate()
    desk = Desk(tape, book=RuleBook(rules), funding_usd=args.funding,
                step_s=args.step, amendments=amendments,
                verbose_kills=args.all_kills)
    res = desk.run()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "desk_log.txt").write_text("\n".join(res.log) + "\n")
    (out / "reports.txt").write_text("\n".join(res.reports) + "\n")
    with open(out / "trades.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["symbol", "entry_ts", "exit_ts", "cost_usd", "proceeds_usd",
                    "pnl_usd", "pnl_pct", "score", "exits", "loss_cause"])
        for t in res.trades:
            w.writerow([t.symbol, t.entry_ts, t.exit_ts, f"{t.cost_usd:.4f}",
                        f"{t.proceeds_usd:.4f}", f"{t.pnl_usd:.4f}",
                        f"{t.pnl_pct:.4f}", f"{t.score:.1f}",
                        "|".join(t.causes), t.loss_cause()])
    summary = {
        "start": res.start_equity, "end": res.end_equity,
        "funnel": res.funnel, "kills": dict(res.kills),
        "wins": res.wins, "losses": res.losses, "still_open": res.still_open,
        "rule_breaks": res.rule_breaks,
        "rule_changes": [c.line() for c in desk.book.changes],
        "days": [{"day": d.day, "open": d.open_equity, "close": d.close_equity,
                  "change": d.change, "opened": d.trades_opened,
                  "halted": d.halted} for d in res.days],
        "rules": desk.book.rules.to_dict(),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))

    f = res.funnel
    print("\nFive-agent desk  (synthetic tape, seed %d)" % args.seed)
    print("=" * 52)
    print(f"  scanned          {f.get('scanned', 0):>7,}")
    print(f"  survived Finder  {f.get('finder', 0):>7,}")
    print(f"  survived Auditor {f.get('auditor', 0):>7,}")
    print(f"  passed Judge     {f.get('judge', 0):>7,}")
    print(f"  trades taken     {f.get('trades', 0):>7,}")
    top = ", ".join((f"rule {k}" if k.isdigit() else k) + f" {n:,}"
                    for k, n in res.kills.most_common(3))
    print(f"  top kills        {top}")
    print("-" * 52)
    print(f"  {'day':>4} {'balance':>10} {'change':>8} {'opened':>7}")
    print(f"  {'start':>4} ${res.start_equity:>9,.2f}")
    for d in res.days:
        flag = "  daily stop" if d.halted else ""
        print(f"  {d.day:>4} ${d.close_equity:>9,.2f} {d.change:>+8.1%} "
              f"{d.trades_opened:>7}{flag}")
    print("-" * 52)
    print(f"  wins / losses    {res.wins} / {res.losses}"
          f"   (open at end: {res.still_open})")
    print(f"  rule breaks      {res.rule_breaks}")
    for c in desk.book.changes:
        print(f"  {c.line()}")
    if res.reports:
        print("\n  last report:", res.reports[-1])
    print(f"\n  log     : {out / 'desk_log.txt'}")
    print(f"  reports : {out / 'reports.txt'}")
    print(f"  trades  : {out / 'trades.csv'}")
    print("\n  Synthetic market. Tests the rules, not a forecast.")
    return 0


def cmd_paper(args) -> int:
    import os

    from .desk import DeskRules, RuleError
    from .desk.paper import PaperDesk
    from .desk.solana import PUBLIC_RPC, SolanaRPC

    try:
        rules = DeskRules.load(args.rules)
    except RuleError as exc:
        print("rule error:", exc, file=sys.stderr)
        return 1
    rpc_url = args.rpc or os.environ.get("SOLANA_RPC_URL") or PUBLIC_RPC
    rpc = SolanaRPC(url=rpc_url,
                    min_interval_s=0.25 if rpc_url == PUBLIC_RPC else 0.12)
    from .desk.discovery import MigrationFeed

    use_chain = args.discovery in ("chain", "both")
    if use_chain and rpc_url == PUBLIC_RPC:
        print("note: chain discovery needs a keyed RPC; using DexScreener lists only.")
        use_chain = False
    desk = PaperDesk(rules=rules, out=Path(args.out), rpc=rpc,
                     funding_usd=args.funding,
                     feed=MigrationFeed(rpc) if use_chain else None,
                     use_dexscreener_lists=args.discovery in ("dexscreener", "both")
                     or not use_chain)
    if rpc_url == PUBLIC_RPC:
        print("note: public Solana RPC. It rate-limits holder lookups; set "
              "SOLANA_RPC_URL to a keyed endpoint for a full Auditor.")
    print("PAPER MODE: no wallet, no keys, no transactions. Ctrl-C to stop; "
          "state is saved every tick.")
    try:
        desk.run(hours=args.hours, tick_s=args.tick)
    except KeyboardInterrupt:
        desk.s.save(desk.state_path)
        print("\nstopped. book saved to", desk.state_path)
    return 0


def cmd_paper_status(args) -> int:
    import time
    from collections import Counter

    out = Path(args.out)
    state_path = out / "state.json"
    if not state_path.exists():
        print(f"No paper desk found in {out}/ yet. Start one with: cody paper")
        return 1
    s = json.loads(state_path.read_text(encoding="utf-8"))
    marks = s.get("marks", {})
    book = s["cash"] + sum(p["qty"] * marks.get(m, p["entry_price"])
                           for m, p in s["positions"].items())
    age = time.time() - state_path.stat().st_mtime
    alive = "running" if age < 180 else f"NOT RUNNING (last update {age / 60:.0f} min ago)"
    trades = s.get("trades", [])
    wins = sum(1 for t in trades if t["proceeds_usd"] > t["cost_usd"])
    f = s.get("funnel", {})
    print(f"\nPaper desk  [{alive}]")
    print("=" * 52)
    print(f"  book           ${book:,.2f}   (start ${s['start_equity']:,.2f}, "
          f"{book / s['start_equity'] - 1:+.1%})")
    print(f"  today          {book / s['day_open'] - 1:+.1%} since 00:00 UTC"
          + ("   DAILY STOP ACTIVE" if s.get("halted") else "")
          if s.get("day_open") else "")
    print(f"  coins read     {f.get('scanned', 0):,}  -> Finder {f.get('finder', 0)}"
          f" -> Auditor {f.get('auditor', 0)} -> Judge {f.get('judge', 0)}"
          f" -> trades {f.get('trades', 0)}")
    top = ", ".join((f"rule {k}" if k.isdigit() else k) + f" {n}"
                    for k, n in Counter(s.get("kills", {})).most_common(3))
    print(f"  top kills      {top or 'none'}")
    print(f"  closed trades  {len(trades)}  (wins {wins}, losses {len(trades) - wins})")
    for m, p in s["positions"].items():
        mk = marks.get(m, p["entry_price"])
        print(f"  open           {p['symbol']:<12} {mk / p['entry_price'] - 1:+.0%}"
              f"  ${p['cost_usd']:.2f} in" + ("  (half taken)" if p.get("tp1_done") else ""))
    rep = out / "reports.txt"
    if rep.exists():
        lines = rep.read_text(encoding="utf-8").strip().splitlines()
        if lines:
            print(f"\n  last report: {lines[-1]}")
    print(f"\n  files: {out}/desk_log.txt, reports.txt, trades.csv")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cody", description="Memecoin trading desk")
    p.add_argument("--config", default="config/default.yaml")
    sub = p.add_subparsers(dest="cmd")

    b = sub.add_parser("backtest", help="run a synthetic backtest")
    b.add_argument("--days", type=int)
    b.add_argument("--seed", type=int)
    b.add_argument("--equity", type=float)
    b.add_argument("--out", default="outputs")
    b.set_defaults(func=cmd_backtest)

    f = sub.add_parser("fmea", help="print the failure-mode sheet")
    f.set_defaults(func=cmd_fmea)

    d = sub.add_parser("doctor", help="validate config and print limits")
    d.set_defaults(func=cmd_doctor)

    k = sub.add_parser("desk", help="run the five-agent desk on a synthetic pair tape")
    k.add_argument("--rules", default="config/desk.yaml")
    k.add_argument("--days", type=int, default=9)
    k.add_argument("--seed", type=int, default=7)
    k.add_argument("--funding", type=float, default=100.0)
    k.add_argument("--step", type=float, default=60.0,
                   help="seconds per tick (how often the Closer looks)")
    k.add_argument("--amend", action="append", metavar="DAY:key=value",
                   help="one rule change, applied at 00:00 of DAY. "
                        "At most one per day, e.g. --amend 9:trail_pct=0.25")
    k.add_argument("--all-kills", action="store_true",
                   help="also log every rule 1/2 kill (14k lines)")
    k.add_argument("--out", default="outputs/desk")
    k.set_defaults(func=cmd_desk)

    pp = sub.add_parser("paper", help="run the five-agent desk on live pairs, paper money")
    pp.add_argument("--rules", default="config/desk.yaml")
    pp.add_argument("--funding", type=float, default=100.0)
    pp.add_argument("--hours", type=float, default=None,
                    help="stop after N hours (default: run until Ctrl-C)")
    pp.add_argument("--tick", type=float, default=30.0,
                    help="seconds between Closer checks")
    pp.add_argument("--rpc", help="Solana RPC URL (default: $SOLANA_RPC_URL "
                    "or the public node)")
    pp.add_argument("--discovery", choices=["chain", "dexscreener", "both"],
                    default="both", help="chain = every pump.fun graduation "
                    "(needs a keyed RPC); dexscreener = profile/takeover lists")
    pp.add_argument("--out", default="paper")
    pp.set_defaults(func=cmd_paper)

    ps = sub.add_parser("paper-status", help="how the paper desk is doing")
    ps.add_argument("--out", default="paper")
    ps.set_defaults(func=cmd_paper_status)

    l = sub.add_parser("live", help="guarded live mode")
    l.add_argument("--confirm", action="store_true")
    l.set_defaults(func=cmd_live)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows consoles default to cp1252
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args.func = cmd_backtest
        args.days = None
        args.seed = None
        args.equity = None
        args.out = "outputs"
    try:
        return args.func(args)
    except ConfigError as exc:
        print("config error:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
