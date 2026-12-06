"""Sizing and exposure limits. Every number comes from engine.limits (the database), never from a Bot.

size = (lane equity x RISK_PER_TRADE) / |entry - stop|, capped by MAX_POSITION and the liquidity/depth cap,
halved in a NERVOUS regime, halved again during a LOSS_STREAK, rounded down, never above the court-approved size.
"""
from __future__ import annotations

import datetime as dt

from . import db, limits, paper
from .util import floor_qty, now, parse_ts


def open_risk_usd() -> float:
    total = 0.0
    for lane in ("A", "B"):
        for pid in paper.open_positions(lane):
            p = db.one("SELECT entry FROM positions WHERE id=?", (pid,))
            stop = paper.current_stop(pid)
            q = paper.position_qty(pid)
            total += max(0.0, q * (p["entry"] - stop))
    return total


def loss_streak_active() -> bool:
    n = int(limits.get("desk.loss_streak"))
    hours = limits.get("desk.loss_streak_hours")
    res = paper.closed_results(limit=n)
    if len(res) < n or any(r["r"] >= 0 for r in res):
        return False
    return now() - parse_ts(res[0]["closed_at"]) < dt.timedelta(hours=hours)


def size(lane: str, entry: float, stop: float, liquidity_usd: float | None, regime: str,
         approved_qty: float | None = None) -> tuple[float, list[str]]:
    notes: list[str] = []
    if stop <= 0 or stop >= entry:
        return 0.0, ["no stop, no trade: stop must be below entry"]
    eq = paper.lane_equity(lane)
    risk_usd = eq * limits.get(f"{lane}.risk_per_trade")
    qty = risk_usd / (entry - stop)
    notes.append(f"risk ${risk_usd:.2f} / {entry - stop:.10g} per unit = {qty:.6g}")
    cap_pos = eq * limits.get(f"{lane}.max_position") / entry
    if qty > cap_pos:
        qty = cap_pos
        notes.append(f"capped by MAX_POSITION to {qty:.6g}")
    if liquidity_usd is None or liquidity_usd <= 0:
        return 0.0, notes + ["no liquidity/depth figure: size cap unknown, no trade"]
    cap_liq = liquidity_usd * limits.get("desk.liquidity_cap") / entry
    if qty > cap_liq:
        qty = cap_liq
        notes.append(f"capped by liquidity/depth cap to {qty:.6g}")
    if regime == "NERVOUS":
        qty *= 0.5
        notes.append("NERVOUS regime: halved")
    if loss_streak_active():
        qty *= 0.5
        notes.append("LOSS_STREAK: halved")
    if approved_qty is not None and qty > approved_qty:
        qty = approved_qty
        notes.append("capped at court-approved size")
    qty = floor_qty(qty, entry)
    return qty, notes


def exposure_failures(lane: str, narrative: str | None, new_risk_usd: float) -> list[str]:
    fails = []
    open_lane = paper.open_positions(lane)
    open_all = paper.open_positions("A") + paper.open_positions("B")
    if len(open_lane) >= limits.get(f"{lane}.max_open"):
        fails.append(f"MAX_OPEN lane {lane}: {len(open_lane)} open")
    if len(open_all) >= limits.get("desk.max_open_total"):
        fails.append(f"MAX_OPEN total: {len(open_all)} open")
    cap = limits.get("desk.max_open_risk") * paper.desk_equity()
    cur = open_risk_usd()
    if cur + new_risk_usd > cap + 1e-9:
        fails.append(f"MAX_OPEN_RISK: open ${cur:.2f} + new ${new_risk_usd:.2f} > cap ${cap:.2f}")
    if narrative:
        held = sum(1 for pid in open_all if narrative in paper.narratives(pid))
        if held >= limits.get("desk.max_per_narrative"):
            fails.append(f"MAX_PER_NARRATIVE: '{narrative}' already held")
    else:
        fails.append("no narrative tag: MAX_PER_NARRATIVE cannot be checked")
    return fails


def risk_left_usd() -> float:
    return max(0.0, limits.get("desk.max_open_risk") * paper.desk_equity() - open_risk_usd())
