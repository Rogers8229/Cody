"""Trenches commands.

    python -m cody trenches fetch          download + verify real market data
    python -m cody trenches backtest       one desk over 2020-2026, scorecard
    python -m cody trenches walkforward    re-pick the desk every quarter on unseen data
    python -m cody trenches prove          the eight tests, per bot
    python -m cody trenches moonshot       the $100 -> $2,100 overnight question
    python -m cody trenches paper          paper trading on live Kraken prices
    python -m cody trenches brief          the morning brief from the paper journal
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

OUT = Path("outputs/trenches")


def _ctx(dest: str):
    from .context import Ctx
    from .data import load_panel
    print("loading market data ...", flush=True)
    return Ctx(load_panel(dest))


def _desk_cfg(args):
    from .config import TrenchesConfig
    from .walkforward import menu_config
    if args.config:
        cfg = TrenchesConfig.load(args.config)
    elif args.desk:
        cfg = menu_config(args.desk, args.mode, args.venue)
    else:
        cfg = TrenchesConfig.preset(args.mode, args.venue)
    if args.start:
        cfg.start = args.start
    cfg.end = args.end
    if args.equity:
        cfg.start_equity = args.equity
    return cfg.validate()


def cmd_fetch(a) -> int:
    from .data import CANDIDATES, fetch
    m = fetch(a.data, CANDIDATES, a.start, a.end, a.workers)
    print(f"coins found: {m['symbols_found']}, checksum rejects: "
          f"{len(m['rejected_checksum'])}, files: {m['file_status']}")
    print("sources:", Path(a.data) / "sources.md")
    return 0


def cmd_backtest(a) -> int:
    from .engine import run
    from .report import write_run
    ctx = _ctx(a.data)
    cfg = _desk_cfg(a)
    res = run(ctx, cfg)
    name = (a.desk or cfg.mode).replace(" ", "_").replace("+", "_")
    out = OUT / f"backtest_{name}_{cfg.venue}"
    p = write_run(res, ctx, str(out), f"Trenches backtest: {a.desk or cfg.mode} ({cfg.venue})",
                  holdout_start=cfg.holdout_start)
    for period, s in p["periods"].items():
        c, t = s["curve"], s.get("trades", {})
        print(f"{period:12s} {c['start']}..{c['end']}  ${c['start_equity']:,.0f} -> "
              f"${c['end_equity']:,.0f}  per year {c['cagr']:+.1%}  worst drop "
              f"{c['max_drawdown']:.1%}  Sharpe {c['sharpe']:.2f}  trades "
              f"{t.get('trades', 0)}  avg R {t.get('mean_r', 0):+.3f}")
    print("scorecard:", out / "scorecard.md")
    return 0


def cmd_walkforward(a) -> int:
    from . import walkforward as wf
    ctx = _ctx(a.data)
    print("running the 12-desk menu over 2020-2026 ...")
    runs = wf.run_menu(ctx, a.mode, a.venue)
    sel = wf.select(runs, first_test=a.first_test)
    champ = wf.current_champion(runs)
    oos = sel["oos_returns"]
    parts = {"all unseen quarters": oos,
             "before 2024-10": oos[oos.index < "2024-10-01"],
             "2024-10 onward": oos[oos.index >= "2024-10-01"]}
    import pandas as pd
    j = ctx.p.col("BTCUSDT")
    btc = pd.Series(ctx.c[:, j], index=pd.to_datetime(ctx.p.hours * 3600, unit="s",
                                                       utc=True)).resample("1D").last().pct_change()
    lines = ["# Walk-forward: the desk re-picks itself every quarter", "",
             "Each quarter, the 12 menu desks are scored on the previous 24 months "
             "only, and the best one trades the next 3 months, which it has not seen. "
             "Below: those unseen quarters stitched together. **Backtest, not a promise.**",
             "", "| period | total | per year | worst drop | Sharpe | BTC hold total | BTC worst drop |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    stats = {}
    for k, r in parts.items():
        if len(r) < 30:
            continue
        s = wf.stats(r)
        b = wf.stats(btc[(btc.index >= r.index[0]) & (btc.index <= r.index[-1])])
        stats[k] = {"desk": s, "btc": b}
        lines.append(f"| {k} ({s['start']}..{s['end']}) | {s['total_return']:+.1%} | "
                     f"{s['cagr']:+.1%} | {s['max_drawdown']:.1%} | {s['sharpe']:.2f} | "
                     f"{b['total_return']:+.1%} | {b['max_drawdown']:.1%} |")
        print(f"{k:22s} total {s['total_return']:+.1%}  per year {s['cagr']:+.1%}  "
              f"worst drop {s['max_drawdown']:.1%}  Sharpe {s['sharpe']:.2f}   "
              f"(BTC hold {b['total_return']:+.1%}, worst drop {b['max_drawdown']:.0%})")
    lines += ["", "| quarter | desk picked | its 24-month Sharpe | result |",
              "|---|---|---:|---:|"]
    for f in sel["folds"]:
        lines.append(f"| {f.test_start.date()} | {f.champion} | {f.train_sharpe:.2f} | "
                     f"{f.test_return:+.1%} |")
    lines += ["", f"**Desk for the next quarter:** `{champ['champion']}` "
              f"(scored on the 24 months to {champ['as_of']}).", ""]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "walkforward.md").write_text("\n".join(lines))
    (OUT / "champion.json").write_text(json.dumps(champ, indent=1))
    (OUT / "walkforward.json").write_text(json.dumps(
        {"stats": stats, "folds": [f.__dict__ for f in sel["folds"]],
         "champion": champ}, indent=1, default=str))
    print(f"next quarter's desk: {champ['champion']}")
    print("report:", OUT / "walkforward.md")
    return 0


ROBUST = {
    "trend_rider": [("entry_bars", 15), ("entry_bars", 25), ("exit_bars", 7),
                    ("exit_bars", 13), ("ma_bars", 150), ("ma_bars", 250),
                    ("stop_atr", 1.5), ("stop_atr", 2.5), ("trail_atr", 2.25),
                    ("trail_atr", 3.75), ("funding_max_pctile", 0.7),
                    ("funding_max_pctile", 0.9)],
    "rotator": [("lookback_days", 14), ("lookback_days", 60), ("hold", 2),
                ("hold", 5), ("drop_rank", 4), ("drop_rank", 9),
                ("stop_atr", 2.25), ("stop_atr", 3.75)],
}


def cmd_prove(a) -> int:
    from .bots import BOTS
    from .evaluate import prove_bot
    ctx = _ctx(a.data)
    cfg = _desk_cfg(a)
    bots = a.bots or [b for b, v in cfg.bots.items() if v.enabled]
    results = []
    for bot in bots:
        print(f"proving {bot} ...")
        P = lambda k, b=bot: float(cfg.param(b, k))
        sig = BOTS[bot].fn(ctx, P)
        results.append(prove_bot(ctx, bot, sig, a.dev_end, cfg.holdout_start,
                                 ROBUST.get(bot, []), seeds=a.seeds))
    lines = ["# Proving ground", "",
             "Each bot alone, every test from the Hedge Fund prompt (section 15). "
             f"Development data to {a.dev_end}; holdout from {cfg.holdout_start} "
             "was never used to choose settings.", ""]
    for r in results:
        T = r["tests"]
        lines += [f"## {r['title']}: {r['verdict']}", "",
                  "| test | result | pass |", "|---|---|---|"]
        fmt = lambda x: "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else (
            f"{x:+.3f}" if isinstance(x, float) else str(x))
        lines.append(f"| 1 reason | {T['1_reason']['who_pays']} | yes |")
        lines.append(f"| 2 costs x2 | avg R {fmt(T['2_costs_x2']['mean_r'])} over "
                     f"{T['2_costs_x2']['trades']} trades | {_yn(T['2_costs_x2']['pass'])} |")
        o = T["3_out_of_sample"]
        lines.append(f"| 3 out of sample | avg R {fmt(o['mean_r'])}, t {fmt(o['t_stat'])}, "
                     f"{o['trades']} trades | {_yn(o['pass'])} |")
        rb = T["4_robustness"]
        lines.append(f"| 4 robustness | {rb['share_profitable']:.0%} of "
                     f"{len(rb['neighbours'])} nearby settings profitable | {_yn(rb['pass'])} |")
        lk = T["5_luck_check"]
        lines.append(f"| 5 luck check | t {fmt(lk['t_stat_full'])} over {lk['trades_full']} "
                     f"trades; deflated Sharpe {fmt(lk['deflated_sharpe_prob'])} after "
                     f"{lk['variants_counted']} variants | {_yn(lk['pass'])} |")
        b = T["6_baseline"]
        lines.append(f"| 6 baseline | avg R {fmt(b['bot_mean_r'])} vs random entries "
                     f"{fmt(b['random_mean_r_median'])} (beats {b['beats_share_of_random']:.0%}) "
                     f"| {_yn(b['pass'])} |")
        lines.append("| 7 bias check | lookahead test in the test suite | see tests |")
        lines.append("| 8 paper | needs 30+ paper trades | pending |")
        lines.append("")
        print(f"  {r['title']}: {r['passed']}/{r['decided']} decided tests passed -> {r['verdict']}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "proving_ground.md").write_text("\n".join(lines))
    (OUT / "proving_ground.json").write_text(json.dumps(results, indent=1, default=float))
    print("report:", OUT / "proving_ground.md")
    return 0


def _yn(x) -> str:
    return "pending" if x is None else ("**yes**" if x else "no")


def cmd_moonshot(a) -> int:
    from . import moonshot
    from .engine import run
    from .walkforward import menu_config
    ctx = _ctx(a.data)
    r = moonshot.overnight_odds(ctx, deposit=a.deposit, goal_profit=a.goal)
    desk = moonshot.desk_context(run(ctx, menu_config(a.desk or "base")),
                                 a.deposit, a.goal)
    lines = [f"# ${a.deposit:,.0f} in at bedtime, ${a.goal:,.0f} profit by morning?", "",
             f"That is +{a.goal / a.deposit:.0%} in 24 hours. Replayed on {r['nights']} "
             "real nights since March 2020 (Binance hourly highs and lows, fees, "
             "liquidation).", "",
             "| how | leverage | nights it worked | nights wiped out | average morning balance |",
             "|---|---:|---:|---:|---:|"]
    names = {"btc_long": "all-in BTC long", "btc_momentum": "BTC, yesterday's direction",
             "hindsight": "best coin, picked AFTER the fact (impossible)"}
    for m, d in r["methods"].items():
        for lev, v in d.items():
            lines.append(f"| {names[m]} | {lev}x | {v['nights_with_goal']} "
                         f"({v['p_goal']:.2%}) | {v['p_wiped_out']:.0%} | "
                         f"${v['average_end']:,.0f} |")
    lines += ["", "## The Trenches desk itself", "",
              f"- Best day: {desk['best_day']:+.1%} (${desk['best_day_on_deposit']:,.2f} "
              f"on ${a.deposit:,.0f}). Worst day: {desk['worst_day']:+.1%}.",
              f"- Average day: {desk['average_day']:+.3%}.",
              f"- Days at or above the goal: {desk['days_at_or_above_goal']}.",
              f"- Account needed for ${a.goal:,.0f} on an average day: "
              f"${desk['account_needed_for_goal_on_average_day']:,.0f}.", ""]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "moonshot.md").write_text("\n".join(lines))
    (OUT / "moonshot.json").write_text(json.dumps({"nights": r, "desk": desk}, indent=1))
    print("\n".join(lines))
    return 0


def cmd_paper(a) -> int:
    from .paper import main as paper_main
    return paper_main(a)


def cmd_brief(a) -> int:
    from .paper import brief
    print(brief(a.home))
    return 0


def cmd_resume(a) -> int:
    from .paper import resume
    print(resume(a.home))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cody trenches",
                                description="Trenches: liquid non-meme crypto desk")
    p.add_argument("--data", default="data/binance_um")
    sub = p.add_subparsers(dest="cmd")

    def desk_args(s):
        s.add_argument("--mode", default="trenches", choices=["cautious", "balanced", "trenches"])
        s.add_argument("--venue", default="perps", choices=["perps", "spot"])
        s.add_argument("--desk", help="a walk-forward menu desk, e.g. 'override trail3.75'")
        s.add_argument("--config", help="YAML settings file")
        s.add_argument("--start")
        s.add_argument("--end")
        s.add_argument("--equity", type=float)

    f = sub.add_parser("fetch", help="download and verify market data")
    f.add_argument("--start", default="2020-01")
    f.add_argument("--end", default="2026-11")
    f.add_argument("--workers", type=int, default=16)
    f.set_defaults(func=cmd_fetch)

    b = sub.add_parser("backtest", help="run one desk and write its scorecard")
    desk_args(b)
    b.set_defaults(func=cmd_backtest)

    w = sub.add_parser("walkforward", help="re-pick the desk every quarter")
    w.add_argument("--mode", default="trenches", choices=["cautious", "balanced", "trenches"])
    w.add_argument("--venue", default="perps", choices=["perps", "spot"])
    w.add_argument("--first-test", default="2022-03-01")
    w.set_defaults(func=cmd_walkforward)

    pr = sub.add_parser("prove", help="the eight tests, per bot")
    desk_args(pr)
    pr.add_argument("--bots", nargs="+")
    pr.add_argument("--dev-end", default="2024-09-30")
    pr.add_argument("--seeds", type=int, default=10)
    pr.set_defaults(func=cmd_prove)

    m = sub.add_parser("moonshot", help="the overnight $2,000 question")
    m.add_argument("--deposit", type=float, default=100.0)
    m.add_argument("--goal", type=float, default=2000.0)
    m.add_argument("--desk")
    m.set_defaults(func=cmd_moonshot)

    pa = sub.add_parser("paper", help="paper trade on live Kraken prices")
    pa.add_argument("--home", default="paper_trenches")
    pa.add_argument("--desk", default=None, help="menu desk (default: champion.json)")
    pa.add_argument("--venue", default="perps", choices=["perps", "spot"])
    pa.add_argument("--equity", type=float, default=1000.0)
    pa.add_argument("--once", action="store_true", help="one update, then exit")
    pa.add_argument("--backfill-days", type=int, default=0,
                    help="new account only: start N days ago on real recent candles")
    pa.set_defaults(func=cmd_paper)

    br = sub.add_parser("brief", help="print the morning brief")
    br.add_argument("--home", default="paper_trenches")
    br.set_defaults(func=cmd_brief)

    rs = sub.add_parser("resume", help="re-arm the paper desk after a kill switch")
    rs.add_argument("--home", default="paper_trenches")
    rs.set_defaults(func=cmd_resume)
    return p


def main(argv: list[str] | None = None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    if not getattr(a, "func", None):
        p.print_help()
        return 0
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
