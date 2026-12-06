"""Kit lint: the Grok Bot kit must match the Engine."""
import re

import pytest

from engine import permissions, webhooks
from engine.util import code_root

KIT = code_root() / "grokbot"
MULTI = {"case", "ticket", "position", "rules", "audit", "report", "limits", "graveyard", "blacklist", "bot",
         "narrative"}


def key_of(rest: str) -> str:
    t = rest.split()
    if t[0] == "intel":
        return " ".join(t[:3])
    if t[0] == "integrity":
        return "integrity record" if len(t) > 1 and t[1] == "record" else "integrity"
    if t[0] in MULTI and len(t) > 1 and not t[1].startswith("-"):
        return f"{t[0]} {t[1]}"
    return t[0]


def bot_files():
    return {p.stem: p.read_text() for p in (KIT / "bots").glob("*.md")}


def test_every_seat_has_a_founding_message():
    files = bot_files()
    assert set(files) == set(permissions.SEATS)
    for seat, text in files.items():
        assert f'Start every message with "{seat}:"' in text
        for part in ("JOB (one job):", "VOICE:", "WAKE:", "READ:", "DESK COMMANDS YOU MAY RUN", "NEVER:", "VETO:",
                     "ROOMS:", "WHEN DATA IS MISSING OR A COMMAND FAILS", "CONSTITUTION.md"):
            assert part in text, (seat, part)


def test_every_desk_command_exists_and_matches_permissions():
    universe = set().union(*permissions.MATRIX.values())
    for seat, text in bot_files().items():
        found = re.findall(r"/workspace/meme-desk/bin/desk --as (\w+) ([^`\n]+)", text)
        assert found, seat
        for who, rest in found:
            assert who == seat, f"{seat}'s file runs a command as {who}"
            k = key_of(rest)
            assert k in universe, f"{seat}: unknown command {k!r}"
            assert permissions.allowed(seat, k), f"{seat} may not run {k!r}"


def routines():
    text = (KIT / "routines.md").read_text()
    out = []
    for block in re.findall(r"```routine\n(.*?)```", text, re.S):
        out.append(dict(line.split(": ", 1) for line in block.strip().splitlines()))
    return out


def test_every_routine_has_the_six_fields_and_no_schedule_under_5_min():
    rs = routines()
    assert len(rs) >= 20
    for r in rs:
        for f in ("name", "bot", "trigger", "schedule", "timezone", "input", "result", "approval", "missing_source"):
            assert r.get(f), (r.get("name"), f)
        assert r["bot"] in permissions.SEATS
        m = re.search(r"every (\d+) minute", r["schedule"])
        if m:
            assert int(m.group(1)) >= 5, r["name"]
        assert "second" not in r["schedule"]


def test_every_engine_event_has_an_owning_webhook_routine():
    rs = routines()
    for event, seats in webhooks.EVENTS.items():
        for seat in seats:
            assert any(r["bot"] == seat and event in r["trigger"] and r["trigger"].startswith("webhook") for r in rs), \
                (event, seat)


def rooms():
    out = {}
    for p in (KIT / "rooms").glob("*.md"):
        m = re.search(r"^MEMBERS: (.+)$", p.read_text(), re.M)
        out[p.stem] = [x.strip() for x in m.group(1).split(",")]
    return out


def test_rooms_have_2_to_6_bots_and_match_the_spec():
    r = rooms()
    assert set(r) == {"HQ", "HUNT", "COURT", "BOOK", "REVIEW"}
    for name, members in r.items():
        assert 2 <= len(members) <= 6, name
        assert set(members) <= set(permissions.SEATS)
    assert set(r["COURT"]) == {"JUDGE", "HOUND", "INSPECTOR", "PARANOID", "RISK", "AUDITOR"}
    assert set(r["HQ"]) == {"CHIEF", "SCRIBE", "RISK", "AUDITOR", "OPS"}


def test_bots_plus_rooms_at_most_50():
    assert len(bot_files()) + len(rooms()) <= 50


@pytest.mark.parametrize("name", ["SETUP.md", "webhooks.md", "routines.md"])
def test_kit_docs_exist(name):
    assert (KIT / name).exists()


def test_skills_have_six_fields():
    for p in (KIT / "skills").glob("*.md"):
        t = p.read_text()
        for f in ("When to use it", "Inputs and access", "Steps", "How to validate", "What to return",
                  "What needs approval"):
            assert f in t, (p.name, f)
