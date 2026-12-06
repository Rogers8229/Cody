"""Limits live in the database after first start.

config/desk.yaml seeds them once. After that only the owner's Telegram LIMIT command changes them,
and the risk-direction rule applies: anything may make a limit safer; only the owner may make one riskier.
"""
from __future__ import annotations

from . import db
from .config import cfg
from .util import iso, now

# +1: a higher value is riskier. -1: a lower value is riskier.
DIRECTION: dict[str, int] = {}
for _lane in ("A", "B"):
    DIRECTION.update({
        f"{_lane}.risk_per_trade": +1, f"{_lane}.max_position": +1, f"{_lane}.max_open": +1,
        f"{_lane}.ticket_ttl_hours": +1, f"{_lane}.time_stop_hours": +1, f"{_lane}.agree_pct": +1,
    })
DIRECTION.update({
    "A.fresh_bars": +1, "A.fill_wait_bars": +1, "A.venue_stop_seconds": +1, "A.stop_limit_offset": -1,
    "B.fresh_quote_seconds": +1, "B.min_liquidity_usd": -1, "B.min_pair_age_min": -1, "B.max_top10_pct": +1,
    "B.max_dev_pct": +1, "B.max_roundtrip_impact": +1, "B.sandwich_haircut": -1, "B.network_fee_usd": -1,
    "B.paper_enabled": +1,
    "desk.max_open_total": +1, "desk.max_open_risk": +1, "desk.max_per_narrative": +1,
    "desk.daily_loss": +1, "desk.weekly_loss": +1, "desk.drawdown_kill": +1, "desk.min_ev_r": -1,
    "desk.liquidity_cap": +1, "desk.min_score": -1, "desk.late_pct": +1, "desk.calendar_blackout_min": -1,
    "desk.graveyard_days": -1, "desk.blacklist_losses": +1, "desk.loss_streak": +1, "desk.loss_streak_hours": -1,
    "desk.retest_max_bars": +1, "desk.setup_dd_graveyard_mult": +1,
    "court.max_cases_per_day": +1, "court.reviewer_minutes": 0, "court.judge_minutes": 0,
    "court.max_rejections_before_graveyard": +1,
    "court.practice_per_day": 0,
    "bots.run_cap_per_day": 0, "counsel.daily_usd_cap": 0,
})
# 0 = neutral (a cost/time budget, not risk): either direction allowed for the owner, Bots never.


def _defaults() -> dict[str, float]:
    c = cfg()
    out: dict[str, float] = {}
    for name in DIRECTION:
        sect, key = name.split(".", 1)
        if name == "B.paper_enabled":
            out[name] = 1.0 if c["lanes"]["B"].get("stage") == "paper" else 0.0
            continue
        src = c["lanes"][sect] if sect in ("A", "B") else c[sect]
        out[name] = float(src[key])
    return out


def seed_if_first_start() -> bool:
    if db.one("SELECT 1 FROM limits LIMIT 1"):
        return False
    ts = iso(now())
    for name, value in _defaults().items():
        db.insert("limits", {"name": name, "value": value, "set_by": "FIRST_START",
                             "reason": "config/desk.yaml first-start default", "ts": ts})
    db.ex("INSERT OR IGNORE INTO meta(key,value) VALUES('first_start', ?)", (ts,))
    return True


def get(name: str) -> float:
    seed_if_first_start()
    r = db.one("SELECT value FROM limits WHERE name=? ORDER BY id DESC LIMIT 1", (name,))
    if r is None:
        raise KeyError(f"unknown limit {name}")
    return float(r["value"])


def snapshot() -> dict[str, float]:
    seed_if_first_start()
    rows = db.q("SELECT name, value FROM limits WHERE id IN (SELECT MAX(id) FROM limits GROUP BY name)")
    return {r["name"]: float(r["value"]) for r in rows}


def direction_of(name: str, old: float, new: float) -> str:
    d = DIRECTION.get(name)
    if d is None:
        raise KeyError(f"unknown limit {name}")
    if new == old:
        return "same"
    if d == 0:
        return "neutral"
    return "riskier" if (new - old) * d > 0 else "safer"


def set_limit(name: str, value: float, actor: str, reason: str, owner_confirmed: bool = False) -> dict:
    """Owner path only (Telegram). Safer applies at once; riskier/neutral need owner_confirmed (one-time code)."""
    if name not in DIRECTION:
        return {"ok": False, "error": f"unknown limit {name}"}
    old = get(name)
    d = direction_of(name, old, float(value))
    if actor != "OWNER":
        return {"ok": False, "error": "only the owner on Telegram can change a limit"}
    if d in ("riskier", "neutral") and not owner_confirmed:
        return {"ok": False, "needs_code": True, "direction": d, "old": old, "new": float(value)}
    db.insert("limits", {"name": name, "value": float(value), "set_by": actor, "reason": reason, "ts": iso(now())})
    return {"ok": True, "name": name, "old": old, "new": float(value), "direction": d}
