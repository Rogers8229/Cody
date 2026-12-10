"""Command line interface.

    python -m cody backtest --config config/default.yaml
    python -m cody fmea
    python -m cody doctor
    python -m cody live --confirm      # guarded, refuses without a signer
    python -m cody crosscheck          # Gambler through backtesting.py  [lab]
    python -m cody sweep               # vectorbt sweep + out-of-sample  [lab]
    python -m cody night run           # eight-agent night desk (simulated)
    python -m cody night status        # is the desk halted?
    python -m cody night restart --operator NAME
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


def _write_json(out: str, name: str, payload) -> Path:
    d = Path(out)
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(json.dumps(payload, indent=2, default=str))
    return path


def cmd_crosscheck(args) -> int:
    from .integrations.backtesting_py import run_crosscheck

    cfg = _load_config(args.config)
    seeds = args.seeds or [cfg.backtest.seed]
    print("\nGambler cross-check: Cody simulator vs backtesting.py")
    print("=" * 66)
    print(f"  {'seed':>5} {'cody $':>10} {'bt@close $':>11} {'bt@next $':>10} "
          f"{'trades c/bt':>12}")
    rows = []
    for seed in seeds:
        a = run_crosscheck(cfg, seed=seed, trade_on_close=True)
        b = run_crosscheck(cfg, seed=seed, trade_on_close=False,
                           compare_native=False)
        rows.append({"seed": seed, "cody_pnl_usd": round(a.native_pnl_usd, 2),
                     "bt_on_close_pnl_usd": round(a.pnl_usd, 2),
                     "bt_next_bar_pnl_usd": round(b.pnl_usd, 2),
                     "cody_trades": a.native_trades, "bt_trades": a.trades,
                     "by_kind": a.by_kind})
        print(f"  {seed:5d} {a.native_pnl_usd:10,.2f} {a.pnl_usd:11,.2f} "
              f"{b.pnl_usd:10,.2f} {a.native_trades:>5}/{a.trades:<6}")
    print("=" * 66)
    print("  bt@close fills at the signal price, like Cody. bt@next fills one")
    print("  bar later: the gap between them is what one minute of latency costs.")
    print("  output :", _write_json(args.out, "crosscheck.json", rows))
    return 0


def cmd_sweep(args) -> int:
    from .integrations.vbt_sweep import (
        load_grid, run_sweep, validate_out_of_sample)

    cfg = _load_config(args.config)
    grid = load_grid(args.grid)
    train = cfg.backtest.seed if args.train_seed is None else args.train_seed
    tests = args.test_seeds or [101, 202, 303]

    def progress(i, n):
        print(f"\r  sweeping entry settings {i}/{n}", end="", flush=True)

    print(f"\nStep 1 — vectorbt sweep on train market (seed {train})")
    res = run_sweep(cfg, grid, train_seed=train, next_bar=args.next_bar,
                    progress=progress)
    print(f"\n  {res.combos} settings tested")
    ranked = res.ranked(args.min_trades)
    for n, r in enumerate(ranked[:args.top], 1):
        d = r.as_dict()
        print(f"  #{n}: ${d['pnl_usd']:>9,.2f}  trades {d['trades']:3d}  "
              f"win {d['win_rate']:.0%}  " + "  ".join(
                  f"{k}={r.params[k]}" for k in r.params))
    print(f"\nStep 2 — Cody simulator on unseen markets {tests}")
    validate_out_of_sample(cfg, res, tests, top=args.top,
                           min_trades=args.min_trades)
    for v in res.validations:
        print(f"  {v.label:10} mean ${v.oos_mean:>9,.2f}   per market: " +
              ", ".join(f"${x:,.0f}" for x in v.oos_pnl_usd))
    print("\n  verdict:", res.verdict)
    path = _write_json(args.out, "sweep.json", {
        "train_seed": res.train_seed, "test_seeds": res.test_seeds,
        "grid": grid, "combos": res.combos,
        "top": [r.as_dict() for r in ranked[:50]],
        "validation": [v.as_dict() for v in res.validations],
        "verdict": res.verdict})
    print("  output :", path)
    return 0


def _night_cfg(args):
    from .nightdesk.config import NightConfig
    cfg = NightConfig.load(args.night_config)
    if getattr(args, "seed", None) is not None:
        cfg.session.seed = args.seed
    if getattr(args, "equity", None):
        cfg.session.start_equity_usd = args.equity
    if getattr(args, "signal", None) is not None:
        cfg.session.signal_strength = args.signal
    cfg.validate()
    return cfg


def cmd_night_run(args) -> int:
    from .nightdesk.desk import run_nights

    cfg = _night_cfg(args)
    ws = args.workspace or cfg.session.workspace
    results = run_nights(cfg, ws, nights=args.nights, operator=args.operator)
    print("\nNight Desk — SCOUT > GUARD > WHALE+PULSE > SNIPER > BANKER > BOSS")
    print("=" * 74)
    print(f"  {'night':>5} {'status':8} {'P/L':>10} {'book':>11} {'vault':>8} "
          f"{'arc':>4} {'kill':>4} {'trades':>6} {'trips':>5}")
    for r in results:
        print(f"  {r.night:5d} {r.status:8} {r.pnl:10,.2f} {r.end_equity:11,.2f} "
              f"{r.vault:8,.0f} {r.funnel['green_arc']:4d} "
              f"{sum(r.kills.values()):4d} {len(r.trades):6d} {r.trip_pauses:5d}")
    last = results[-1]
    start = cfg.session.start_equity_usd
    total = last.end_equity + last.vault
    print("=" * 74)
    print(f"  book ${last.end_equity:,.2f} + vault ${last.vault:,.2f} = "
          f"${total:,.2f}  ({(total / start - 1) * 100:+.2f}% on ${start:,.0f})")
    print(f"  workspace : {ws}")
    print(f"  playbook  : {last.report_path}")
    if last.status != "ok":
        print(f"\n  WAKE THE OPERATOR: {last.why}")
        return {"refused": 2, "halted": 3, "broken_tool": 4}.get(last.status, 1)
    return 0


def cmd_night_status(args) -> int:
    from .nightdesk.config import NightConfig
    from .nightdesk.workspace import Workspace

    cfg = NightConfig.load(args.night_config)
    ws = Workspace.open(args.workspace or cfg.session.workspace,
                        cfg.session.session_start_utc)
    halt = ws.halted()
    if halt:
        print(f"HALTED since {halt['time']}: {halt['why']}")
        print("only the operator can restart: cody night restart --operator NAME")
        return 3
    print("ready: not halted")
    return 0


def cmd_night_restart(args) -> int:
    from datetime import datetime, timezone

    from .nightdesk.config import NightConfig
    from .nightdesk.workspace import Workspace

    cfg = NightConfig.load(args.night_config)
    ws = Workspace.open(args.workspace or cfg.session.workspace,
                        cfg.session.session_start_utc)
    halt = ws.halted()
    if not halt:
        print("not halted; nothing to restart")
        return 0
    now = (datetime.now(timezone.utc) - ws.epoch).total_seconds()
    ws.record("PLAYBOOK", now, "restart", f"OPERATOR:{args.operator}", {
        "why": args.reason or f"operator {args.operator} restarted the desk",
        "halt_was": halt["why"]})
    print(f"restarted by {args.operator}. Halt was: {halt['why']}")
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

    c = sub.add_parser("crosscheck",
                       help="re-run the Gambler in backtesting.py")
    c.add_argument("--seeds", type=int, nargs="+")
    c.add_argument("--out", default="outputs")
    c.set_defaults(func=cmd_crosscheck)

    s = sub.add_parser("sweep", help="vectorbt sweep + out-of-sample check")
    s.add_argument("--grid", help="YAML file of settings to sweep")
    s.add_argument("--train-seed", type=int)
    s.add_argument("--test-seeds", type=int, nargs="+")
    s.add_argument("--top", type=int, default=3)
    s.add_argument("--min-trades", type=int, default=20)
    s.add_argument("--next-bar", action="store_true",
                   help="fill one bar after the signal (adds latency)")
    s.add_argument("--out", default="outputs")
    s.set_defaults(func=cmd_sweep)

    n = sub.add_parser("night", help="eight-agent night desk")
    nsub = n.add_subparsers(dest="night_cmd", required=True)
    for name, fn, hlp in (
            ("run", cmd_night_run, "run simulated night sessions"),
            ("status", cmd_night_status, "is the desk halted?"),
            ("restart", cmd_night_restart, "operator restart after a halt")):
        x = nsub.add_parser(name, help=hlp)
        x.add_argument("--night-config", default="config/nightdesk.yaml")
        x.add_argument("--workspace", help="the NIGHT_DESK folder")
        x.set_defaults(func=fn)
        if name == "run":
            x.add_argument("--nights", type=int, default=1)
            x.add_argument("--seed", type=int)
            x.add_argument("--equity", type=float)
            x.add_argument("--signal", type=float,
                           help="simulator signal strength (0 = no edge)")
            x.add_argument("--operator",
                           help="operator name: restarts after a halt")
        if name == "restart":
            x.add_argument("--operator", required=True)
            x.add_argument("--reason")

    l = sub.add_parser("live", help="guarded live mode")
    l.add_argument("--confirm", action="store_true")
    l.set_defaults(func=cmd_live)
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
