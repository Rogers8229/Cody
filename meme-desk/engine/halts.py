"""Halts. SOFT = no new entries, stops stay live. HARD = desk OFF: own orders cancelled, own positions closed,
until the owner sends RESUME on Telegram.

Adding a halt is always allowed (safer). Lifting one is riskier: only the Engine's own rules (next UTC day, fresh
data returned, 24h lane pause over) or the owner on Telegram can lift. Every halt writes a halts.md row and a
Telegram message.
"""
from __future__ import annotations

import datetime as dt

from . import db, journal
from .permissions import PermissionDenied
from .util import iso, new_id, now, parse_ts

# lift rules: who/what may lift
AUTO_RULES = {"next_utc_day", "data_fresh", "pause_24h"}
OWNER_RULES = {"owner_ok", "owner_resume"}


def active(scope: str | None = None) -> list[dict]:
    rows = db.q("SELECT * FROM halts WHERE id NOT IN (SELECT halt_id FROM halt_lifts) ORDER BY ts")
    out = [dict(r) for r in rows]
    if scope:
        out = [h for h in out if h["scope"] in ("DESK", scope)]
    return out


def desk_off() -> bool:
    return any(h["kind"] == "HARD" for h in active())


def blocked(lane: str) -> list[str]:
    return [f"{h['kind']} {h['scope']}: {h['reason']}" for h in active(lane)]


def add(kind: str, scope: str, reason: str, lift_rule: str, actor: str, key: str | None = None) -> str:
    """Idempotent on `key` (default: reason): an identical active halt is not duplicated."""
    assert kind in ("SOFT", "HARD") and scope in ("DESK", "A", "B")
    k = key or reason
    for h in active():
        if h["reason"] == k or h["reason"].startswith(k + " |"):
            return h["id"]
    from . import paper
    openp = paper.open_positions("A") + paper.open_positions("B")
    hid = new_id("HALT")
    text = k if key is None else f"{k} | {reason}"
    db.insert("halts", {"id": hid, "kind": kind, "scope": scope, "reason": text, "lift_rule": lift_rule,
                        "actor": actor, "open_positions": openp, "ts": iso(now())})
    journal.append_md("halts.md", f"- {iso(now())} | {kind} | {scope} | {text} | lift: {lift_rule} | by {actor} | "
                                  f"open positions: {len(openp)} {openp}")
    try:
        from . import alerts
        alerts.alert("halt", f"{kind} HALT {scope}: {text}. Lift: {lift_rule}. Open positions: {len(openp)}")
    except Exception:
        pass
    try:
        from . import webhooks
        webhooks.dispatch("limit-event", hid, scope if scope in ("A", "B") else None, None,
                          f"{kind} halt {scope}: {text}"[:200])
    except Exception:
        pass
    return hid


def lift(halt_id: str, actor: str, reason: str) -> None:
    h = db.one("SELECT * FROM halts WHERE id=?", (halt_id,))
    if h is None:
        raise KeyError(halt_id)
    rule = h["lift_rule"]
    if actor == "OWNER":
        pass
    elif actor == "ENGINE" and rule in AUTO_RULES:
        pass
    else:
        raise PermissionDenied(f"refused: lifting a halt makes the desk riskier; {actor} cannot lift '{rule}'")
    db.insert("halt_lifts", {"halt_id": halt_id, "actor": actor, "reason": reason, "ts": iso(now())})
    journal.append_md("halts.md", f"- {iso(now())} | LIFTED {halt_id} | by {actor} | {reason}")


def auto_lift(data_fresh: dict[str, bool]) -> list[str]:
    """Engine-side automatic lifts. Called by the kill switch."""
    lifted = []
    t = now()
    for h in active():
        rule, ts = h["lift_rule"], parse_ts(h["ts"])
        ok = False
        if rule == "next_utc_day" and t.date() > ts.date():
            ok = True
        elif rule == "pause_24h" and t - ts >= dt.timedelta(hours=24):
            ok = True
        elif rule == "data_fresh" and data_fresh.get(h["scope"], False):
            ok = True
        if ok:
            lift(h["id"], "ENGINE", f"auto: {rule}")
            lifted.append(h["id"])
    return lifted


def owner_lift(kind: str) -> list[str]:
    """Owner OK lifts owner_ok soft halts; RESUME lifts hard kills (and owner_ok halts stay)."""
    lifted = []
    for h in active():
        if (kind == "OK" and h["lift_rule"] == "owner_ok") or (kind == "RESUME" and h["kind"] == "HARD"):
            lift(h["id"], "OWNER", f"Telegram {kind}")
            lifted.append(h["id"])
    return lifted
