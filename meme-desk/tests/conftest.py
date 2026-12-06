import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import broker, db, limits, net  # noqa: E402
from engine.util import UTC, iso, set_now  # noqa: E402

T0 = dt.datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _no_network(method, url, headers, body, timeout):
    raise ConnectionError(f"tests have no network: {url.split('/')[2]}")


@pytest.fixture()
def fresh(monkeypatch):
    home = tempfile.mkdtemp(prefix="desk-test-")
    monkeypatch.setenv("DESK_HOME", home)
    monkeypatch.delenv("DESK_CODE_ROOT", raising=False)
    for k in list(os.environ):
        if k.startswith(("WEBHOOK_", "TELEGRAM_", "ALPACA_", "ANTHROPIC_", "HELIUS_", "JUPITER_", "XAI_")):
            monkeypatch.delenv(k, raising=False)
    db.reset_connection()
    set_now(T0)
    monkeypatch.setattr(net, "TRANSPORT", _no_network)
    broker.set_fake(None)
    limits.seed_if_first_start()
    yield Path(home)
    broker.set_fake(None)
    set_now(None)
    db.reset_connection()


def make_ticket(lane="A", symbol="DOGE/USD", qty=500.0, stop=0.095, narrative="dog", setup="breakout_retest"):
    """An ARMED ticket without going through the court (unit tests of execution and risk)."""
    from engine import court
    tid = f"TKT-{symbol.replace('/', '')}-{len(db.q('SELECT id FROM tickets'))}"
    db.insert("tickets", {"id": tid, "case_id": "CASE-test", "lane": lane, "symbol": symbol, "setup": setup,
                          "narrative": narrative, "approved_qty": qty, "breakout": 0.1, "stop": stop, "t1": 0.11,
                          "t2": 0.12, "invalidation": 0.099, "expires_at": iso(T0 + dt.timedelta(hours=6)),
                          "ts": iso(T0), "release": "v0.1.0", "setup_version": "1", "limits_snapshot": {}})
    db.insert("ticket_events", {"ticket_id": tid, "event": "ARMED", "qty": qty, "reason": "test", "actor": "ENGINE",
                                "ts": iso(T0)})
    return court.ticket_state(tid)


def open_virtual_position(lane="A", symbol="DOGE/USD", qty=500.0, entry=0.1, stop=0.095, narrative="dog"):
    from engine import paper
    t = make_ticket(lane, symbol, qty, stop, narrative)
    pid = paper.open_position(ticket_id=t["id"], lane=lane, symbol=symbol, setup="breakout_retest",
                              narrative=narrative, entry=entry, stop=stop, t1=entry + 2 * (entry - stop),
                              t2=entry + 3.5 * (entry - stop), invalidation=stop * 0.99, time_stop_hours=168,
                              setup_version="1", limits_snapshot={})
    paper.record_fill(position_id=pid, lane=lane, symbol=symbol, side="buy", qty=qty, price=entry, fee=0.0,
                      receipt_kind="test", receipt_ref="fixture", label="PAPER", reason="fixture")
    paper.position_event(pid, "STOP_LIVE", "software", "fixture", "test", "ENGINE")
    return pid
