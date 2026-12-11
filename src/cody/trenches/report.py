"""Write a run's evidence to disk: numbers first, worst news first.

    outputs/trenches/<name>/
        scorecard.md     the one page to read (phone-friendly)
        results.json     every number in the scorecard
        trades.csv       one row per trade (trades.csv layout from the prompts)
        equity.csv       daily equity
        decisions.csv    every proposal and the gate that decided it
        learning.csv     the learning loop's scoreboard per bot/regime/side
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import evaluate as ev
from .bots import BOTS
from .engine import Result
from .risk import REASONS


def _pct(x) -> str:
    return "n/a" if x is None or x != x else f"{x:+.1%}"


def write_run(res: Result, ctx, out_dir: str, title: str,
              holdout_start: str | None = None) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = ev.trade_frame(res)
    summ = ev.summary(res, ctx)
    periods = {"full": summ}
    if holdout_start:
        from .data import hour_of
        h0 = hour_of(holdout_start) - int(res.hours[0])
        if res.t0 < h0 < res.t1:
            periods["development"] = ev.summary(res, ctx, t_to=h0 - 1)
            periods["holdout"] = ev.summary(res, ctx, t_from=h0)
    by_bot = ev.breakdown(df, ["bot", "side"]) if len(df) else pd.DataFrame()
    by_year = ev.breakdown(df, "year") if len(df) else pd.DataFrame()
    by_regime = ev.breakdown(df, "regime") if len(df) else pd.DataFrame()
    labels = df["label"].value_counts().to_dict() if len(df) else {}
    d = res.decisions
    gates = {REASONS[k]: int(v) for k, v in zip(*np.unique(d["reason"], return_counts=True))} \
        if len(d) else {}
    kills = [(ctx.p.iso(t), round(e, 2)) for t, e in res.risk.kills]

    if len(df):
        df.drop(columns=["entry_t", "exit_t"]).to_csv(out / "trades.csv", index=False)
    ev.daily_equity(res).rename("equity").to_csv(out / "equity.csv")
    if len(d):
        pd.DataFrame({"time": [ctx.p.iso(int(t)) for t in d["t"]],
                      "bot": [res.bots[int(b)] for b in d["bot"]],
                      "coin": [res.symbols[int(j)] for j in d["j"]],
                      "side": np.where(d["side"] > 0, "long", "short"),
                      "decision": [REASONS[int(r)] for r in d["reason"]],
                      "risk_pct": d["risk_pct"].round(5),
                      "strength": d["strength"].round(3)}).to_csv(
            out / "decisions.csv", index=False)
    pd.DataFrame(res.learner.table()).to_csv(out / "learning.csv", index=False)

    payload = {"title": title, "config": res.cfg.to_dict(), "periods": periods,
               "by_bot_side": by_bot.reset_index().to_dict("records"),
               "by_year": by_year.reset_index().to_dict("records"),
               "by_regime": by_regime.reset_index().to_dict("records"),
               "loss_labels": labels, "gate_decisions": gates,
               "kill_switch": kills, "daily_halts": res.risk.daily_halts,
               "skipped_fills": res.skipped_fills}
    (out / "results.json").write_text(json.dumps(payload, indent=1, default=float))
    (out / "scorecard.md").write_text(_scorecard(title, res, periods, by_bot,
                                                 by_year, labels, gates, kills))
    return payload


def _scorecard(title, res, periods, by_bot, by_year, labels, gates, kills) -> str:
    cfg = res.cfg
    L = [f"# {title}", "",
         f"Mode **{cfg.mode}**, venue **{cfg.venue}**, start equity "
         f"${cfg.start_equity:,.0f}. Simulated on real Binance data after fees, "
         "slippage and funding. **Backtest, not a promise.**", ""]
    L += ["| period | start | end | equity | return | per year | worst drop | Sharpe | trades | avg R | BTC hold |",
          "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, s in periods.items():
        c, t, b = s.get("curve", {}), s.get("trades", {}), s.get("btc_hold", {})
        if not c:
            continue
        L.append(f"| {name} | {c['start']} | {c['end']} | ${c['end_equity']:,.0f} | "
                 f"{_pct(c['total_return'])} | {_pct(c['cagr'])} | "
                 f"{c['max_drawdown']:.1%} | {c['sharpe']:.2f} | {t.get('trades', 0)} | "
                 f"{t.get('mean_r', 0):+.3f} | {_pct(b.get('total_return'))} |")
    L += ["", "## Bad news first", ""]
    full = periods["full"]["curve"]
    L.append(f"- Worst day {full['worst_day']:+.1%}; worst drop from a high "
             f"{full['max_drawdown']:.1%}.")
    if "holdout" in periods:
        h = periods["holdout"]["curve"]
        L.append(f"- On data never used to choose settings ({h['start']} to "
                 f"{h['end']}): {_pct(h['total_return'])}, Sharpe {h['sharpe']:.2f}.")
    L.append(f"- Kill switch fired {len(kills)} time(s): "
             + (", ".join(f"{t} at ${e:,.0f}" for t, e in kills) or "never") + ".")
    L.append(f"- Daily loss limit hit on {res.risk.daily_halts} day(s).")
    L.append("- Losing trades by post-mortem type: "
             + ", ".join(f"{k}: {v}" for k, v in sorted(labels.items()) if k != "+")
             + " (A normal, B execution, C wrong regime, D broken edge).")
    if len(by_bot):
        L += ["", "## By bot", "", "| bot | side | trades | win rate | avg R | t-stat | P&L | fees | funding |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
        for (bot, side), r in by_bot.iterrows():
            L.append(f"| {BOTS[bot].title} | {side} | {int(r.trades)} | {r.win_rate:.0%} | "
                     f"{r.mean_r:+.3f} | {r.t_stat:+.2f} | ${r.pnl:,.0f} | ${r.fees:,.0f} | "
                     f"${r.funding:,.0f} |")
    if len(by_year):
        L += ["", "## By year", "", "| year | trades | win rate | avg R | P&L |",
              "|---|---:|---:|---:|---:|"]
        for y, r in by_year.iterrows():
            L.append(f"| {y} | {int(r.trades)} | {r.win_rate:.0%} | {r.mean_r:+.3f} | ${r.pnl:,.0f} |")
    if gates:
        L += ["", "## What the risk layer decided", "",
              "| decision | proposals |", "|---|---:|"]
        for k, v in sorted(gates.items(), key=lambda kv: -kv[1]):
            L.append(f"| {k} | {v} |")
    L += ["", "R = profit divided by the money the stop put at risk. "
          "+0.10R means 10 cents earned per $1 risked, on average.", ""]
    return "\n".join(L)
