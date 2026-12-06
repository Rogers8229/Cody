from conftest import open_virtual_position

from engine import limits, paper, risk
from engine.permissions import PermissionDenied


def test_size_formula_and_round_down(fresh):
    # equity 1000 x 0.5% = $5 risk; |entry-stop| = 0.01 -> 500 units; cap 10% of 1000 / 1.0 = 100 units
    qty, notes = risk.size("A", 1.0, 0.99, 1e9, "CALM")
    assert qty == 100.0 and any("MAX_POSITION" in n for n in notes)
    qty, _ = risk.size("A", 1.0, 0.9, 1e9, "CALM")  # $5 / 0.1 = 50 units, under the cap
    assert qty == 50.0


def test_liquidity_cap_one_percent(fresh):
    qty, notes = risk.size("A", 1.0, 0.9, 2000.0, "CALM")  # 1% of $2000 = $20 -> 20 units
    assert qty == 20.0 and any("liquidity" in n for n in notes)


def test_no_liquidity_figure_no_trade(fresh):
    assert risk.size("A", 1.0, 0.9, None, "CALM")[0] == 0.0


def test_no_stop_no_trade(fresh):
    assert risk.size("A", 1.0, 1.0, 1e9, "CALM")[0] == 0.0
    assert risk.size("A", 1.0, 1.1, 1e9, "CALM")[0] == 0.0


def test_nervous_and_loss_streak_halve_and_stack(fresh, monkeypatch):
    base, _ = risk.size("A", 1.0, 0.9, 1e9, "CALM")
    nerv, _ = risk.size("A", 1.0, 0.9, 1e9, "NERVOUS")
    assert nerv == base / 2
    monkeypatch.setattr(risk, "loss_streak_active", lambda: True)
    both, notes = risk.size("A", 1.0, 0.9, 1e9, "NERVOUS")
    assert both == base / 4 and any("LOSS_STREAK" in n for n in notes)


def test_never_above_court_approved_size(fresh):
    assert risk.size("A", 1.0, 0.9, 1e9, "CALM", approved_qty=7.0)[0] == 7.0


def test_loss_streak_three_losses_within_24h(fresh):
    for k in range(3):
        pid = open_virtual_position(symbol=f"X{k}/USD", narrative="other")
        paper.set_mark("A", f"X{k}/USD", 0.096)
        paper.record_fill(position_id=pid, lane="A", symbol=f"X{k}/USD", side="sell", qty=500.0, price=0.096,
                          fee=0.0, receipt_kind="test", receipt_ref="fixture", label="PAPER", reason="stop")
        paper.position_event(pid, "CLOSED", "-0.8", "stop", "test", "ENGINE")
    assert risk.loss_streak_active()


def test_max_open_and_open_risk_and_narrative(fresh):
    open_virtual_position(symbol="DOGE/USD", narrative="dog")
    fails = risk.exposure_failures("A", "dog", 1.0)
    assert any("MAX_PER_NARRATIVE" in f for f in fails)
    assert not risk.exposure_failures("A", "frog", 1.0)
    cap = limits.get("desk.max_open_risk") * paper.desk_equity()
    assert any("MAX_OPEN_RISK" in f for f in risk.exposure_failures("A", "frog", cap))
    open_virtual_position(symbol="PEPE/USD", narrative="frog")
    open_virtual_position(symbol="WIF/USD", narrative="cat")
    assert any("MAX_OPEN lane A" in f for f in risk.exposure_failures("A", "other", 0.1))


def test_narrative_move_only_into_occupied(fresh):
    from engine import cli
    a = open_virtual_position(symbol="DOGE/USD", narrative="dog")
    open_virtual_position(symbol="PEPE/USD", narrative="frog")
    assert cli.main(["--as", "RISK", "narrative", "move", a, "--to", "cat", "--reason", "x"]) == 1  # unoccupied
    assert cli.main(["--as", "RISK", "narrative", "move", a, "--to", "frog", "--reason", "same theme"]) == 0
    assert {"dog", "frog"} <= paper.narratives(a)  # narratives only accumulate: never frees room
    assert any("MAX_PER_NARRATIVE" in f for f in risk.exposure_failures("A", "dog", 0.1))


def test_spot_only_no_short_sell_beyond_held(fresh):
    import pytest
    pid = open_virtual_position()
    with pytest.raises(ValueError):
        paper.record_fill(position_id=pid, lane="A", symbol="DOGE/USD", side="sell", qty=501.0, price=0.1, fee=0.0,
                          receipt_kind="t", receipt_ref="r", label="PAPER", reason="oversell")


def test_shrink_never_up(fresh):
    import pytest
    from conftest import make_ticket
    from engine import court
    t = make_ticket(qty=100.0)
    with pytest.raises(PermissionDenied):
        court.shrink(t["id"], 150.0, "RISK", "bigger")
    assert court.shrink(t["id"], 60.0, "RISK", "smaller")["qty"] == 60.0
