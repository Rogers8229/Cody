"""Paper ledger: positions, fills, receipts, equity. Lane equity comes from this ledger, never from venue cash.

No receipt = it didn't happen: `record_fill` refuses a fill without a receipt kind and reference.
"""
from __future__ import annotations

from . import db
from .config import cfg
from .util import iso, new_id, now, parse_ts

EPS = 1e-12


class ReceiptMissing(ValueError):
    pass


def bankroll(lane: str) -> float:
    return float(cfg()["lanes"][lane]["bankroll"])


def mark(lane: str, symbol: str):
    return db.get_state(f"mark:{lane}:{symbol}")


def set_mark(lane: str, symbol: str, price: float) -> None:
    db.set_state(f"mark:{lane}:{symbol}", float(price))


def record_fill(*, position_id: str, lane: str, symbol: str, side: str, qty: float, price: float, fee: float,
                receipt_kind: str, receipt_ref: str, label: str, reason: str, order_id: str | None = None,
                corrects_fill_id: int | None = None, ts: str | None = None) -> int:
    from . import RELEASE
    if not receipt_kind or not receipt_ref:
        raise ReceiptMissing("fill without receipt refused")
    if label not in ("PAPER", "SHADOW"):
        raise ValueError("this build records PAPER or SHADOW fills only")
    if qty <= 0 or price <= 0:
        raise ValueError("fill qty and price must be positive")
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell (spot only)")
    if side == "sell" and qty > position_qty(position_id) + 1e-9:
        raise ValueError("sell larger than held qty refused (spot only, no shorts)")
    return db.insert("fills", {
        "order_id": order_id, "position_id": position_id, "lane": lane, "symbol": symbol, "side": side, "qty": qty,
        "price": price, "fee": fee, "ts": ts or iso(now()), "receipt_kind": receipt_kind, "receipt_ref": receipt_ref,
        "label": label, "release": RELEASE, "reason": reason, "corrects_fill_id": corrects_fill_id})


def open_position(*, ticket_id, lane, symbol, setup, narrative, entry, stop, t1, t2, invalidation, time_stop_hours,
                  setup_version, limits_snapshot, label="PAPER") -> str:
    from . import RELEASE
    import datetime as dt
    if stop <= 0 or stop >= entry:
        raise ValueError("no stop, no trade: stop must be below entry for a long")
    pid = new_id("POS")
    db.insert("positions", {
        "id": pid, "ticket_id": ticket_id, "lane": lane, "symbol": symbol, "setup": setup, "narrative": narrative,
        "entry": entry, "stop": stop, "t1": t1, "t2": t2, "invalidation": invalidation,
        "time_stop_at": iso(now() + dt.timedelta(hours=time_stop_hours)), "label": label, "ts": iso(now()),
        "release": RELEASE, "setup_version": setup_version, "limits_snapshot": limits_snapshot})
    return pid


def position_event(pid: str, event: str, value, reason: str, source: str, actor: str) -> None:
    db.insert("position_events", {"position_id": pid, "event": event, "value": str(value), "reason": reason,
                                  "source": source, "actor": actor, "ts": iso(now())})


def position_qty(pid: str) -> float:
    r = db.one("SELECT COALESCE(SUM(CASE WHEN side='buy' THEN qty ELSE -qty END),0) AS q FROM fills "
               "WHERE position_id=? AND corrects_fill_id IS NULL", (pid,))
    return float(r["q"])


def last_event(pid: str, event: str):
    r = db.one("SELECT value FROM position_events WHERE position_id=? AND event=? ORDER BY id DESC LIMIT 1",
               (pid, event))
    return r["value"] if r else None


def current_stop(pid: str) -> float:
    v = last_event(pid, "STOP")
    if v is not None:
        return float(v)
    return float(db.one("SELECT stop FROM positions WHERE id=?", (pid,))["stop"])


def time_stop_at(pid: str):
    v = last_event(pid, "TIME_STOP")
    if v is not None:
        return parse_ts(v)
    return parse_ts(db.one("SELECT time_stop_at FROM positions WHERE id=?", (pid,))["time_stop_at"])


def narratives(pid: str) -> set[str]:
    base = db.one("SELECT narrative FROM positions WHERE id=?", (pid,))["narrative"]
    out = {base}
    for r in db.q("SELECT value FROM position_events WHERE position_id=? AND event='NARRATIVE'", (pid,)):
        out.add(r["value"])
    return out


def is_closed(pid: str) -> bool:
    return last_event(pid, "CLOSED") is not None


def position(pid: str) -> dict:
    p = dict(db.one("SELECT * FROM positions WHERE id=?", (pid,)))
    p["qty"] = position_qty(pid)
    p["current_stop"] = current_stop(pid)
    p["t1_done"] = last_event(pid, "T1_DONE") is not None
    p["closed"] = is_closed(pid)
    p["narratives"] = sorted(narratives(pid))
    p["time_stop_at"] = time_stop_at(pid).strftime("%Y-%m-%dT%H:%M:%SZ")
    p["mark"] = mark(p["lane"], p["symbol"])
    p["pnl_usd"] = position_pnl(pid)
    return p


def open_positions(lane: str | None = None, label: str = "PAPER") -> list[str]:
    rows = db.q("SELECT id FROM positions WHERE label=?" + (" AND lane=?" if lane else ""),
                (label, lane) if lane else (label,))
    return [r["id"] for r in rows if not is_closed(r["id"])]


def position_pnl(pid: str) -> float:
    rows = db.q("SELECT side, qty, price, fee FROM fills WHERE position_id=? AND corrects_fill_id IS NULL", (pid,))
    cash = 0.0
    for r in rows:
        cash += (-1 if r["side"] == "buy" else 1) * r["qty"] * r["price"] - r["fee"]
    q = position_qty(pid)
    if q > EPS:
        p = db.one("SELECT lane, symbol, entry FROM positions WHERE id=?", (pid,))
        m = mark(p["lane"], p["symbol"]) or p["entry"]
        cash += q * m
    return cash


def initial_risk_usd(pid: str) -> float:
    p = db.one("SELECT entry, stop FROM positions WHERE id=?", (pid,))
    buys = db.one("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE position_id=? AND side='buy' "
                  "AND corrects_fill_id IS NULL", (pid,))["q"]
    return max(float(buys) * (p["entry"] - p["stop"]), EPS)


def position_r(pid: str) -> float:
    return position_pnl(pid) / initial_risk_usd(pid)


def lane_equity(lane: str) -> float:
    rows = db.q("SELECT side, qty, price, fee FROM fills WHERE lane=? AND label='PAPER' AND corrects_fill_id IS NULL",
                (lane,))
    cash = bankroll(lane)
    for r in rows:
        cash += (-1 if r["side"] == "buy" else 1) * r["qty"] * r["price"] - r["fee"]
    for pid in open_positions(lane):
        p = db.one("SELECT symbol, entry FROM positions WHERE id=?", (pid,))
        cash += position_qty(pid) * (mark(lane, p["symbol"]) or p["entry"])
    return cash


def desk_equity() -> float:
    return lane_equity("A") + lane_equity("B")


def closed_results(limit: int = 50) -> list[dict]:
    """Most recent closed PAPER positions, newest first, with their R and close time."""
    rows = db.q("SELECT p.id, p.lane, p.symbol, p.setup, e.ts AS closed_at FROM positions p JOIN position_events e "
                "ON e.position_id=p.id AND e.event='CLOSED' WHERE p.label='PAPER' ORDER BY e.id DESC LIMIT ?",
                (limit,))
    return [{"id": r["id"], "lane": r["lane"], "symbol": r["symbol"], "setup": r["setup"],
             "closed_at": r["closed_at"], "r": position_r(r["id"]), "pnl": position_pnl(r["id"])} for r in rows]
