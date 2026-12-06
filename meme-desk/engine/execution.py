"""Orders are code. Entry, stop placement, exits, partial fills, receipts, idempotency.

Rules enforced here:
- The stop goes in WITH the fill (never before): Lane A venue stop-limit for exactly the filled qty within 60 s,
  else the trade is closed at market. Lane B and Lane A-virtual use software stops.
- Exits are sized to what actually filled. Same ticket -> same client_order_id -> one order, ever.
- Only orders recorded in our own orders table are ever cancelled. No account-wide calls exist.
- Every fill has a receipt (venue order id, or quote id + time) or it is refused by the ledger.
"""
from __future__ import annotations

import json

from . import broker as brk
from . import db, feeds, journal, limits, paper
from .config import cfg
from .util import iso, now, parse_ts

TERMINAL = ("CANCELLED", "REJECTED", "DONE", "MISSED")


class Quotes:
    """Live price provider for virtual fills. Simulations replace `QUOTES` with a scripted one."""

    def book(self, symbol):
        return feeds.alpaca_orderbook(symbol)

    def lane_b_sell(self, mint, qty, decimals):
        sol = feeds.sol_usd()
        q = feeds.jupiter_quote(mint, feeds.SOL_MINT, int(qty * 10 ** decimals))
        if not q or not sol:
            return None
        return {"usd": q["out"] / feeds.LAMPORTS * sol, "ref": f"jup:slot{q.get('context_slot')}@{q['fetched_at']}"}

    def lane_b_buy(self, mint, usd, decimals):
        sol = feeds.sol_usd()
        if not sol:
            return None
        q = feeds.jupiter_quote(feeds.SOL_MINT, mint, int(usd / sol * feeds.LAMPORTS))
        if not q:
            return None
        return {"tokens": q["out"] / 10 ** decimals, "ref": f"jup:slot{q.get('context_slot')}@{q['fetched_at']}"}


QUOTES = Quotes()


# ------------------------------------------------------------------ order records

def _event(oid, event, venue=None, **detail):
    db.insert("order_events", {"order_id": oid, "event": event, "venue_order_id": venue, "detail": detail,
                               "ts": iso(now())})


def order_events(oid):
    return db.q("SELECT * FROM order_events WHERE order_id=? ORDER BY id", (oid,))


def order_open(oid) -> bool:
    return not any(e["event"] in TERMINAL for e in order_events(oid))


def venue_id(oid):
    for e in order_events(oid):
        if e["event"] == "PLACED":
            return e["venue_order_id"]
    return None


def filled_qty(oid) -> float:
    return sum(json.loads(e["detail"]).get("qty", 0.0) for e in order_events(oid) if e["event"] == "FILL")


def filled_cost(oid) -> float:
    return sum(json.loads(e["detail"]).get("qty", 0.0) * json.loads(e["detail"]).get("price", 0.0)
               for e in order_events(oid) if e["event"] == "FILL")


def _new_order(oid, *, ticket_id, position_id, lane, symbol, side, type_, qty, limit_price, stop_price, purpose):
    if db.one("SELECT 1 FROM orders WHERE id=?", (oid,)):
        return False
    db.insert("orders", {"id": oid, "ticket_id": ticket_id, "position_id": position_id, "lane": lane,
                         "symbol": symbol, "side": side, "type": type_, "qty": qty, "limit_price": limit_price,
                         "stop_price": stop_price, "purpose": purpose, "ts": iso(now())})
    return True


def open_orders(lane=None):
    rows = db.q("SELECT * FROM orders" + (" WHERE lane=?" if lane else ""), (lane,) if lane else ())
    return [dict(r) for r in rows if order_open(r["id"])]


def fee_rate(lane, purpose="EXIT"):
    """Lane A: a resting limit entry fills as a maker; stops, targets and market exits pay taker. Lane B pays the
    route fees inside the Jupiter quote, plus the network fee and sandwich haircut added in _record_fill."""
    if lane != "A":
        return 0.0
    return cfg()["lanes"]["A"]["fee_maker"] if purpose == "ENTRY" else cfg()["lanes"]["A"]["fee_taker"]


# ------------------------------------------------------------------ entry

def enter(ticket: dict, qty: float, limit_price: float, decimals: int | None = None, bar_minutes: int = 60) -> dict:
    """Place the entry for an ARMED ticket. Idempotent: a ticket can produce one entry order, ever."""
    oid = f"MEME-{ticket['id']}-E"
    if not _new_order(oid, ticket_id=ticket["id"], position_id=None, lane=ticket["lane"], symbol=ticket["symbol"],
                      side="buy", type_="limit", qty=qty, limit_price=limit_price, stop_price=None,
                      purpose="ENTRY"):
        return {"ok": False, "order_id": oid, "error": "duplicate: this ticket already has its one entry order"}
    if ticket["lane"] == "A":
        b = brk.lane_a_broker()
        if b is not None:
            try:
                vid = b.place_limit_buy(oid, ticket["symbol"], qty, limit_price)
            except brk.BrokerError as e:
                _event(oid, "REJECTED", None, error=str(e))
                return {"ok": False, "order_id": oid, "error": str(e)}
            _event(oid, "PLACED", vid, qty=qty, limit=limit_price, mode=b.mode, bar_minutes=bar_minutes)
        else:
            _event(oid, "PLACED", "virtual", qty=qty, limit=limit_price, mode="virtual", bar_minutes=bar_minutes)
    else:
        _event(oid, "PLACED", "virtual-jupiter", qty=qty, limit=limit_price, mode="virtual",
               decimals=decimals)
    poll_entry(oid)
    return {"ok": True, "order_id": oid}


def _ticket(tid):
    return dict(db.one("SELECT * FROM tickets WHERE id=?", (tid,)))


def _ensure_position(oid, first_price: float) -> str:
    """The position is born at the FIRST fill, at the real fill price (never the signal price)."""
    o = db.one("SELECT * FROM orders WHERE id=?", (oid,))
    pid = db.get_state(f"pos_of:{oid}")
    if pid:
        return pid
    t = _ticket(o["ticket_id"])
    r_unit = first_price - t["stop"]  # targets in R from the REAL fill, never from the planned or signal price
    pid = paper.open_position(ticket_id=t["id"], lane=t["lane"], symbol=t["symbol"], setup=t["setup"],
                              narrative=t["narrative"], entry=first_price, stop=t["stop"],
                              t1=first_price + cfg()["desk"]["t1_r"] * r_unit,
                              t2=first_price + cfg()["desk"]["t2_r"] * r_unit, invalidation=t["invalidation"],
                              time_stop_hours=limits.get(f"{t['lane']}.time_stop_hours"),
                              setup_version=t["setup_version"], limits_snapshot=t["limits_snapshot"])
    db.set_state(f"pos_of:{oid}", pid)
    db.set_state(f"pos_opened:{pid}", iso(now()))
    return pid


def _record_fill(oid, qty, price, receipt_kind, receipt_ref, reason):
    o = db.one("SELECT * FROM orders WHERE id=?", (oid,))
    _event(oid, "FILL", venue_id(oid), qty=qty, price=price)
    if o["purpose"] == "ENTRY":
        pid = _ensure_position(oid, price)
    else:
        pid = o["position_id"]
    fee = qty * price * fee_rate(o["lane"], o["purpose"])
    if o["lane"] == "B":
        fee += float(limits.get("B.network_fee_usd")) + qty * price * limits.get("B.sandwich_haircut")
    paper.record_fill(position_id=pid, lane=o["lane"], symbol=o["symbol"], side=o["side"], qty=qty, price=price,
                      fee=fee, receipt_kind=receipt_kind, receipt_ref=receipt_ref, label="PAPER", reason=reason,
                      order_id=oid)
    journal.append_csv("fills.csv", {"ts": iso(now()), "order": oid, "position": pid, "lane": o["lane"],
                                     "symbol": o["symbol"], "side": o["side"], "qty": qty, "price": price,
                                     "fee": round(fee, 6), "receipt": f"{receipt_kind}:{receipt_ref}",
                                     "label": "PAPER"})
    return pid


def poll_entry(oid) -> None:
    o = db.one("SELECT * FROM orders WHERE id=?", (oid,))
    if not order_open(oid):
        return
    lane = o["lane"]
    done_qty = filled_qty(oid)
    if lane == "A" and venue_id(oid) not in ("virtual",):
        b = brk.lane_a_broker()
        st = b.status(venue_id(oid))
        delta = st["filled_qty"] - done_qty
        if delta > 1e-12 and st["avg_price"]:
            px = (st["avg_price"] * st["filled_qty"] - filled_cost(oid)) / delta
            pid = _record_fill(oid, delta, px, "alpaca-order", venue_id(oid), "entry fill")
            ensure_stop(pid)
        if st["status"] == "filled":
            _event(oid, "DONE", venue_id(oid))
            return
        if st["status"] in ("canceled", "expired", "rejected"):
            _event(oid, "CANCELLED", venue_id(oid), venue_status=st["status"])
            return
    elif lane == "A":
        book = QUOTES.book(o["symbol"])
        if book:
            px = feeds.walk_book(book["asks"], o["qty"] - done_qty)
            if px is not None and px <= o["limit_price"]:
                pid = _record_fill(oid, o["qty"] - done_qty, px, "alpaca-orderbook", f"book@{book.get('t')}",
                                   "entry fill (virtual, book walk)")
                ensure_stop(pid)
                _event(oid, "DONE", "virtual")
                return
    else:  # Lane B: virtual fill at a live Jupiter quote for our exact size, or the trade does not exist
        dec = json.loads(order_events(oid)[0]["detail"]).get("decimals") or 6
        q = QUOTES.lane_b_buy(o["symbol"], o["qty"] * o["limit_price"], dec)
        if q is None or q["tokens"] <= 0:
            _event(oid, "MISSED", "virtual-jupiter", reason="no route for our size: the trade does not exist")
            return
        px = (o["qty"] * o["limit_price"]) / q["tokens"]
        if px > o["limit_price"] * 1.02:
            _event(oid, "MISSED", "virtual-jupiter", reason=f"quote {px:.3g} > limit +2%: never chase")
            return
        pid = _record_fill(oid, q["tokens"], px, "jupiter-quote", q["ref"], "entry fill (virtual, Jupiter)")
        ensure_stop(pid)
        _event(oid, "DONE", "virtual-jupiter")
        return
    # unfilled too long -> cancel, log missed, never chase
    bars = limits.get("A.fill_wait_bars")
    age_min = (now() - parse_ts(o["ts"])).total_seconds() / 60
    bar_min = json.loads(order_events(oid)[0]["detail"]).get("bar_minutes") or cfg()["lanes"]["A"]["bar_minutes"]
    if age_min >= bars * bar_min:
        vid = venue_id(oid)
        if vid and vid != "virtual":
            brk.lane_a_broker().cancel(vid)
        _event(oid, "MISSED", vid, reason=f"unfilled after {bars:.0f} bars: cancelled, never chase",
               partial_qty=filled_qty(oid))
        journal.append_md("kills.md", f"- {iso(now())} | {o['symbol']} | entry MISSED (unfilled {bars:.0f} bars)")


# ------------------------------------------------------------------ stops

def pending_sell_qty(pid) -> float:
    """Qty already promised to open (not yet filled) exit orders. Stops and new exits may only use the rest."""
    tot = 0.0
    for r in db.q("SELECT id, qty FROM orders WHERE position_id=? AND side='sell' AND purpose IN ('EXIT','T1','T2')",
                  (pid,)):
        if order_open(r["id"]):
            tot += max(0.0, r["qty"] - filled_qty(r["id"]))
    return tot


def active_stop_order(pid):
    for r in db.q("SELECT id FROM orders WHERE position_id=? AND purpose='STOP' ORDER BY ts DESC", (pid,)):
        if order_open(r["id"]):
            return r["id"]
    return None


def ensure_stop(pid) -> None:
    p = db.one("SELECT * FROM positions WHERE id=?", (pid,))
    qty = paper.position_qty(pid) - pending_sell_qty(pid)
    if qty <= 1e-12:
        return
    stop = paper.current_stop(pid)
    b = brk.lane_a_broker() if p["lane"] == "A" else None
    if b is None:
        if paper.last_event(pid, "STOP_LIVE") is None:
            paper.position_event(pid, "STOP_LIVE", "software", "software stop armed with the fill", "engine",
                                 "ENGINE")
        return
    cur = active_stop_order(pid)
    if cur:
        o = db.one("SELECT qty, stop_price FROM orders WHERE id=?", (cur,))
        if abs(o["qty"] - qty) < 1e-12 and abs(o["stop_price"] - stop) < 1e-15:
            return
        b.cancel(venue_id(cur))
        _event(cur, "CANCELLED", venue_id(cur), reason="replaced")
    n = len(db.q("SELECT id FROM orders WHERE position_id=? AND purpose='STOP'", (pid,))) + 1
    oid = f"MEME-{pid}-S{n}"
    lim = stop * (1 - limits.get("A.stop_limit_offset"))
    _new_order(oid, ticket_id=p["ticket_id"], position_id=pid, lane="A", symbol=p["symbol"], side="sell",
               type_="stop_limit", qty=qty, limit_price=lim, stop_price=stop, purpose="STOP")
    try:
        vid = b.place_stop_limit_sell(oid, p["symbol"], qty, stop, lim)
        _event(oid, "PLACED", vid, qty=qty, stop=stop, limit=lim)
        if paper.last_event(pid, "STOP_LIVE") is None:
            paper.position_event(pid, "STOP_LIVE", vid, "venue stop-limit placed with the fill", "alpaca", "ENGINE")
    except brk.BrokerError as e:
        _event(oid, "REJECTED", None, error=str(e))
        paper.position_event(pid, "STOP_FAILED", str(e)[:200], "venue stop rejected", "alpaca", "ENGINE")
        exit_position(pid, qty, "no venue stop: close the trade", "ENGINE", "engine", purpose="EXIT")


def stop_deadline_check() -> list[str]:
    """Lane A: a venue stop must be live within venue_stop_seconds of the first fill, else close at market."""
    closed = []
    for pid in paper.open_positions("A"):
        if paper.last_event(pid, "STOP_LIVE") is not None:
            continue
        opened = db.get_state(f"pos_opened:{pid}")
        if opened and (now() - parse_ts(opened)).total_seconds() > limits.get("A.venue_stop_seconds"):
            exit_position(pid, paper.position_qty(pid), "no stop within 60s: close the trade", "ENGINE", "engine")
            from . import incidents
            incidents.open_incident("rule_breach", f"{pid}: no venue stop within 60s; closed", lane="A")
            closed.append(pid)
    return closed


# ------------------------------------------------------------------ exits

def _sell_virtual(p, qty):
    if p["lane"] == "A":
        book = QUOTES.book(p["symbol"])
        if not book or not book["bids"]:
            return None
        px = feeds.walk_book(book["bids"], qty)
        if px is None:  # the book cannot take it all: price the remainder at the worst visible bid
            vis = sum(s for _, s in book["bids"])
            px = (sum(pp * s for pp, s in book["bids"]) + max(0.0, qty - vis) * book["bids"][-1][0]) / qty
        return px, "alpaca-orderbook", f"book@{book.get('t')}"
    dec = db.get_state(f"decimals:{p['symbol']}", 6)
    q = QUOTES.lane_b_sell(p["symbol"], qty, dec)
    if q is None:
        return None
    return q["usd"] / qty, "jupiter-quote", q["ref"]


def exit_position(pid: str, qty: float, reason: str, actor: str, source: str, purpose: str = "EXIT") -> dict:
    """Sell `qty` (capped at what is held) at market. Risk-reducing only; callers check permissions."""
    p = dict(db.one("SELECT * FROM positions WHERE id=?", (pid,)))
    held = paper.position_qty(pid) - pending_sell_qty(pid)
    qty = min(qty, held)
    if qty <= 1e-12:
        return {"ok": False, "error": "nothing free to sell (held qty is zero or already in pending exits)"}
    n = len(db.q("SELECT id FROM orders WHERE position_id=? AND purpose IN ('EXIT','T1','T2')", (pid,))) + 1
    oid = f"MEME-{pid}-X{n}"
    _new_order(oid, ticket_id=p["ticket_id"], position_id=pid, lane=p["lane"], symbol=p["symbol"], side="sell",
               type_="market", qty=qty, limit_price=None, stop_price=None, purpose=purpose)
    b = brk.lane_a_broker() if p["lane"] == "A" else None
    if b is not None:
        cur = active_stop_order(pid)
        if cur:  # free the qty held by the venue stop first
            b.cancel(venue_id(cur))
            st = b.status(venue_id(cur))
            if st["filled_qty"] > filled_qty(cur) + 1e-12:  # the stop filled first
                _poll_sell(cur, b)
            _event(cur, "CANCELLED", venue_id(cur), reason=f"replaced by {purpose}")
            qty = min(qty, paper.position_qty(pid))
            if qty <= 1e-12:
                _event(oid, "CANCELLED", None, reason="position already closed by its stop")
                return {"ok": True, "order_id": oid, "note": "stop filled first"}
        try:
            vid = b.market_sell(oid, p["symbol"], qty)
        except brk.BrokerError as e:
            _event(oid, "REJECTED", None, error=str(e))
            return {"ok": False, "error": str(e)}
        _event(oid, "PLACED", vid, qty=qty)
        _poll_sell(oid, b)
        if order_open(oid):  # not filled yet: poll_stops records the fills and finishes the exit
            paper.position_event(pid, purpose, qty, reason + " (pending at venue)", source, actor)
            return {"ok": True, "order_id": oid, "pending": True, "qty": qty}
    else:
        got = _sell_virtual(p, qty)
        if got is None:
            _event(oid, "REJECTED", None, error="no live quote")
            return {"ok": False, "error": "no live quote to exit at; will retry next tick"}
        px, kind, ref = got
        _event(oid, "PLACED", "virtual", qty=qty)
        _record_fill(oid, qty, px, kind, ref, reason)
        _event(oid, "DONE", "virtual")
    paper.position_event(pid, purpose, qty, reason, source, actor)
    after_exit(pid, reason)
    return {"ok": True, "order_id": oid, "sold": qty}


def _poll_sell(oid, b) -> None:
    st = b.status(venue_id(oid))
    delta = st["filled_qty"] - filled_qty(oid)
    if delta > 1e-12 and st["avg_price"]:
        px = (st["avg_price"] * st["filled_qty"] - filled_cost(oid)) / delta
        _record_fill(oid, delta, px, "alpaca-order", venue_id(oid), "sell fill")
    if st["status"] == "filled":
        _event(oid, "DONE", venue_id(oid))


def poll_stops() -> None:
    """Lane A venue stops: record any stop fills."""
    b = brk.lane_a_broker()
    if b is None:
        return
    for o in open_orders("A"):
        if o["purpose"] == "STOP" and venue_id(o["id"]):
            _poll_sell(o["id"], b)
            if not order_open(o["id"]):
                after_exit(o["position_id"], "venue stop filled")
        elif o["purpose"] in ("EXIT", "T1", "T2") and venue_id(o["id"]):
            _poll_sell(o["id"], b)
            if not order_open(o["id"]):
                after_exit(o["position_id"], f"{o['purpose']} filled at the venue")


def after_exit(pid: str, reason: str) -> None:
    if paper.position_qty(pid) > 1e-12:
        ensure_stop(pid)
        return
    if paper.is_closed(pid):
        return
    r = paper.position_r(pid)
    paper.position_event(pid, "CLOSED", f"{r:.3f}", reason, "engine", "ENGINE")
    p = db.one("SELECT * FROM positions WHERE id=?", (pid,))
    journal.append_csv("journal.csv", {"closed_at": iso(now()), "position": pid, "lane": p["lane"],
                                       "symbol": p["symbol"], "setup": p["setup"], "entry": p["entry"],
                                       "stop": p["stop"], "pnl_usd": round(paper.position_pnl(pid), 4),
                                       "r": round(r, 3), "reason": reason, "label": "PAPER",
                                       "release": p["release"]})
    if r < 0:
        from . import webhooks
        webhooks.dispatch("trade-closed-loss", pid, p["lane"], None,
                          f"{p['symbol']} {p['setup']} closed {r:+.2f}R: run the loss loop before the next case")
    from . import learning
    learning.after_close(pid, r)


def cancel_all_desk_orders(reason: str) -> int:
    """Cancel only orders this desk recorded (MEME- tagged). Never an account-wide call."""
    n = 0
    b = brk.lane_a_broker()
    for o in open_orders():
        vid = venue_id(o["id"])
        if b is not None and vid and not vid.startswith("virtual") and o["purpose"] != "STOP":
            try:
                b.cancel(vid)
            except Exception:
                pass
        if o["purpose"] != "STOP":
            _event(o["id"], "CANCELLED", vid, reason=reason)
            n += 1
    return n


def close_all_desk_positions(reason: str) -> list[str]:
    out = []
    for lane in ("A", "B"):
        for pid in paper.open_positions(lane):
            res = exit_position(pid, paper.position_qty(pid), reason, "ENGINE", "killswitch")
            out.append(f"{pid}:{'ok' if res.get('ok') else res.get('error')}")
    return out


def reconcile_venue() -> list[str]:
    """Venue vs ledger, per symbol, for MEME positions only (Alpaca mode). Mismatch -> caller hard-kills."""
    b = brk.lane_a_broker()
    if b is None:
        return []
    ledger: dict[str, float] = {}
    for pid in paper.open_positions("A"):
        s = db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"]
        ledger[s] = ledger.get(s, 0.0) + paper.position_qty(pid)
    bad = []
    for s in set(ledger) | set(getattr(b, "positions", {}) or {}):
        v = b.position_qty(s)
        lq = ledger.get(s, 0.0)
        if abs(v - lq) > max(1e-9, 1e-6 * max(abs(v), abs(lq))):
            bad.append(f"{s}: venue {v} vs ledger {lq}")
    return bad
