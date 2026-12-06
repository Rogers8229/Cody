"""Engine -> Grok Bot webhooks. One on-call webhook routine per seat (WEBHOOK_<SEAT>_URL / _KEY).

Before each call the Engine checks BOT_RUN_CAP. Any non-200 means that Bot is offline: its vote is NO (silence),
the owner gets ONE Telegram alert, the Engine retries once after 10 minutes, then stops calling it until OPS runs
`desk bot online <SEAT>`. The body is event, id, lane, deadline and a one-line summary. Never a key or a secret.
"""
from __future__ import annotations

import datetime as dt

from . import db, keys, limits, net
from .config import cfg
from .util import iso, now, parse_ts

EVENTS = {
    "case-open": ["HOUND", "PARANOID", "INSPECTOR"],   # INSPECTOR only for Lane B
    "case-ready": ["JUDGE"],
    "position-event": ["EXIT"],
    "book-review": ["EXIT"],
    "limit-event": ["RISK"],
    "trade-closed-loss": ["COACH"],
    "incident": ["OPS", "AUDITOR"],
}


def owners(event: str, lane: str | None) -> list[str]:
    seats = list(EVENTS[event])
    if event == "case-open" and lane != "B":
        seats.remove("INSPECTOR")
    return seats


def runs_today() -> int:
    day = now().strftime("%Y-%m-%d")
    r = db.one("SELECT COUNT(*) n FROM webhook_calls WHERE ok=1 AND substr(ts,1,10)=?", (day,))
    return int(r["n"])


def offline(seat: str):
    return db.get_state(f"bot_offline:{seat}")


def set_online(seat: str) -> None:
    db.del_state(f"bot_offline:{seat}")


def _post(seat: str, body: dict) -> tuple[int, str]:
    url, key = keys.get(f"WEBHOOK_{seat}_URL"), keys.get(f"WEBHOOK_{seat}_KEY")
    if not url or not key:
        return 0, "webhook URL/key not configured"
    try:
        r = net.request("POST", url, headers={"Authorization": f"Bearer {key}"}, json_body=body, retry=False,
                        timeout=10)
        return r.status, "ok" if r.status == 200 else f"HTTP {r.status}"
    except net.AuthError as e:
        return 401, str(e)
    except Exception as e:  # network error, host not allowed, etc.
        return 0, type(e).__name__


def dispatch(event: str, ref_id: str, lane: str | None, deadline: str | None, summary: str,
             seats: list[str] | None = None) -> dict:
    from . import alerts, halts
    body = {"event": event, "id": ref_id, "lane": lane, "deadline": deadline, "summary": summary[:200]}
    out = {}
    for seat in seats or owners(event, lane):
        if offline(seat):
            out[seat] = "offline: not called"
            db.insert("webhook_calls", {"seat": seat, "event": event, "ref_id": ref_id, "status": 0, "ok": 0,
                                        "note": "skipped: seat offline", "ts": iso(now())})
            continue
        if runs_today() >= limits.get("bots.run_cap_per_day"):
            halts.add("SOFT", "DESK", f"BOT_RUN_CAP {int(limits.get('bots.run_cap_per_day'))} reached",
                      "next_utc_day", "ENGINE", key="budget:bot_runs")
            out[seat] = "cap reached: not called"
            db.insert("webhook_calls", {"seat": seat, "event": event, "ref_id": ref_id, "status": 0, "ok": 0,
                                        "note": "skipped: BOT_RUN_CAP", "ts": iso(now())})
            continue
        status, note = _post(seat, body)
        ok = status == 200
        db.insert("webhook_calls", {"seat": seat, "event": event, "ref_id": ref_id, "status": status, "ok": int(ok),
                                    "note": note, "ts": iso(now())})
        out[seat] = note
        if not ok:
            db.set_state(f"bot_offline:{seat}", {"since": iso(now()), "retry_at": iso(now() + dt.timedelta(
                minutes=float(cfg()["bots"]["offline_retry_minutes"]))), "retried": False, "body": body})
            alerts.alert("bot_offline", f"{seat} offline ({note}) on {event} {ref_id}. Its vote counts as NO. "
                                        f"Retry once in 10 min.")
    return out


def retry_offline() -> list[str]:
    """One retry per offline seat, 10 minutes after the failure. Called every Engine tick."""
    done = []
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'bot_offline:%'"):
        import json
        seat = r["key"].split(":", 1)[1]
        st = json.loads(r["value"])
        if st.get("retried") or parse_ts(st["retry_at"]) > now():
            continue
        status, note = _post(seat, st["body"])
        ok = status == 200
        db.insert("webhook_calls", {"seat": seat, "event": st["body"]["event"], "ref_id": st["body"]["id"],
                                    "status": status, "ok": int(ok), "note": "retry: " + note, "ts": iso(now())})
        if ok:
            set_online(seat)
        else:
            st["retried"] = True
            db.set_state(f"bot_offline:{seat}", st)
        done.append(seat)
    return done


def median_webhook_to_vote_minutes(days: int = 7) -> dict:
    """Per seat: median minutes from case-open webhook to that seat's vote."""
    from statistics import median
    since = iso(now() - dt.timedelta(days=days))
    out = {}
    for seat in ("PARANOID", "INSPECTOR"):
        mins = []
        for w in db.q("SELECT ref_id, ts FROM webhook_calls WHERE seat=? AND event='case-open' AND ok=1 AND ts>=?",
                      (seat, since)):
            v = db.one("SELECT ts FROM votes WHERE case_id=? AND seat=? AND filed_by='BOT' ORDER BY id LIMIT 1",
                       (w["ref_id"], seat))
            if v:
                mins.append((parse_ts(v["ts"]) - parse_ts(w["ts"])).total_seconds() / 60)
        out[seat] = round(median(mins), 1) if mins else None
    return out
