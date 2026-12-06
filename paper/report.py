#!/usr/bin/env python3
"""Compare the two paper bots with each other and with the backtest.

    python3 paper/report.py            # from the repo root
    python3 paper/report.py --days 7   # only trades closed in the last 7 days

Reads freqtrade's own trade databases (freqtrade_user_data/paper-*.sqlite).
Standard library only, so it runs without installing anything.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOTS = {
    "defaults": ROOT / "freqtrade_user_data" / "paper-defaults.sqlite",
    "winner": ROOT / "freqtrade_user_data" / "paper-winner.sqlite",
}
WALLET = 1000.0  # dry_run_wallet in config.paper.json

# What the backtests said, per 30 days on a $4,000 slice -> scaled to $1,000.
# Simulated markets only; see README "Checking Cody with outside engines".
BACKTEST_30D = {
    "defaults": {"at signal": 553 / 4, "1 min late": 75 / 4},
    "winner": {"at signal": 1466 / 4, "1 min late": 768 / 4},
}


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


def summarise(name: str, d: dict) -> None:
    print(f"\n{name}")
    print("-" * 52)
    if not d["exists"]:
        print("  no database yet: is the bot running? (./paper/start.sh)")
        return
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
        per30 = pnl / days * 30
        bt = BACKTEST_30D[name]
        print(f"  pace, 30 days : ${per30:+9.2f}   over {days:.1f} days so far")
        print(f"  backtest said : ${bt['at signal']:+9.2f} filling at the signal, "
              f"${bt['1 min late']:+.2f} one minute late")
    reasons: dict[str, list[float]] = {}
    for x in t:
        reasons.setdefault(x["reason"], []).append(x["pnl"])
    for r, v in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
        print(f"    {r:16s} {len(v):4d} trades  ${sum(v):+9.2f}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=float,
                    help="only count trades closed in the last N days")
    a = ap.parse_args(argv)
    since = (datetime.now(timezone.utc) - timedelta(days=a.days)
             if a.days else None)
    print("Cody paper trading: pretend money, real Kraken prices")
    data = {n: load(p, since) for n, p in BOTS.items()}
    for n, d in data.items():
        summarise(n, d)
    n_closed = min(len(d["closed"]) for d in data.values())
    print()
    if n_closed < 30:
        print(f"Too early to judge: fewer than 30 closed trades per bot "
              f"({n_closed} so far). Give it a few weeks.")
    else:
        a_, b_ = (sum(x["pnl"] for x in data[k]["closed"]) for k in BOTS)
        lead = "winner" if b_ > a_ else "defaults"
        print(f"{lead} is ahead by ${abs(b_ - a_):.2f}. Real money only if a "
              "bot is still profitable after several weeks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
