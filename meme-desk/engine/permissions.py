"""Permission matrix and the risk-direction rule.

Each seat gets only its own commands. Every state change passes `require_not_riskier`: anything that adds exposure,
enlarges a size, widens a stop, extends a time stop, lifts a halt or raises a limit is refused unless the actor is
ENGINE (its own pipeline) or OWNER (Telegram from the owner's chat ID). Bots can only say no or make it smaller.
"""
from __future__ import annotations

SEATS = ["CHIEF", "HOUND", "TRACKER", "PULSE", "CATALYST", "INSPECTOR", "PARANOID", "QUANT", "RISK", "JUDGE",
         "EXIT", "SCRIBE", "AUDITOR", "COACH", "OPS"]
PRIVILEGED = {"ENGINE", "OWNER"}

COMMON = {"now", "stop", "limits show"}
READ_CASES = {"case list", "case show"}
READ_BOOK = {"position list", "position show"}

MATRIX: dict[str, set[str]] = {
    "CHIEF": COMMON | READ_CASES | READ_BOOK | {"status", "ticket list", "ticket show", "report morning",
                                               "report close", "report weekly", "report case", "report scorecards",
                                               "rules list", "usage", "evidence", "report risk"},
    "HOUND": COMMON | READ_CASES | {"pitch", "intel add note", "evidence"},
    "TRACKER": COMMON | {"intel add wallet", "intel add note", "evidence", "report scorecards"},
    "PULSE": COMMON | READ_BOOK | {"case show", "intel add call", "intel add note"},
    "CATALYST": COMMON | {"intel add catalyst", "intel add note"},
    "INSPECTOR": COMMON | READ_CASES | READ_BOOK | {"vote"},
    "PARANOID": COMMON | READ_CASES | READ_BOOK | {"vote"},
    "QUANT": COMMON | READ_CASES | {"vote", "evidence", "backtest", "replay", "report scorecards", "rules list"},
    "RISK": COMMON | READ_CASES | READ_BOOK | {"status", "vote", "ticket list", "ticket show", "ticket shrink",
                                              "ticket block", "narrative move", "halt", "report morning", "report risk",
                                              "usage"},
    "JUDGE": COMMON | READ_CASES | {"judge"},
    "EXIT": COMMON | READ_BOOK | {"exit", "partial", "tighten"},
    "SCRIBE": COMMON | READ_CASES | READ_BOOK | {"status", "report morning", "report close", "report weekly",
                                                "report case", "report scorecards", "report check"},
    "AUDITOR": COMMON | READ_CASES | READ_BOOK | {"status", "audit daily", "audit weekly", "audit secrets",
                                                 "audit votes", "audit reconcile", "integrity", "halt",
                                                 "report scorecards", "ticket list", "ticket show"},
    "COACH": COMMON | {"case show", "report case", "report scorecards", "rules propose", "rules list",
                       "graveyard add", "blacklist add", "replay", "evidence"},
    "OPS": COMMON | {"status", "doctor", "up", "down", "selftest", "tick", "integrity", "integrity record",
                     "bot online", "usage", "report morning"},
}

# Seats whose YES is filed by code; their Bots may only add NO.
CODE_VOTERS = {"QUANT", "RISK"}
BOT_VOTERS = {"INSPECTOR", "PARANOID"}


class PermissionDenied(PermissionError):
    pass


def allowed(seat: str, command: str) -> bool:
    if seat in PRIVILEGED:
        return True
    return command in MATRIX.get(seat, set())


def require(seat: str, command: str) -> None:
    if seat not in PRIVILEGED and seat not in MATRIX:
        raise PermissionDenied(f"unknown seat {seat!r}")
    if not allowed(seat, command):
        raise PermissionDenied(f"{seat} may not run `desk {command}`")


# ---- risk direction -------------------------------------------------------------------------------------------

def direction(kind: str, old, new) -> str:
    """Classify a proposed change. Returns 'riskier', 'safer' or 'same'."""
    if kind == "qty":                       # position or ticket size
        return "riskier" if new > old else ("safer" if new < old else "same")
    if kind == "stop_long":                 # a stop under a long position: lower = wider = riskier
        return "riskier" if new < old else ("safer" if new > old else "same")
    if kind == "time_stop":                 # later = riskier
        return "riskier" if new > old else ("safer" if new < old else "same")
    if kind == "halt":                      # True = halted. Lifting a halt is riskier.
        return "riskier" if (old and not new) else ("safer" if (new and not old) else "same")
    if kind == "exposure":                  # adding a position/qty
        return "riskier" if new > old else ("safer" if new < old else "same")
    raise ValueError(f"unknown change kind {kind}")


def require_not_riskier(actor: str, kind: str, old, new, what: str) -> str:
    d = direction(kind, old, new)
    if d == "riskier" and actor not in PRIVILEGED:
        raise PermissionDenied(f"refused: {what} would make the desk riskier ({old} -> {new}); "
                               f"only the Engine pipeline or the owner on Telegram can do that")
    return d
