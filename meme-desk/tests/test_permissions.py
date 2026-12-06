import pytest
from conftest import make_ticket, open_virtual_position

from engine import cli, db, limits, permissions
from engine.permissions import MATRIX, PermissionDenied


def run(seat, *args):
    return cli.main(["--as", seat, *args])


def test_each_seat_only_its_commands(fresh):
    assert run("HOUND", "vote", "CASE-x", "--vote", "YES", "--confidence", "0.5", "--reason", "x" * 12,
               "--post", "y" * 12) == 1
    assert run("SCRIBE", "ticket", "shrink", "T", "--qty", "1") == 1
    assert run("PULSE", "exit", "P", "--reason", "r", "--source", "srcs") == 1
    assert run("EXIT", "judge", "C", "approve", "--reason", "r") == 1
    assert run("CATALYST", "intel", "add", "wallet", "--json", "{}") == 1
    assert run("OPS", "vote", "C", "--vote", "NO", "--confidence", "0.1", "--reason", "x" * 12, "--post", "y" * 12) == 1


def test_engine_and_owner_cannot_use_cli(fresh):
    assert run("ENGINE", "now") == 1
    assert run("OWNER", "now") == 1


def test_no_command_raises_risk_for_a_bot(fresh):
    pid = open_virtual_position()
    t = make_ticket(qty=100.0)
    with pytest.raises(PermissionDenied):
        permissions.require_not_riskier("EXIT", "stop_long", 0.095, 0.09, "widen")
    with pytest.raises(PermissionDenied):
        permissions.require_not_riskier("RISK", "qty", 100.0, 101.0, "enlarge")
    with pytest.raises(PermissionDenied):
        permissions.require_not_riskier("AUDITOR", "halt", True, False, "lift")
    with pytest.raises(PermissionDenied):
        permissions.require_not_riskier("EXIT", "time_stop", 1, 2, "extend")
    assert run("EXIT", "tighten", pid, "--stop", "0.08", "--reason", "widen", "--source", "test") == 1
    assert run("RISK", "ticket", "shrink", t["id"], "--qty", "200", "--reason", "bigger") == 1
    assert run("EXIT", "tighten", pid, "--stop", "0.097", "--reason", "protect", "--source", "test") == 0


def test_no_bot_command_can_raise_a_limit(fresh):
    every = set().union(*MATRIX.values())
    assert not any("limit" in c and "show" not in c for c in every)
    r = limits.set_limit("A.risk_per_trade", 0.01, "RISK", "try")
    assert not r["ok"]


def test_every_cli_command_exists_in_the_matrix_universe(fresh):
    keys = {"now", "status", "case list", "case show", "pitch", "vote", "judge", "ticket list", "ticket show",
            "ticket shrink", "ticket block", "position list", "position show", "exit", "partial", "tighten",
            "narrative move", "halt", "stop", "intel add wallet", "intel add call", "intel add catalyst",
            "intel add note", "evidence", "backtest", "replay", "report morning", "report close", "report weekly",
            "report case", "report scorecards", "audit daily", "audit weekly", "audit secrets", "audit votes",
            "audit reconcile", "integrity", "limits show", "rules propose", "rules list", "graveyard add",
            "blacklist add", "usage", "doctor", "up", "down", "selftest", "tick"}
    assert keys <= set().union(*MATRIX.values())


def test_actions_are_logged_with_actor(fresh):
    run("CHIEF", "now")
    r = db.one("SELECT actor, command, ok FROM events_log ORDER BY id DESC LIMIT 1")
    assert (r["actor"], r["command"], r["ok"]) == ("CHIEF", "now", 1)
