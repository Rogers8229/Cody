"""Command line interface.

    python -m cody backtest --config config/default.yaml
    python -m cody fmea
    python -m cody doctor
    python -m cody live --confirm      # guarded, refuses without a signer
    python -m cody desk setup|test-run|run|report   # six-repo trading desk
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
    from .desk.config import DeskConfig, DeskConfigError
    from .desk.manager import DeskManager
    from .desk.record import TradeIdea

    try:
        cfg = DeskConfig.load(args.desk_config)
    except DeskConfigError as exc:
        print("desk config error:", exc, file=sys.stderr)
        return 1
    mgr = DeskManager(cfg)

    if args.action == "setup":
        statuses = mgr.setup()
        mgr.record.save()
        print(f"\n{'repo':16} {'stage':15} {'installed':10} status")
        print("-" * 78)
        for s in statuses:
            print(f"{s.repo.name:16} {s.repo.stage:15} "
                  f"{'yes' if s.installed else 'no':10} {s.label}")
            print(f"{'':16} {s.repo.url}")
        print("\nOperator checklist (missing inputs)")
        print("-" * 78)
        for i, item in enumerate(mgr.checklist(statuses), 1):
            print(f"{i:2}. {item}")
        return 0

    if args.action == "test-run":
        iid, summary = mgr.test_run()
        print(mgr.startup_view(iid))
        print("\nTEST RUN")
        for k, ok in summary["handoffs"].items():
            print(f"  {'OK  ' if ok else 'FAIL'} {k}")
        print("  worked:")
        for w in summary["worked"]:
            print(f"    - {w}")
        print("  missing connections:")
        for m in summary["missing_connections"] or ["none"]:
            print(f"    - {m}")
        print("  still needs the operator:")
        for m in summary["operator_actions"] or ["none"]:
            print(f"    - {m}")
        print(f"\n  desk record: {mgr.record.path}")
        return 0

    if args.action == "run":
        si = cfg.sample_idea
        idea = TradeIdea(args.symbol or si.symbol, args.exchange or si.exchange,
                         args.thesis or si.thesis, args.side or si.side,
                         args.source or [], submitted_by="operator")
        if args.approve and args.approve != idea.idea_id:
            print(f"--approve {args.approve} does not match this idea "
                  f"({idea.idea_id}); nothing will be routed to execution.")
        iid = mgr.run(idea, approve=args.approve == idea.idea_id)
        print(mgr.startup_view(iid))
        print(f"desk record: {mgr.record.path}")
        return 0

    if args.action == "report":
        print(mgr.daily_line(hours=args.hours))
        return 0
    return 2


def cmd_research(args) -> int:
    from .research.study import DEFAULT_COINS, format_report, run_study

    coins = [c.strip() for c in args.coins.split(",")] if args.coins else DEFAULT_COINS
    out = Path(args.out)
    res = run_study(coins, args.since, args.split, args.train_start,
                    out / "data", args.exchange, args.public_api_url,
                    args.fee_bps, args.slippage_bps)
    out.mkdir(parents=True, exist_ok=True)
    (out / "study.json").write_text(json.dumps(res, indent=1))
    report = format_report(res)
    (out / "study.txt").write_text(report + "\n")
    print(report)
    print(f"\nfull results: {out / 'study.json'}")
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

    l = sub.add_parser("live", help="guarded live mode")
    l.add_argument("--confirm", action="store_true")
    l.set_defaults(func=cmd_live)

    r = sub.add_parser("research", help="test many rules on many coins, "
                       "picked in-sample, judged out-of-sample")
    r.add_argument("--coins", help="comma list, e.g. BTC/USDT,ETH/USDT")
    r.add_argument("--since", default="2020-01-01", help="history start (warm-up)")
    r.add_argument("--train-start", default="2021-06-01")
    r.add_argument("--split", default="2024-07-01", help="test window starts here")
    r.add_argument("--exchange", default="binance")
    r.add_argument("--public-api-url",
                   default="https://data-api.binance.vision/api/v3")
    r.add_argument("--fee-bps", type=float, default=10)
    r.add_argument("--slippage-bps", type=float, default=5)
    r.add_argument("--out", default="outputs/research")
    r.set_defaults(func=cmd_research)

    k = sub.add_parser("desk", help="six-repo trading desk")
    k.add_argument("action", choices=["setup", "test-run", "run", "report"])
    k.add_argument("--desk-config", default="config/desk.yaml")
    k.add_argument("--symbol")
    k.add_argument("--exchange")
    k.add_argument("--side", choices=["long", "short"])
    k.add_argument("--thesis")
    k.add_argument("--source", action="append",
                   help="original source for the idea (repeatable)")
    k.add_argument("--approve", metavar="IDEA_ID",
                   help="operator approval to route this idea to execution")
    k.add_argument("--hours", type=int, default=24,
                   help="period covered by the P&L line")
    k.set_defaults(func=cmd_desk)
    return p


def main(argv: list[str] | None = None) -> int:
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
