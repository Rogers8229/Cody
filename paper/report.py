#!/usr/bin/env python3
"""Scoreboard: the two paper bots against each other and against the backtest.

    python3 paper/report.py            # from the repo root
    python3 paper/report.py --days 7   # only trades closed in the last 7 days

Reads freqtrade's own trade databases (freqtrade_user_data/paper-*.sqlite)
and its latest backtest (freqtrade_user_data/backtest_results/, written by
paper/backtest.bat or the first start). Standard library only, so it runs
without installing anything.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USER_DATA = ROOT / "freqtrade_user_data"
BOTS = {
    "gambler": USER_DATA / "paper-gambler.sqlite",
    "gambler-ta": USER_DATA / "paper-gambler-ta.sqlite",
}
STRATEGY = {"gambler": "CodyGambler", "gambler-ta": "CodyGamblerTA"}
BACKTESTS = USER_DATA / "backtest_results"
WALLET = 1000.0  # dry_run_wallet in config.paper.json


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace(" ", "T"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load(path: Path, since: datetime | None) -> dict:
    out = {"exists": path.exists(), "closed": [], "open": 0, "first": None}
    if not path.exists():
        return out
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT pair, is_open, open_date, close_date, close_profit_abs, "
            "close_profit, exit_reason FROM trades").fetchall()
    except sqlite3.OperationalError:
        return out  # bot has started but not created its tables yet
    finally:
        con.close()
    for pair, is_open, od, cd, pnl, pct, reason in rows:
        opened = _parse(od)
        if opened and (out["first"] is None or opened < out["first"]):
            out["first"] = opened
        if is_open:
            out["open"] += 1
            continue
        closed = _parse(cd)
        if since and closed and closed < since:
            continue
        out["closed"].append({"pair": pair, "pnl": pnl or 0.0,
                              "pct": pct or 0.0, "reason": reason or "?"})
    return out


def load_backtest(folder: Path = BACKTESTS) -> dict[str, dict]:
    """Per-strategy summary of freqtrade's latest backtest, or {} if none."""
    try:
        name = json.loads((folder / ".last_result.json").read_text())[
            "latest_backtest"]
        with zipfile.ZipFile(folder / name) as z:
            data = json.loads(z.read(Path(name).with_suffix(".json").name))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return {}
    out = {}
    for strat, s in data.get("strategy", {}).items():
        out[strat] = {"trades": s["total_trades"],
                      "pnl": s["profit_total_abs"],
                      "days": max(1, s["backtest_days"]),
                      "start": s["backtest_start"][:10],
                      "end": s["backtest_end"][:10],
                      "wallet": s.get("starting_balance") or WALLET}
    return out


def summarise(name: str, d: dict, bt: dict | None) -> None:
    print(f"\n{name}  ({STRATEGY[name]})")
    print("-" * 60)
    if not d["exists"]:
        print("  no database yet: is the bot running? (paper/start.bat)")
    else:
        t = d["closed"]
        pnl = sum(x["pnl"] for x in t)
        wins = sum(1 for x in t if x["pnl"] > 0)
        days = 0.0
        if d["first"]:
            days = (datetime.now(timezone.utc) - d["first"]).total_seconds() / 86400
        print(f"  closed trades : {len(t):5d}    open now: {d['open']}")
        print(f"  win rate      : {wins / len(t):6.1%}" if t else "  win rate      :     -")
        print(f"  paper P/L     : ${pnl:+9.2f}   ({pnl / WALLET:+.2%} of ${WALLET:,.0f})")
        if days >= 1:
            print(f"  pace, 30 days : ${pnl / days * 30:+9.2f}   over {days:.1f} days so far")
        reasons: dict[str, list[float]] = {}
        for x in t:
            reasons.setdefault(x["reason"], []).append(x["pnl"])
        for r, v in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
            print(f"    {r:18s} {len(v):4d} trades  ${sum(v):+9.2f}")
    if bt:
        per30 = bt["pnl"] / bt["days"] * 30 * WALLET / bt["wallet"]
        print(f"  backtest said : ${per30:+9.2f} per 30 days  ({bt['trades']} trades, "
              f"{bt['start']} to {bt['end']})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=float,
                    help="only count trades closed in the last N days")
    a = ap.parse_args(argv)
    since = (datetime.now(timezone.utc) - timedelta(days=a.days)
             if a.days else None)
    print("Cody paper trading: pretend money, real Kraken prices")
    data = {n: load(p, since) for n, p in BOTS.items()}
    bts = load_backtest()
    for n, d in data.items():
        summarise(n, d, bts.get(STRATEGY[n]))
    if not bts:
        print("\nNo backtest yet: run paper/backtest.bat (or ./paper/start.sh "
              "--backtest-only).")
    n_closed = min(len(d["closed"]) for d in data.values())
    print()
    if n_closed < 30:
        print(f"Too early to judge: fewer than 30 closed trades per bot "
              f"({n_closed} so far). Give it a few weeks.")
    else:
        a_, b_ = (sum(x["pnl"] for x in data[k]["closed"]) for k in BOTS)
        lead = "gambler-ta" if b_ > a_ else "gambler"
        print(f"{lead} is ahead by ${abs(b_ - a_):.2f}. Real money only if a "
              "bot is still profitable after several weeks, after fees.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
