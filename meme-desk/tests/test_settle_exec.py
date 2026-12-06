import datetime as dt

import pytest
from conftest import T0, make_ticket, open_virtual_position

from engine import broker, db, execution, paper, settle
from engine.util import iso


def bar(h, o, hi, lo, c):
    return {"t": iso(T0 + dt.timedelta(hours=h)), "o": o, "h": hi, "l": lo, "c": c, "v": 1}


def test_gap_through_stop_fills_at_open_never_better(fresh):
    pid = open_virtual_position(entry=0.1, stop=0.095)
    acts = settle.replay(pid, [bar(1, 0.099, 0.1, 0.098, 0.099), bar(2, 0.090, 0.091, 0.089, 0.090)])
    assert paper.is_closed(pid) and "0.09" in acts[0]
    sell = db.one("SELECT price FROM fills WHERE position_id=? AND side='sell'", (pid,))["price"]
    assert sell == 0.090  # the bar opened below the stop: first price beyond it, not the stop


def test_touch_fills_at_stop_and_same_bar_stop_wins(fresh):
    pid = open_virtual_position(entry=0.1, stop=0.095)
    settle.replay(pid, [bar(1, 0.099, 0.2, 0.094, 0.15)])  # touches stop AND T1 in one bar: stop first
    assert db.one("SELECT price FROM fills WHERE position_id=? AND side='sell'", (pid,))["price"] == 0.095


def test_t1_then_stop_to_entry_then_trailing(fresh):
    pid = open_virtual_position(entry=0.1, stop=0.095, qty=1000.0)
    settle.replay(pid, [bar(1, 0.1, 0.111, 0.1, 0.11), bar(2, 0.11, 0.11, 0.0999, 0.1)])
    sells = db.q("SELECT qty, price FROM fills WHERE position_id=? AND side='sell' ORDER BY id", (pid,))
    assert sells[0]["qty"] == 500.0 and sells[0]["price"] == pytest.approx(0.11)
    # after T1 the stop goes to entry, then trails 1.5R below the high: 0.111 - 1.5 * 0.005 = 0.1035
    assert sells[1]["price"] == pytest.approx(0.1035) and paper.is_closed(pid)


def test_after_downtime_logs_and_settles(fresh):
    pid = open_virtual_position(entry=0.1, stop=0.095)
    db.set_state("hb:engine", iso(T0))
    from engine.util import set_now
    set_now(T0 + dt.timedelta(hours=6))
    settle.BARS = type("B", (), {"lane_a": lambda s, sym, start: [bar(2, 0.09, 0.091, 0.089, 0.09)],
                                 "lane_b": lambda s, m, start: []})()
    res = settle.after_downtime()
    assert res["seconds"] == 6 * 3600 and paper.is_closed(pid)
    assert db.one("SELECT COUNT(*) n FROM downtime")["n"] == 1
    settle.BARS = settle.BarSource()


def test_idempotent_one_order_per_ticket(fresh):
    fake = broker.Fake(price_fn=lambda s: 0.1)
    broker.set_fake(fake)
    t = make_ticket(qty=100.0)
    assert execution.enter(t, 100.0, 0.1)["ok"]
    again = execution.enter(t, 100.0, 0.1)
    assert not again["ok"] and "duplicate" in again["error"]
    assert sum(1 for c in fake.calls if c[0] == "place" and c[4] == "limit") == 1


def test_partial_fills_stop_sized_to_filled(fresh):
    fake = broker.Fake(price_fn=lambda s: 0.1)
    broker.set_fake(fake)
    t = make_ticket(qty=100.0, stop=0.095)
    fake.fills[f"MEME-{t['id']}-E"] = [(60.0, 0.1), (40.0, 0.1)]
    res = execution.enter(t, 100.0, 0.1)
    pid = db.get_state(f"pos_of:{res['order_id']}")
    s1 = execution.active_stop_order(pid)
    assert db.one("SELECT qty FROM orders WHERE id=?", (s1,))["qty"] == 60.0  # stop for what FILLED
    execution.poll_entry(res["order_id"])
    s2 = execution.active_stop_order(pid)
    assert s2 != s1 and db.one("SELECT qty FROM orders WHERE id=?", (s2,))["qty"] == 100.0
    assert ("cancel", s1) in fake.calls
    out = execution.exit_position(pid, 1e9, "test", "ENGINE", "test")
    assert out["sold"] == 100.0  # exits sized to what actually filled


def test_stop_never_before_fill(fresh):
    fake = broker.Fake(price_fn=lambda s: 0.2)  # price above limit: nothing fills
    broker.set_fake(fake)
    t = make_ticket(qty=100.0)
    execution.enter(t, 100.0, 0.1)
    assert not any(c[4] == "stop_limit" for c in fake.calls if c[0] == "place")


def test_unfilled_after_two_bars_is_missed(fresh):
    from engine.util import set_now
    fake = broker.Fake(price_fn=lambda s: 0.2)
    broker.set_fake(fake)
    t = make_ticket(qty=100.0)
    oid = execution.enter(t, 100.0, 0.1)["order_id"]
    set_now(T0 + dt.timedelta(hours=2, minutes=1))
    execution.poll_entry(oid)
    assert execution.order_events(oid)[-1]["event"] == "MISSED"
    assert ("cancel", oid) in fake.calls


def test_venue_stop_rejected_closes_the_trade(fresh):
    fake = broker.Fake(price_fn=lambda s: 0.1, auto_fill_limits=True, partial_first=1.0)
    broker.set_fake(fake)
    t = make_ticket(qty=100.0, stop=0.095)
    pid_holder = {}
    orig = fake.place_stop_limit_sell

    def reject(*a, **k):
        raise broker.BrokerError("venue rejected stop")
    fake.place_stop_limit_sell = reject
    res = execution.enter(t, 100.0, 0.1)
    pid = db.get_state(f"pos_of:{res['order_id']}")
    pid_holder["p"] = pid
    assert paper.is_closed(pid)
    fake.place_stop_limit_sell = orig


def test_receipt_required(fresh):
    pid = open_virtual_position()
    with pytest.raises(paper.ReceiptMissing):
        paper.record_fill(position_id=pid, lane="A", symbol="DOGE/USD", side="sell", qty=1.0, price=0.1, fee=0.0,
                          receipt_kind="", receipt_ref="", label="PAPER", reason="no receipt")


def test_ledger_is_append_only(fresh):
    import sqlite3
    open_virtual_position()
    with pytest.raises(sqlite3.DatabaseError):
        db.ex("UPDATE fills SET price=1")
    with pytest.raises(sqlite3.DatabaseError):
        db.ex("DELETE FROM fills")
