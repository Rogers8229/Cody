import pytest

from engine import db, killswitch, sim


def test_no_entries_before_warmup(fresh):
    from engine import integrity
    killswitch.check()
    integrity.record("OPS")
    ok, why = killswitch.entries_allowed("A")
    assert not ok and any("warm-up" in w for w in why)
    db.set_state("warm:A", True)
    assert killswitch.entries_allowed("A")[0]


@pytest.mark.parametrize("name", list(sim.SCENARIOS))
def test_simulation(name):
    text, d = sim.SCENARIOS[name]()
    assert "Traceback" not in text
    if name == "approve":
        assert "T2" in text and "closed=True" in text and "R=+" in text
        assert "unsupported_numbers" in text and '"ok": false' in text  # SCRIBE's invented number was rejected
    if name == "veto":
        assert '"status": "REJECTED"' in text and "ticket list  ->  []" in text
    if name == "deadline_miss":
        assert '"status": "REJECTED"' in text
    if name == "bot_offline":
        assert "HTTP 503" in text and '"status": "REJECTED"' in text
    if name == "exit_early":
        assert "would make the desk riskier" in text and '"sold"' in text
    if name == "hard_kill":
        assert "desk OFF (hard kill)" in text and "RESUME handled" in text
    if name == "downtime_settle":
        assert "settle after downtime" in text and "gap open" in text
    if name == "tampered_file":
        assert '"changed": ["engine/risk.py"]' in text and "desk OFF (hard kill)" in text
