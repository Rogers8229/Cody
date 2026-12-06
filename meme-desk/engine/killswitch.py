"""Kill switch: a separate process that checks every 15 s (`python -m engine.killswitch`), or once per `desk tick`.

SOFT halt (no new entries, stops stay live): daily loss (baseline = stored UTC day-start equity, reset 00:00 UTC,
lifts next UTC day), weekly loss (lifts on owner OK), stale data (lifts when fresh), any budget cap.
HARD kill (cancel the desk's own orders, close the desk's own positions, desk OFF until owner RESUME): drawdown from
the stored peak, STOP from the owner or any Bot, venue vs ledger mismatch, lost Engine heartbeat, key/auth error,
failed integrity check.
"""
from __future__ import annotations

import datetime as dt
import sys
import time
import traceback

from . import db, halts, limits, paper
from .config import cfg
from .util import iso, now


def hard_kill(reason: str, actor: str) -> dict:
    from . import execution
    hid = halts.add("HARD", "DESK", reason, "owner_resume", actor)
    cancelled = execution.cancel_all_desk_orders(f"hard kill: {reason}")
    closed = execution.close_all_desk_positions(f"hard kill: {reason}")
    return {"halt": hid, "orders_cancelled": cancelled, "positions_closed": closed}


def heartbeat_age(name: str):
    return db.state_age_seconds(f"hb:{name}")


def entries_allowed(lane: str) -> tuple[bool, list[str]]:
    """Every new entry must pass this AND a fresh kill-switch heartbeat. Fail closed on any doubt."""
    why = []
    if halts.desk_off():
        why.append("desk OFF (hard kill): owner RESUME needed")
    why += halts.blocked(lane)
    age = heartbeat_age("killswitch")
    if age is None or age > cfg()["killswitch"]["heartbeat_max_seconds"]:
        why.append(f"kill-switch heartbeat stale ({'never' if age is None else f'{age:.0f}s'})")
    if not db.get_state("integrity_ok", False):
        why.append("integrity not verified (no deploy record, or files changed)")
    if not db.get_state(f"warm:{lane}", False):
        why.append(f"warm-up: lane {lane} feeds lack history for their gates")
    return (not why), why


def _baselines(eq: float) -> dict:
    t = now()
    day, week = t.strftime("%Y-%m-%d"), t.strftime("%G-W%V")
    peak = db.get_state("peak_equity")
    if peak is None or eq > peak:
        peak = eq
        db.set_state("peak_equity", peak)
    ds = db.get_state("day_start")
    if not ds or ds.get("date") != day:
        ds = {"date": day, "equity": eq}
        db.set_state("day_start", ds)
    ws = db.get_state("week_start")
    if not ws or ws.get("week") != week:
        ws = {"week": week, "equity": eq}
        db.set_state("week_start", ws)
    return {"peak": peak, "day_start": ds["equity"], "week_start": ws["equity"]}


def check() -> dict:
    from . import execution, incidents, integrity
    db.set_state("hb:killswitch", iso(now()))
    out: dict = {"ts": iso(now()), "actions": []}
    # integrity, every integrity_seconds
    last = db.get_state("integrity_checked_at")
    if last is None or (now() - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() >= \
            cfg()["killswitch"]["integrity_seconds"]:
        res = integrity.check()
        db.set_state("integrity_checked_at", iso(now()))
        if res["recorded"] and not res["ok"]:
            db.set_state("integrity_ok", False)
            if not halts.desk_off():
                incidents.open_incident("integrity", f"files changed outside a deploy: {res['changed'][:10]}")
            out["actions"].append(hard_kill(f"integrity check failed: {len(res['changed'])} file(s) changed",
                                            "ENGINE"))
        else:
            db.set_state("integrity_ok", bool(res["ok"]))
    # equity limits
    eq = paper.desk_equity()
    b = _baselines(eq)
    out.update(equity=eq, **b)
    daily = (b["day_start"] - eq) / b["day_start"] if b["day_start"] else 0.0
    weekly = (b["week_start"] - eq) / b["week_start"] if b["week_start"] else 0.0
    dd = (b["peak"] - eq) / b["peak"] if b["peak"] else 0.0
    if dd >= limits.get("desk.drawdown_kill") and not halts.desk_off():
        out["actions"].append(hard_kill(f"DRAWDOWN_KILL: {dd:.2%} below peak ${b['peak']:.2f}", "ENGINE"))
    if daily >= limits.get("desk.daily_loss"):
        halts.add("SOFT", "DESK", f"DAILY_LOSS {daily:.2%} of day-start ${b['day_start']:.2f}", "next_utc_day",
                  "ENGINE", key=f"daily_loss:{now().strftime('%Y-%m-%d')}")
    if weekly >= limits.get("desk.weekly_loss"):
        halts.add("SOFT", "DESK", f"WEEKLY_LOSS {weekly:.2%} of week-start ${b['week_start']:.2f}", "owner_ok",
                  "ENGINE", key=f"weekly_loss:{now().strftime('%G-W%V')}")
    # Engine heartbeat (daemon mode only; in tick mode each tick writes both heartbeats)
    if db.get_state("run_mode") == "daemon":
        age = heartbeat_age("engine")
        if age is not None and age > cfg()["killswitch"]["heartbeat_max_seconds"] and not halts.desk_off():
            out["actions"].append(hard_kill(f"Engine heartbeat lost ({age:.0f}s)", "ENGINE"))
    # stale data
    fresh = {}
    stale_a = db.state_age_seconds("data_ok:A")
    if stale_a is not None and stale_a > cfg()["killswitch"]["stale_data_minutes"] * 60:
        halts.add("SOFT", "A", f"stale data: no fresh Lane A bar for {stale_a / 60:.0f} min", "data_fresh", "ENGINE",
                  key="stale:A")
    fresh["A"] = stale_a is not None and stale_a <= cfg()["killswitch"]["stale_data_minutes"] * 60
    stale_b = db.state_age_seconds("data_ok:B")
    if stale_b is not None and stale_b > 600:
        halts.add("SOFT", "B", f"stale data: Lane B feed silent {stale_b / 60:.0f} min", "data_fresh", "ENGINE",
                  key="stale:B")
    fresh["B"] = stale_b is not None and stale_b <= 600
    # budget caps
    spent = counsel_spend_today()
    if spent >= limits.get("counsel.daily_usd_cap"):
        halts.add("SOFT", "DESK", f"COUNSEL budget ${spent:.2f} reached", "next_utc_day", "ENGINE",
                  key=f"budget:counsel:{now().strftime('%Y-%m-%d')}")
    # venue vs ledger
    try:
        bad = execution.reconcile_venue()
    except Exception as e:
        bad = [f"reconcile failed: {type(e).__name__}"]
    if bad and not halts.desk_off():
        incidents.open_incident("mismatch", "; ".join(bad))
        out["actions"].append(hard_kill(f"venue vs ledger mismatch: {bad[0]}", "ENGINE"))
    out["lifted"] = halts.auto_lift(fresh)
    if now().minute < 15 and db.get_state("eqmark_hour") != now().strftime("%Y-%m-%dT%H"):
        for lane in ("A", "B"):
            db.insert("equity_marks", {"lane": lane, "equity": paper.lane_equity(lane), "ts": iso(now())})
        db.set_state("eqmark_hour", now().strftime("%Y-%m-%dT%H"))
    out["dd"], out["daily"], out["weekly"] = dd, daily, weekly
    return out


def counsel_spend_today() -> float:
    day = now().strftime("%Y-%m-%d")
    return float(db.one("SELECT COALESCE(SUM(usd),0) s FROM counsel_calls WHERE substr(ts,1,10)=?", (day,))["s"])


def main() -> None:
    every = cfg()["killswitch"]["check_seconds"]
    while True:
        try:
            check()
        except Exception:
            traceback.print_exc(file=sys.stderr)
        time.sleep(every)


if __name__ == "__main__":
    main()
