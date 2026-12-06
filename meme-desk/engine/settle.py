"""SETTLE after downtime: replay the missed candles for every open VIRTUAL position (Lane B, and Lane A when it runs
virtual). A gap through a stop fills at the first price beyond it (the bar's open when it opens below the stop),
never better than the candles allow. If a bar touches both the stop and a target, the stop is assumed first.
Lane A in Alpaca mode needs no replay: its stops were resting at the venue; poll_stops records what filled.
"""
from __future__ import annotations

import datetime as dt

from . import db, execution, feeds, journal, paper
from .config import cfg
from .util import iso, now, parse_ts


class BarSource:
    def lane_a(self, symbol, start):
        return feeds.alpaca_bars(symbol, start, timeframe="5Min")

    def lane_b(self, mint, start):
        pool = db.get_state(f"pool:{mint}")
        if not pool:
            return []
        return [b for b in feeds.gecko_ohlcv(pool, 5, 1000) if b["t"] >= start]


BARS = BarSource()
REAL_DOWNTIME_SECONDS = 900  # in tick mode, gaps shorter than this are the normal tick interval, not an outage


def _fill_virtual(pid, qty, price, bar_t, reason, purpose="EXIT"):
    p = dict(db.one("SELECT * FROM positions WHERE id=?", (pid,)))
    n = len(db.q("SELECT id FROM orders WHERE position_id=? AND purpose IN ('EXIT','T1','T2')", (pid,))) + 1
    oid = f"MEME-{pid}-X{n}"
    execution._new_order(oid, ticket_id=p["ticket_id"], position_id=pid, lane=p["lane"], symbol=p["symbol"],
                         side="sell", type_="market", qty=qty, limit_price=None, stop_price=None, purpose=purpose)
    execution._event(oid, "PLACED", "settle")
    execution._record_fill(oid, qty, price, "settle-bar", f"bar@{bar_t}", reason)
    execution._event(oid, "DONE", "settle")
    paper.position_event(pid, purpose, qty, reason, "settle", "ENGINE")


def replay(pid: str, bars: list[dict]) -> list[str]:
    """Apply stop/T1/T2/trail/time stop to missed bars, in order. Returns what happened."""
    p = dict(db.one("SELECT * FROM positions WHERE id=?", (pid,)))
    acts = []
    r_unit = p["entry"] - p["stop"]
    trail_r = cfg()["desk"]["trail_r"]
    for b in bars:
        if paper.is_closed(pid):
            break
        qty = paper.position_qty(pid)
        if qty <= 1e-12:
            execution.after_exit(pid, "settled")
            break
        stop = paper.current_stop(pid)
        t1_done = paper.last_event(pid, "T1_DONE") is not None
        if parse_ts(b["t"]) >= paper.time_stop_at(pid):
            _fill_virtual(pid, qty, b["o"], b["t"], "settle: time stop at bar open")
            execution.after_exit(pid, "time stop (settle)")
            acts.append(f"{b['t']} time stop @ {b['o']:.6g}")
            break
        if b["l"] <= stop:
            px = min(stop, b["o"])
            _fill_virtual(pid, qty, px, b["t"], f"settle: stop {stop:.6g} (gap fill {px:.6g})")
            execution.after_exit(pid, "stop (settle)")
            acts.append(f"{b['t']} stop @ {px:.6g}")
            break
        if not t1_done and b["h"] >= p["t1"]:
            buys = db.one("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE position_id=? AND side='buy'", (pid,))["q"]
            _fill_virtual(pid, min(qty, buys * 0.5), p["t1"], b["t"], "settle: T1", purpose="T1")
            paper.position_event(pid, "T1_DONE", p["t1"], "T1 hit (settle)", "settle", "ENGINE")
            paper.position_event(pid, "STOP", p["entry"], "T1: stop to entry (settle)", "settle", "ENGINE")
            db.set_state(f"hw:{pid}", b["h"])
            acts.append(f"{b['t']} T1 @ {p['t1']:.6g}")
            t1_done = True
            qty = paper.position_qty(pid)
        if t1_done and qty > 1e-12:
            if b["h"] >= p["t2"]:
                _fill_virtual(pid, qty, p["t2"], b["t"], "settle: T2", purpose="T2")
                execution.after_exit(pid, "T2 (settle)")
                acts.append(f"{b['t']} T2 @ {p['t2']:.6g}")
                break
            hw = max(db.get_state(f"hw:{pid}", b["h"]), b["h"])
            db.set_state(f"hw:{pid}", hw)
            trail = hw - trail_r * r_unit
            if trail > paper.current_stop(pid):  # applies from the NEXT bar (no same-bar hindsight)
                paper.position_event(pid, "STOP", trail, "trailing (settle)", "settle", "ENGINE")
        paper.set_mark(p["lane"], p["symbol"], b["c"])
    return acts


def after_downtime() -> dict | None:
    """Called once at Engine start. Detects downtime from the last Engine heartbeat and settles virtual positions."""
    last = db.get_state("hb:engine")
    if not last:
        return None
    gap = (now() - parse_ts(last)).total_seconds()
    if gap < 120:
        return None
    effects = {}
    alpaca_mode = execution.brk.lane_a_broker() is not None
    for lane in ("A", "B"):
        if lane == "A" and alpaca_mode:
            continue
        for pid in paper.open_positions(lane):
            sym = db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"]
            try:
                bars = BARS.lane_a(sym, last) if lane == "A" else BARS.lane_b(sym, last)
            except Exception as e:
                effects[pid] = [f"no bars to settle: {type(e).__name__}"]
                continue
            effects[pid] = replay(pid, sorted(bars, key=lambda b: b["t"])) or ["no stop/target touched"]
    real_downtime = gap >= REAL_DOWNTIME_SECONDS or db.get_state("run_mode") != "tick"
    if real_downtime:
        db.insert("downtime", {"start_ts": last, "end_ts": iso(now()), "seconds": gap, "effect": effects,
                               "ts": iso(now())})
        journal.append_md("halts.md", f"- {iso(now())} | DOWNTIME {gap / 60:.0f} min since {last} | "
                                      f"settled: {effects}")
        from . import alerts
        alerts.alert("restart", f"Engine restarted after {dt.timedelta(seconds=int(gap))} down. Settled: "
                                f"{sum(1 for v in effects.values() if v)} position(s).")
    return {"seconds": gap, "effects": effects, "logged_as_downtime": real_downtime}
