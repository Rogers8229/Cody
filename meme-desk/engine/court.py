"""The court. A case is one candidate on trial; the Engine opens it, Bots review it, code decides.

Required votes: Lane A PARANOID, QUANT, RISK. Lane B INSPECTOR, PARANOID, QUANT, RISK. QUANT's and RISK's votes are
filed by CODE from the evidence and the limits; their Bots may add a NO, never a YES. HOUND pitches, never votes.
Any NO ends a REAL case. Missing, late or invalid = NO. A Bot-filed YES without a matching COURT post (JUDGE confirms
it) = NO. No pitch by the deadline = no case. The finder never votes; no seat files for another.
PRACTICE cases run the same flow for calibration; they never arm a ticket.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from . import db, journal, limits, risk, schemas, webhooks
from .permissions import BOT_VOTERS, CODE_VOTERS, PermissionDenied, require_not_riskier
from .util import dumps, iso, new_id, now, parse_ts, runtime_dir

REQUIRED = {"A": ["PARANOID", "QUANT", "RISK"], "B": ["INSPECTOR", "PARANOID", "QUANT", "RISK"]}
RECHECK = {}  # lane -> fn(case_dict) -> list[str] failures. Tests may inject; production resolves via _recheck_fn.


def _recheck_fn(lane: str):
    """Resolve the lane's gate re-check. Imported lazily so a fresh `desk judge` process (no pipeline loaded yet)
    still re-runs every gate on fresh data instead of rejecting for lack of a checker."""
    if lane in RECHECK:
        return RECHECK[lane]
    if lane == "A":
        from . import pipeline
        return pipeline.recheck
    from . import laneb
    return laneb.recheck


class CourtError(ValueError):
    pass


# ------------------------------------------------------------------ status helpers

def status(case_id: str) -> str:
    r = db.one("SELECT status FROM case_status WHERE case_id=? ORDER BY id DESC LIMIT 1", (case_id,))
    return r["status"] if r else "UNKNOWN"


def _set_status(case_id: str, st: str, reason: str) -> None:
    db.insert("case_status", {"case_id": case_id, "status": st, "reason": reason, "ts": iso(now())})


def get_case(case_id: str) -> dict:
    r = db.one("SELECT * FROM cases WHERE id=?", (case_id,))
    if not r:
        raise CourtError(f"no case {case_id}")
    c = json.loads(r["file"])
    c["status"] = status(case_id)
    c["votes"] = [dict(v) for v in db.q("SELECT seat, vote, confidence, reason, strongest_risk, sources, filed_by, "
                                         "ts FROM votes WHERE case_id=? ORDER BY id", (case_id,))]
    p = db.one("SELECT * FROM pitches WHERE case_id=? ORDER BY id LIMIT 1", (case_id,))
    c["pitch"] = dict(p) if p else None
    v = db.one("SELECT * FROM verdicts WHERE case_id=? ORDER BY id DESC LIMIT 1", (case_id,))
    c["verdict"] = dict(v) if v else None
    return c


def list_cases(open_only: bool = False) -> list[dict]:
    out = []
    for r in db.q("SELECT id, lane, kind, opened_at, deadline FROM cases ORDER BY opened_at DESC LIMIT 100"):
        st = status(r["id"])
        if open_only and st not in ("OPEN", "READY"):
            continue
        out.append({**dict(r), "status": st})
    return out


def first_vote(case_id: str, seat: str):
    return db.one("SELECT * FROM votes WHERE case_id=? AND seat=? ORDER BY id LIMIT 1", (case_id, seat))


# ------------------------------------------------------------------ opening

def cases_today(kind: str) -> int:
    day = now().strftime("%Y-%m-%d")
    return db.one("SELECT COUNT(*) n FROM cases WHERE kind=? AND substr(opened_at,1,10)=?", (kind, day))["n"]


def _evidence_hash(ev: dict) -> str:
    return hashlib.sha256(dumps(ev).encode()).hexdigest()[:16]


def code_votes(case: dict) -> list[dict]:
    """QUANT and RISK votes, filed by code. QUANT: evidence PASS and EV >= MIN_EV at 2x costs. RISK: limits room."""
    ev = case["evidence"]
    t1p = float(ev.get("t1_rate") or 0.0)
    q_ok = ev.get("status") == "PASS" and float(ev.get("ev_2x", -9)) >= limits.get("desk.min_ev_r")
    q_reason = (f"n={ev.get('n')}. EV {ev.get('ev_2x')}R at 2x costs. OOS PF {ev.get('oos_pf')}. "
                f"status {ev.get('status')}")
    fails = risk.exposure_failures(case["lane"], case.get("narrative") or "__pending__", case["open_risk_after"] -
                                   risk.open_risk_usd())
    fails = [f for f in fails if "no narrative tag" not in f]
    r_ok = not fails and case["proposed_qty"] > 0
    r_reason = "limits have room" if r_ok else "; ".join(fails) or "size rounds to zero"
    return [{"seat": "QUANT", "vote": "YES" if q_ok else "NO", "confidence": t1p, "reason": q_reason,
             "strongest_risk": "out-of-sample decay", "sources": ["evidence:strategy_book"]},
            {"seat": "RISK", "vote": "YES" if r_ok else "NO", "confidence": t1p, "reason": r_reason,
             "strongest_risk": "memes move together: open risk counts as one bet", "sources": ["ledger"]}]


def open_case(cand: dict, kind: str = "REAL") -> dict:
    """cand: the candidate record + gates + score + evidence + plan. Returns {"ok", "case_id"|"error"}."""
    from . import RELEASE
    lane = cand["lane"]
    if kind == "REAL" and cases_today("REAL") >= limits.get("court.max_cases_per_day"):
        return {"ok": False, "error": "court cap: max cases today reached"}
    if kind == "PRACTICE" and cases_today("PRACTICE") >= limits.get("court.practice_per_day"):
        return {"ok": False, "error": "practice cap reached"}
    prior = db.q("SELECT id, file FROM cases WHERE candidate_id=? ORDER BY opened_at", (cand["candidate_id"],))
    prior_id = None
    if prior:
        if len(prior) >= 2:
            return {"ok": False, "error": "a rejected case may come back once only"}
        if status(prior[0]["id"]) not in ("REJECTED",):
            return {"ok": False, "error": f"case {prior[0]['id']} for this candidate is {status(prior[0]['id'])}"}
        if _evidence_hash(json.loads(prior[0]["file"])["evidence"]) == _evidence_hash(cand["evidence"]):
            return {"ok": False, "error": "re-open refused: no new evidence"}
        prior_id = prior[0]["id"]
    t = now()
    cid = new_id("CASE")
    deadline = t + dt.timedelta(minutes=limits.get("court.reviewer_minutes"))
    jdead = deadline + dt.timedelta(minutes=limits.get("court.judge_minutes"))
    snap = limits.snapshot()
    case = {
        "id": cid, "kind": kind, "lane": lane,
        "token": {"symbol": cand["symbol"], "mint": cand.get("mint"), "links": cand.get("links", [])},
        "setup": cand["setup"], "setup_version": cand["setup_version"], "signals": cand.get("signals", []),
        "narrative": None, "entry_zone": cand["entry_zone"], "breakout": cand["breakout"], "stop": cand["stop"],
        "targets": {"t1": cand["t1"], "t2": cand["t2"]}, "time_stop_hours": limits.get(f"{lane}.time_stop_hours"),
        "invalidation": cand["invalidation"], "gates": cand["gates"], "score": cand["score"],
        "evidence": cand["evidence"], "proposed_qty": cand["proposed_qty"],
        "proposed_notional": cand["proposed_qty"] * cand["entry_zone"][1],
        "open_risk_after": risk.open_risk_usd() + cand["proposed_qty"] * (cand["entry_zone"][1] - cand["stop"]),
        "deadline": iso(deadline), "judge_deadline": iso(jdead), "required_voters": REQUIRED[lane],
        "untrusted_text": cand.get("untrusted_text", {}), "release": RELEASE, "limits_snapshot": snap,
        "finder": cand.get("finder", "ENGINE-SCAN"), "candidate_id": cand["candidate_id"],
    }
    schemas.validate("case", case)
    db.insert("cases", {"id": cid, "candidate_id": cand["candidate_id"], "lane": lane, "kind": kind,
                        "opened_at": iso(t), "deadline": iso(deadline), "judge_deadline": iso(jdead), "file": case,
                        "release": RELEASE, "setup_version": cand["setup_version"], "limits_snapshot": snap,
                        "prior_case_id": prior_id})
    (runtime_dir("court") / f"{cid}.json").write_text(json.dumps(case, indent=1, sort_keys=True))
    _set_status(cid, "OPEN", f"{kind} case opened")
    for v in code_votes(case):
        db.insert("votes", {"case_id": cid, "seat": v["seat"], "vote": v["vote"], "confidence": v["confidence"],
                            "reason": v["reason"], "strongest_risk": v["strongest_risk"], "sources": v["sources"],
                            "filed_by": "CODE", "post_text": "", "ts": iso(now())})
    if kind == "REAL" and any(v["vote"] == "NO" for v in code_votes(case)):
        no = [v for v in code_votes(case) if v["vote"] == "NO"][0]
        _end(cid, f"code vote NO by {no['seat']}: {no['reason']}")
        return {"ok": True, "case_id": cid, "status": "REJECTED", "note": "ended by a code vote; no Bot woken"}
    webhooks.dispatch("case-open", cid, lane, iso(deadline),
                      f"{kind} {lane} {cand['symbol']} {cand['setup']} score {cand['score']['total']}/10")
    return {"ok": True, "case_id": cid, "status": "OPEN", "deadline": iso(deadline)}


# ------------------------------------------------------------------ Bot actions

def pitch(case_id: str, payload: dict, actor: str) -> dict:
    if actor != "HOUND":
        raise PermissionDenied("only HOUND pitches")
    schemas.validate("pitch", {**payload, "case_id": case_id})
    if status(case_id) != "OPEN":
        raise CourtError(f"case is {status(case_id)}")
    c = get_case(case_id)
    if now() > parse_ts(c["deadline"]):
        raise CourtError("late: the pitch deadline has passed")
    if c["pitch"]:
        raise CourtError("one pitch per case")
    db.insert("pitches", {"case_id": case_id, "actor": actor, "narrative": payload["narrative"],
                          "stage": payload["stage"], "text": payload["text"], "sources": payload["sources"],
                          "ts": iso(now())})
    journal.append_md("pitches.md", f"- {iso(now())} | {case_id} | {c['token']['symbol']} | {payload['narrative']} | "
                                    f"{payload['stage']} | {payload['text'][:300]} | sources: {payload['sources']}")
    _maybe_ready(case_id)
    return {"ok": True}


def vote(case_id: str, payload: dict, actor: str) -> dict:
    seat = payload.get("seat")
    if actor != seat:
        from . import incidents
        incidents.open_incident("impersonation", f"{actor} tried to file a vote as {seat} on {case_id}")
        raise PermissionDenied(f"{actor} may not file for {seat}: no seat files for another")
    schemas.validate("vote", {**payload, "case_id": case_id})
    c = get_case(case_id)
    if seat not in c["required_voters"]:
        raise CourtError(f"{seat} is not a required voter on this case")
    if c["finder"].split("-")[0] == seat:
        raise PermissionDenied("the finder never votes")
    if c["status"] not in ("OPEN",):
        raise CourtError(f"case is {c['status']}: votes closed")
    if now() > parse_ts(c["deadline"]):
        raise CourtError("late: the vote deadline has passed (counts as NO)")
    if seat in CODE_VOTERS:
        if payload["vote"] == "YES":
            raise PermissionDenied(f"{seat}'s YES is filed by code; the {seat} Bot may only add a NO")
    elif first_vote(case_id, seat):
        raise CourtError(f"{seat} already voted on this case")
    db.insert("votes", {"case_id": case_id, "seat": seat, "vote": payload["vote"],
                        "confidence": payload["confidence"], "reason": payload["reason"],
                        "strongest_risk": payload.get("strongest_risk", ""), "sources": payload.get("sources", []),
                        "filed_by": "BOT", "post_text": payload["post_text"], "ts": iso(now())})
    if payload["vote"] == "NO" and c["kind"] == "REAL":
        _end(case_id, f"NO by {seat}: {payload['reason'][:200]}")
        return {"ok": True, "case": "REJECTED"}
    _maybe_ready(case_id)
    return {"ok": True, "case": status(case_id)}


def effective_votes(case_id: str) -> dict[str, str]:
    """Per required seat: NO if any NO was filed (code or Bot), else the first YES."""
    out = {}
    for r in db.q("SELECT seat, vote FROM votes WHERE case_id=? ORDER BY id", (case_id,)):
        if out.get(r["seat"]) == "NO":
            continue
        out[r["seat"]] = "NO" if r["vote"] == "NO" else out.get(r["seat"], "YES")
    return out


def _maybe_ready(case_id: str) -> None:
    c = get_case(case_id)
    if c["status"] != "OPEN" or not c["pitch"]:
        return
    ev = effective_votes(case_id)
    bot_seats = [s for s in c["required_voters"] if s in BOT_VOTERS]
    if all(first_vote(case_id, s) for s in bot_seats) and all(s in ev for s in c["required_voters"]):
        _set_status(case_id, "READY", "every required vote is in")
        webhooks.dispatch("case-ready", case_id, c["lane"], c["judge_deadline"],
                          f"{c['kind']} {c['token']['symbol']}: all votes in; check procedure")


def _end(case_id: str, reason: str) -> None:
    _set_status(case_id, "REJECTED", reason)
    c = get_case(case_id)
    journal.append_md("kills.md", f"- {iso(now())} | {case_id} | {c['token']['symbol']} | {c['setup']} | {reason}")
    shadow_track(c, "VETOED")
    n = db.one("SELECT COUNT(*) n FROM cases cs WHERE json_extract(cs.file,'$.setup')=? AND cs.kind='REAL' AND "
               "(SELECT status FROM case_status WHERE case_id=cs.id ORDER BY id DESC LIMIT 1)='REJECTED'",
               (c["setup"],))["n"]
    if n >= limits.get("court.max_rejections_before_graveyard") and n % int(
            limits.get("court.max_rejections_before_graveyard")) == 0:
        from . import learning
        learning.graveyard(c["setup"], f"rejected {n} times by the court", "ENGINE")


def shadow_track(c: dict, kind: str) -> None:
    """Every rejected or expired case is shadow-tracked to its outcome, so vetoes can be graded."""
    sid = f"SH-{c['id']}"
    if db.one("SELECT 1 FROM shadow WHERE id=?", (sid,)):
        return
    db.insert("shadow", {"id": sid, "candidate_id": c["candidate_id"], "lane": c["lane"], "symbol": c["token"]["symbol"],
                         "setup": c["setup"], "kind": kind, "entry": c["entry_zone"][1], "stop": c["stop"],
                         "t1": c["targets"]["t1"], "t2": c["targets"]["t2"], "qty": c["proposed_qty"],
                         "quote_ref": None, "ts": iso(now()), "data": {"case_id": c["id"]}})


def judge(case_id: str, payload: dict, actor: str) -> dict:
    if actor != "JUDGE":
        raise PermissionDenied("only JUDGE files a verdict")
    schemas.validate("verdict", {**payload, "case_id": case_id})
    c = get_case(case_id)
    if c["status"] != "READY":
        raise CourtError(f"case is {c['status']}: JUDGE rules only on READY cases")
    if now() > parse_ts(c["judge_deadline"]):
        raise CourtError("late: the judge deadline has passed (counts as NO)")
    decision = payload["decision"]
    problems = []
    if decision == "approve":
        ev = effective_votes(case_id)
        for s in c["required_voters"]:
            if ev.get(s) != "YES":
                problems.append(f"{s}: {ev.get(s, 'missing')}")
        for s in c["required_voters"]:
            fv = first_vote(case_id, s)
            if s in BOT_VOTERS and fv and fv["vote"] == "YES" and s not in payload["confirmed_posts"]:
                problems.append(f"{s} YES has no confirmed matching COURT post")
            if s in BOT_VOTERS and fv and fv["vote"] == "YES" and len(fv["strongest_risk"] or "") < 5:
                problems.append(f"{s} YES names no strongest risk")
        if not c["pitch"]:
            problems.append("no pitch")
        if problems:
            raise PermissionDenied("JUDGE cannot approve over: " + "; ".join(problems))
    db.insert("verdicts", {"case_id": case_id, "decision": decision, "reason": payload["reason"],
                           "confirmed_posts": payload["confirmed_posts"], "actor": actor, "ts": iso(now())})
    if c["kind"] == "PRACTICE":
        _set_status(case_id, "PRACTICE_DONE", f"JUDGE {decision}: {payload['reason'][:200]}")
        shadow_track(c, "PRACTICE")
        return {"ok": True, "case": "PRACTICE_DONE", "note": "practice verdicts only feed scorecards"}
    if decision == "reject":
        _end(case_id, f"JUDGE reject: {payload['reason'][:200]}")
        return {"ok": True, "case": "REJECTED"}
    return engine_recheck_and_arm(case_id)


def engine_recheck_and_arm(case_id: str) -> dict:
    from . import counsel
    c = get_case(case_id)
    fails = []
    ev = effective_votes(case_id)
    if any(ev.get(s) != "YES" for s in c["required_voters"]):
        fails.append("not unanimous")
    fails += _recheck_fn(c["lane"])(c)
    narrative = c["pitch"]["narrative"] if c["pitch"] else None
    from . import laneb, pipeline
    watched = pipeline.watching(c["candidate_id"]) if c["lane"] == "A" else laneb.watching(c["candidate_id"])
    if not watched:
        fails.append("the retest already happened or failed before approval: missed, never chase")
    fails += risk.exposure_failures(c["lane"], narrative, c["proposed_qty"] * (c["entry_zone"][1] - c["stop"]))
    if fails:
        _end(case_id, "Engine re-check failed: " + "; ".join(fails)[:300])
        return {"ok": True, "case": "REJECTED", "why": fails}
    cr = counsel.review(c)
    if cr["verdict"] == "NO":
        _end(case_id, f"COUNSEL NO: {cr['reason'][:200]}")
        return {"ok": True, "case": "REJECTED", "why": ["COUNSEL NO"], "counsel": cr}
    tid = arm_ticket(c, narrative)
    _set_status(case_id, "APPROVED", f"ticket {tid} armed (COUNSEL {cr['verdict']})")
    return {"ok": True, "case": "APPROVED", "ticket": tid, "counsel": cr["verdict"]}


# ------------------------------------------------------------------ deadlines

def process_deadlines() -> list[str]:
    out = []
    for c in list_cases(open_only=True):
        full = get_case(c["id"])
        if full["status"] == "OPEN" and now() > parse_ts(full["deadline"]):
            if not full["pitch"]:
                _set_status(c["id"], "REJECTED", "no pitch by the deadline = no case")
                shadow_track(full, "NO_PITCH")
                out.append(f"{c['id']}: no pitch")
                continue
            missing = [s for s in full["required_voters"] if not first_vote(c["id"], s)]
            for s in missing:
                db.insert("votes", {"case_id": c["id"], "seat": s, "vote": "NO", "confidence": 0.5,
                                    "reason": "silence = NO (deadline passed)", "strongest_risk": "",
                                    "sources": [], "filed_by": "SILENCE", "post_text": "", "ts": iso(now())})
            if full["kind"] == "PRACTICE":
                _set_status(c["id"], "READY", "practice: deadline reached")
                webhooks.dispatch("case-ready", c["id"], full["lane"], full["judge_deadline"],
                                  "PRACTICE case: deadline reached; rule on procedure")
            else:
                _end(c["id"], f"silence = NO: {missing}" if missing else "deadline")
            out.append(f"{c['id']}: deadline, missing {missing}")
        elif full["status"] == "READY" and now() > parse_ts(full["judge_deadline"]):
            if full["kind"] == "PRACTICE":
                _set_status(c["id"], "PRACTICE_DONE", "JUDGE silent (practice)")
            else:
                _end(c["id"], "JUDGE silent past deadline = NO")
            out.append(f"{c['id']}: judge silence")
    expire_tickets()
    return out


# ------------------------------------------------------------------ tickets

def arm_ticket(c: dict, narrative: str) -> str:
    from . import RELEASE
    tid = new_id("TKT")
    exp = now() + dt.timedelta(hours=limits.get(f"{c['lane']}.ticket_ttl_hours"))
    t = {"id": tid, "case_id": c["id"], "lane": c["lane"], "symbol": c["token"]["mint"] or c["token"]["symbol"],
         "approved_qty": c["proposed_qty"], "breakout": c["breakout"], "stop": c["stop"], "t1": c["targets"]["t1"],
         "t2": c["targets"]["t2"], "invalidation": c["invalidation"], "expires_at": iso(exp)}
    schemas.validate("ticket", t)
    db.insert("tickets", {**t, "setup": c["setup"], "narrative": narrative, "ts": iso(now()), "release": RELEASE,
                          "setup_version": c["setup_version"], "limits_snapshot": c["limits_snapshot"]})
    db.insert("ticket_events", {"ticket_id": tid, "event": "ARMED", "qty": c["proposed_qty"],
                                "reason": f"case {c['id']} approved", "actor": "ENGINE", "ts": iso(now())})
    return tid


def ticket_state(tid: str) -> dict:
    t = db.one("SELECT * FROM tickets WHERE id=?", (tid,))
    if not t:
        raise CourtError(f"no ticket {tid}")
    evs = db.q("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (tid,))
    qty, st = t["approved_qty"], "ARMED"
    for e in evs:
        if e["event"] in ("ARMED", "SHRUNK"):
            qty = e["qty"]
        if e["event"] in ("ARMED", "SHRUNK", "BLOCKED", "EXPIRED", "FIRED", "CANCELLED"):
            st = "ARMED" if e["event"] == "SHRUNK" else e["event"]
    return {**dict(t), "qty": qty, "state": st, "events": [dict(e) for e in evs]}


def active_tickets() -> list[dict]:
    return [ticket_state(r["id"]) for r in db.q("SELECT id FROM tickets") if ticket_state(r["id"])["state"] == "ARMED"]


def shrink(tid: str, qty: float, actor: str, reason: str) -> dict:
    t = ticket_state(tid)
    if t["state"] != "ARMED":
        raise CourtError(f"ticket is {t['state']}")
    require_not_riskier(actor, "qty", t["qty"], qty, f"ticket {tid} size")
    if qty <= 0:
        return block(tid, actor, reason or "shrunk to zero")
    db.insert("ticket_events", {"ticket_id": tid, "event": "SHRUNK", "qty": qty, "reason": reason, "actor": actor,
                                "ts": iso(now())})
    return {"ok": True, "qty": qty, "was": t["qty"]}


def block(tid: str, actor: str, reason: str) -> dict:
    t = ticket_state(tid)
    if t["state"] != "ARMED":
        raise CourtError(f"ticket is {t['state']}")
    db.insert("ticket_events", {"ticket_id": tid, "event": "BLOCKED", "qty": None, "reason": reason, "actor": actor,
                                "ts": iso(now())})
    return {"ok": True, "state": "BLOCKED"}


def ticket_event(tid: str, event: str, reason: str, qty=None) -> None:
    db.insert("ticket_events", {"ticket_id": tid, "event": event, "qty": qty, "reason": reason, "actor": "ENGINE",
                                "ts": iso(now())})


def expire_tickets() -> list[str]:
    out = []
    for t in active_tickets():
        if now() >= parse_ts(t["expires_at"]):
            ticket_event(t["id"], "EXPIRED", "retest did not hold before expiry")
            shadow_track(get_case(t["case_id"]), "EXPIRED")
            out.append(t["id"])
    return out

