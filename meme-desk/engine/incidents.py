"""Incidents: anything that needs a human look. A limit broken by an executed action pauses that lane 24h."""
from __future__ import annotations

from . import db, journal
from .util import iso, now


def open_incident(kind: str, detail: str, lane: str | None = None) -> int:
    iid = db.insert("incidents", {"kind": kind, "detail": detail[:2000], "ts": iso(now())})
    journal.append_md("kills.md" if kind == "veto" else "halts.md", f"- {iso(now())} | INCIDENT {kind} | {detail}")
    if kind == "rule_breach" and lane in ("A", "B"):
        from . import halts
        halts.add("SOFT", lane, f"executed action broke a limit: {detail}", "pause_24h", "ENGINE",
                  key=f"breach:{lane}:{iid}")
    try:
        from . import alerts, webhooks
        alerts.alert("incident", f"{kind}: {detail}")
        webhooks.dispatch("incident", f"INC-{iid}", lane, None, f"{kind}: {detail}"[:200])
    except Exception:
        pass
    return iid
