"""MANAGE: mechanical stops and targets live here, in code. EXIT Bot requests come through the CLI and can only
reduce risk (take profit early, tighten, exit). Stops only move toward profit.

T1 at 2R sells 50% of what FILLED and moves the stop to entry; the rest exits at T2 (3.5R) or on a trailing stop
(1.5R below the high since T1). Time stop: A 7 days, B 24 h. Invalidation (a closed bar below the case's level)
exits at market. Lane A in Alpaca mode: the venue stop-limit handles stops; if price gaps below the stop-limit's
limit, the Engine sells at market.
"""
from __future__ import annotations

import datetime as dt

from . import db, execution, feeds, limits, paper, webhooks
from .config import cfg
from .util import iso, now


class Prices:
    def lane_a(self, symbols):
        return feeds.alpaca_quotes(symbols) if symbols else {}

    def lane_a_last_close(self, symbol):
        bars = feeds.cached_bars(symbol)
        return bars[-1]["c"] if bars else None

    def lane_b(self, mint, qty):
        dec = db.get_state(f"decimals:{mint}", 6)
        q = execution.QUOTES.lane_b_sell(mint, qty, dec)
        return (q["usd"] / qty) if q and qty > 0 else None


PRICES = Prices()


def tighten(pid: str, new_stop: float, reason: str, actor: str, source: str) -> dict:
    from .permissions import require_not_riskier
    cur = paper.current_stop(pid)
    require_not_riskier(actor, "stop_long", cur, new_stop, f"stop {pid}")
    if new_stop <= cur:
        return {"ok": True, "unchanged": True, "stop": cur}
    p = db.one("SELECT lane FROM positions WHERE id=?", (pid,))
    paper.position_event(pid, "STOP", new_stop, reason, source, actor)
    if p["lane"] == "A":
        execution.ensure_stop(pid)
    return {"ok": True, "stop": new_stop, "was": cur}


def _event_once(pid, kind, summary):
    key = f"pevent:{pid}:{kind}"
    if db.get_state(key):
        return
    db.set_state(key, iso(now()))
    p = db.one("SELECT lane FROM positions WHERE id=?", (pid,))
    webhooks.dispatch("position-event", pid, p["lane"], None, summary)


def manage_position(pid: str, price: float, last_close: float | None) -> list[str]:
    acts = []
    p = dict(db.one("SELECT * FROM positions WHERE id=?", (pid,)))
    if paper.is_closed(pid):
        return acts
    qty = paper.position_qty(pid)
    if qty <= 1e-12:
        execution.after_exit(pid, "no qty left")
        return acts
    paper.set_mark(p["lane"], p["symbol"], price)
    r_unit = p["entry"] - p["stop"]
    stop = paper.current_stop(pid)
    t1_done = paper.last_event(pid, "T1_DONE") is not None
    venue = p["lane"] == "A" and execution.brk.lane_a_broker() is not None
    tstop = paper.time_stop_at(pid)
    if now() >= tstop:
        execution.exit_position(pid, qty, "time stop", "ENGINE", "engine")
        return acts + ["time stop"]
    if tstop - now() <= dt.timedelta(hours=2):
        _event_once(pid, "time2h", f"{p['symbol']}: time stop within 2h")
    if last_close is not None and last_close < p["invalidation"]:
        execution.exit_position(pid, qty, f"invalidation: close {last_close:.6g} < {p['invalidation']:.6g}",
                                "ENGINE", "bars")
        return acts + ["invalidation"]
    if venue:
        gap_floor = stop * (1 - limits.get("A.stop_limit_offset"))
        if price < gap_floor:
            execution.exit_position(pid, qty, f"gap through stop-limit ({price:.6g} < {gap_floor:.6g}): market",
                                    "ENGINE", "quote")
            return acts + ["gap exit"]
    elif price <= stop:
        execution.exit_position(pid, qty, f"stop {stop:.6g} hit at {price:.6g}", "ENGINE", "quote")
        return acts + ["stop"]
    if not t1_done and price >= p["t1"]:
        buys = db.one("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE position_id=? AND side='buy'", (pid,))["q"]
        execution.exit_position(pid, min(qty, buys * 0.5), "T1 2R: sell 50% of filled", "ENGINE", "quote",
                                purpose="T1")
        paper.position_event(pid, "T1_DONE", price, "T1 hit", "quote", "ENGINE")
        tighten(pid, p["entry"], "T1 hit: stop to entry", "ENGINE", "engine")
        db.set_state(f"hw:{pid}", price)
        _event_once(pid, "t1", f"{p['symbol']}: T1 hit, half sold, stop at entry")
        acts.append("T1")
        t1_done = True
        qty = paper.position_qty(pid)
    if t1_done and qty > 1e-12:
        if price >= p["t2"]:
            execution.exit_position(pid, qty, "T2 3.5R", "ENGINE", "quote", purpose="T2")
            return acts + ["T2"]
        hw = max(db.get_state(f"hw:{pid}", price), price)
        db.set_state(f"hw:{pid}", hw)
        trail = hw - cfg()["desk"]["trail_r"] * r_unit
        if trail > paper.current_stop(pid):
            tighten(pid, trail, "trailing stop", "ENGINE", "engine")
            acts.append("trail")
    return acts


def manage_all() -> dict:
    out = {}
    a_ids = paper.open_positions("A")
    syms = sorted({db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"] for pid in a_ids})
    quotes = PRICES.lane_a(syms) if syms else {}
    execution.poll_stops()
    for pid in a_ids:
        if paper.is_closed(pid):
            continue
        s = db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"]
        q = quotes.get(s)
        if not q:
            out[pid] = ["no quote"]
            continue
        out[pid] = manage_position(pid, q["bid"], PRICES.lane_a_last_close(s))
    for pid in paper.open_positions("B"):
        s = db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"]
        px = PRICES.lane_b(s, paper.position_qty(pid))
        if px is None:
            out[pid] = ["no quote"]
            continue
        out[pid] = manage_position(pid, px, None)
    execution.stop_deadline_check()
    return out


def book_review_due() -> bool:
    if not (paper.open_positions("A") or paper.open_positions("B")):
        return False
    key = f"book_review:{now().strftime('%Y-%m-%d')}"
    if db.get_state(key):
        return False
    db.set_state(key, iso(now()))
    webhooks.dispatch("book-review", f"BOOK-{now().strftime('%Y%m%d')}", None, None,
                      f"daily book review: {len(paper.open_positions('A')) + len(paper.open_positions('B'))} open")
    return True

