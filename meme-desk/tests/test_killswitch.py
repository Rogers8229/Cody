import datetime as dt

from conftest import T0, open_virtual_position

from engine import broker, db, halts, integrity, killswitch, paper
from engine.util import set_now


def _lose(pid, px):
    paper.set_mark("A", db.one("SELECT symbol FROM positions WHERE id=?", (pid,))["symbol"], px)


def test_daily_baseline_resets_at_utc_midnight_not_startup(fresh):
    killswitch.check()
    assert db.get_state("day_start")["date"] == "2026-12-01"
    set_now(T0 + dt.timedelta(days=1, hours=-14, minutes=1))  # 00:01 UTC next day
    killswitch.check()
    assert db.get_state("day_start")["date"] == "2026-12-02"


def test_daily_loss_soft_halt_lifts_next_utc_day(fresh):
    pid = open_virtual_position(qty=1000.0, entry=0.1, stop=0.05)  # $100 position
    killswitch.check()
    _lose(pid, 0.055)  # -$45 = 2.25% of $2000 desk equity
    killswitch.check()
    act = halts.active()
    assert any("DAILY_LOSS" in h["reason"] and h["kind"] == "SOFT" for h in act)
    assert not killswitch.entries_allowed("A")[0]
    assert paper.position_qty(pid) > 0  # soft halt: stops stay live, nothing force-closed
    set_now(T0 + dt.timedelta(days=1))
    killswitch.check()
    assert not any("DAILY_LOSS" in h["reason"] for h in halts.active())


def test_weekly_loss_needs_owner_ok(fresh):
    from engine import alerts
    pid = open_virtual_position(qty=2000.0, entry=0.1, stop=0.01)
    killswitch.check()
    _lose(pid, 0.048)  # -$104 = 5.2% of the week-start equity
    killswitch.check()
    assert any("WEEKLY_LOSS" in h["reason"] for h in halts.active())
    set_now(T0 + dt.timedelta(days=1))
    killswitch.check()
    assert any("WEEKLY_LOSS" in h["reason"] for h in halts.active())  # does not lift by itself
    alerts.handle("OK")
    assert not any("WEEKLY_LOSS" in h["reason"] for h in halts.active())


def test_drawdown_kill_flattens_only_own_positions(fresh):
    from engine import execution
    fake = broker.Fake(price_fn=lambda s: 0.02)
    fake.positions["BTC/USD"] = 1.0  # someone else's position on the account: never touched
    broker.set_fake(fake)
    pid = open_virtual_position(qty=3000.0, entry=0.1, stop=0.01)
    fake.positions["DOGE/USD"] = 3000.0
    killswitch.check()
    _lose(pid, 0.03)  # -$210 = 10.5% below the peak
    killswitch.check()
    assert halts.desk_off()
    assert paper.position_qty(pid) == 0
    assert fake.positions["BTC/USD"] == 1.0
    assert all(c[1].startswith("MEME-") for c in fake.calls)
    assert not killswitch.entries_allowed("A")[0]
    _ = execution


def test_engine_heartbeat_lost_hard_kills_in_daemon_mode(fresh):
    db.set_state("run_mode", "daemon")
    db.set_state("hb:engine", "beat")
    set_now(T0 + dt.timedelta(minutes=5))  # the Engine has not beaten for 5 minutes
    killswitch.check()
    assert halts.desk_off()


def test_killswitch_heartbeat_stale_blocks_entries(fresh):
    killswitch.check()
    db.set_state("warm:A", True)
    integrity.record("OPS")
    assert killswitch.entries_allowed("A")[0]
    set_now(T0 + dt.timedelta(minutes=10))
    ok, why = killswitch.entries_allowed("A")
    assert not ok and any("heartbeat" in w for w in why)


def test_stop_from_any_bot_is_a_hard_kill_and_only_owner_resumes(fresh):
    import pytest
    from engine import cli
    from engine.permissions import PermissionDenied
    assert cli.main(["--as", "SCRIBE", "stop", "--reason", "drill"]) == 0
    assert halts.desk_off()
    h = halts.active()[0]
    with pytest.raises(PermissionDenied):
        halts.lift(h["id"], "RISK", "bots cannot lift")
    with pytest.raises(PermissionDenied):
        halts.lift(h["id"], "ENGINE", "engine cannot lift a hard kill")
    halts.owner_lift("RESUME")
    assert not halts.desk_off()


def test_budget_cap_soft_halt(fresh):
    db.insert("counsel_calls", {"case_id": "x", "verdict": "NO", "usd": 3.5, "detail": {}, "ts": "2026-12-01T14:00:00Z"})
    killswitch.check()
    assert any("COUNSEL budget" in h["reason"] for h in halts.active())


def test_every_halt_writes_halts_md(fresh):
    halts.add("SOFT", "A", "test reason", "owner_ok", "RISK")
    text = (fresh / "journal" / "halts.md").read_text()
    assert "test reason" in text and "SOFT" in text
