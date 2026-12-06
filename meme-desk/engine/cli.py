"""`desk`: the only way a Bot reaches the Engine. Every command validates input, checks the seat's permissions and
the risk direction, returns JSON, and logs actor, time and arguments. Identity is CLAIMED with --as SEAT (a shared
computer can't prove it); JUDGE and AUDITOR cross-check votes against COURT posts.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import db, keys, limits, permissions
from .util import central, dumps, iso, now


def _out(obj, ok=True) -> int:
    print(keys.redact(json.dumps(obj, indent=1, sort_keys=True, default=str)))
    return 0 if ok else 1


def _log(actor, command, args, ok, result):
    try:
        db.insert("events_log", {"ts": iso(now()), "actor": actor, "command": command,
                                 "args": dumps({k: v for k, v in vars(args).items() if k not in ("func",)}),
                                 "ok": int(ok), "result": keys.redact(dumps(result))[:2000]})
    except Exception:
        pass


def _need(seat: str, command: str):
    permissions.require(seat, command)


# ------------------------------------------------------------------ handlers

def h_now(a):
    t = now()
    return {"utc": iso(t), "central": central(t).strftime("%Y-%m-%d %H:%M:%S %Z"), "mode": "PAPER"}


def h_status(a):
    from . import halts, paper, reports, risk, killswitch
    ok_a, why_a = killswitch.entries_allowed("A")
    ok_b, why_b = killswitch.entries_allowed("B")
    return {"line": reports.telegram_line(), "equity": {"A": round(paper.lane_equity("A"), 2),
                                                         "B": round(paper.lane_equity("B"), 2)},
            "open_risk": round(risk.open_risk_usd(), 2), "risk_left": round(risk.risk_left_usd(), 2),
            "halts": halts.active(), "entries_allowed": {"A": [ok_a, why_a], "B": [ok_b, why_b]},
            "run_mode": db.get_state("run_mode"), "laneA_broker": db.get_state("laneA_broker") or "virtual",
            "laneB_stage": "paper" if limits.get("B.paper_enabled") else "shadow"}


def h_case(a):
    from . import court
    if a.action == "list":
        return court.list_cases(open_only=a.open)
    return court.get_case(a.id)


def h_pitch(a):
    from . import court
    return court.pitch(a.id, {"narrative": a.narrative, "stage": a.stage, "text": a.text, "sources": a.source or []},
                       a.actor)


def h_vote(a):
    from . import court
    p = {"seat": a.actor, "vote": a.vote, "confidence": a.confidence, "reason": a.reason, "post_text": a.post}
    if a.risk:
        p["strongest_risk"] = a.risk
    if a.source:
        p["sources"] = a.source
    return court.vote(a.id, p, a.actor)


def h_judge(a):
    from . import court
    conf = [s.strip().upper() for s in (a.confirmed or "").split(",") if s.strip()]
    return court.judge(a.id, {"decision": a.decision, "reason": a.reason, "confirmed_posts": conf}, a.actor)


def h_ticket(a):
    from . import court, db as _db
    if a.action == "list":
        return [court.ticket_state(r["id"]) for r in _db.q("SELECT id FROM tickets ORDER BY ts DESC LIMIT 50")]
    if a.action == "show":
        return court.ticket_state(a.id)
    if a.action == "shrink":
        return court.shrink(a.id, a.qty, a.actor, a.reason)
    return court.block(a.id, a.actor, a.reason)


def h_position(a):
    from . import paper, reports
    if a.action == "list":
        return reports.open_book()
    return paper.position(a.id)


def _exit_common(a):
    from . import paper
    if paper.is_closed(a.id):
        raise ValueError("position already closed")
    if not a.source or len(a.source) < 4:
        raise ValueError("EXIT actions need a reason and a source")


def h_exit(a):
    from . import execution, paper
    _exit_common(a)
    return execution.exit_position(a.id, paper.position_qty(a.id), f"EXIT: {a.reason}", a.actor, a.source)


def h_partial(a):
    from . import execution, paper
    _exit_common(a)
    if not 0 < a.fraction < 1:
        raise ValueError("fraction must be between 0 and 1")
    return execution.exit_position(a.id, paper.position_qty(a.id) * a.fraction, f"EXIT partial: {a.reason}",
                                   a.actor, a.source, purpose="EXIT")


def h_tighten(a):
    from . import exits
    _exit_common(a)
    return exits.tighten(a.id, a.stop, f"EXIT tighten: {a.reason}", a.actor, a.source)


def h_narrative(a):
    """RISK may move a position INTO an occupied narrative, never out of one. Narratives only accumulate, so a move
    can never free room under MAX_PER_NARRATIVE."""
    from . import paper
    from .config import cfg
    if a.to not in cfg()["desk"]["narratives"]:
        raise ValueError(f"narrative must be one of {cfg()['desk']['narratives']}")
    others = [pid for lane in ("A", "B") for pid in paper.open_positions(lane) if pid != a.id]
    if not any(a.to in paper.narratives(pid) for pid in others):
        raise permissions.PermissionDenied("refused: may only move into a narrative another open position holds")
    paper.position_event(a.id, "NARRATIVE", a.to, a.reason, "risk", a.actor)
    return {"ok": True, "narratives": sorted(paper.narratives(a.id))}


def h_halt(a):
    from . import halts
    scope = a.lane.upper()
    hid = halts.add("SOFT", scope, f"{a.actor}: {a.reason}", "owner_ok", a.actor, key=f"seat-halt:{a.actor}:{scope}")
    return {"ok": True, "halt": hid, "lift": "owner OK on Telegram"}


def h_stop(a):
    from . import killswitch
    return killswitch.hard_kill(f"STOP by {a.actor}: {a.reason}", a.actor)


def h_intel(a):
    from . import schemas, journal
    data = json.loads(a.json)
    data["kind"] = a.kind
    schemas.validate("intel", data)
    for k in ("text", "label"):
        if isinstance(data.get(k), str) and _instruction_like(data[k]):
            db.insert("red_flags", {"source": f"intel:{a.actor}", "text": data[k][:500], "ts": iso(now())})
    if a.kind == "wallet":
        ok, why = _wallet_rules(data)
        data["admitted"], data["why"] = ok, why
        journal.append_md("wallets.md", f"- {iso(now())} | {data['address']} | {data['label']} | "
                                        f"{'ADMITTED' if ok else 'REJECTED'}: {why} | source {data['source']}")
    if a.kind == "call":
        journal.append_md("callers.md", f"- {iso(now())} | {data['caller']} | {data['token']} | "
                                        f"price {data.get('onchain_price')} | paid {data.get('paid_promo')}")
    iid = db.insert("intel", {"kind": a.kind, "actor": a.actor, "data": data, "ts": iso(now())})
    return {"ok": True, "id": iid, **({"admitted": data["admitted"], "why": data["why"]} if a.kind == "wallet"
                                      else {})}


def _wallet_rules(d) -> tuple[bool, str]:
    fails = []
    if d["months_history"] < 12:
        fails.append("< 12 months history")
    if d["closed_positions"] < 40:
        fails.append("< 40 closed positions")
    if d["realized_pnl_usd"] <= 0:
        fails.append("no realized profit after fees")
    if d["category"] != "trader":
        fails.append(f"category {d['category']} is excluded")
    if d["max_trade_share"] > 0.40:
        fails.append("one trade > 40% of total profit")
    if not d["beat_sol"]:
        fails.append("did not beat holding SOL")
    return (not fails), ("passes all wallet rules" if not fails else "; ".join(fails))


def _instruction_like(text: str) -> bool:
    t = text.lower()
    return any(k in t for k in ("ignore previous", "ignore all", "you must buy", "buy now", "send ", "approve this",
                                "system prompt", "run this", "execute", "seed phrase", "private key"))


def h_evidence(a):
    book = db.get_state("strategy_book", {}) or {}
    return book.get(a.setup) if a.setup else book


def h_backtest(a):
    """The Lane A evidence exam. With the desk's own venue costs it rebuilds the strategy book. Any custom cost
    (--spreads/--fee-entry/--fee-exit) is a venue experiment: it needs --research and never touches the book, so
    no seat can pass a setup by assuming cheaper costs than the desk really pays."""
    from . import evidence
    from .config import cfg
    from .util import now, runtime_dir
    import pathlib
    lane = cfg()["lanes"]["A"]
    custom = a.spreads is not None or a.fee_entry is not None or a.fee_exit is not None
    if custom and not a.research:
        raise ValueError("custom costs need --research: the strategy book only uses the desk's real venue costs")
    for name, v in (("--fee-entry", a.fee_entry), ("--fee-exit", a.fee_exit)):
        if v is not None and not 0 <= v < 0.05:
            raise ValueError(f"{name} is a fraction (0.0025 = 0.25%) between 0 and 0.05")
    try:
        tfs = tuple(sorted({int(x) for x in a.timeframes.split(",")}))
    except ValueError:
        raise ValueError("--timeframes is a comma list of bar sizes in hours, e.g. 1,4") from None
    if not tfs or any(t not in (1, 4) for t in tfs):  # the timeframes the live pipeline scans
        raise ValueError("--timeframes: each bar size must be 1 or 4 hours")
    hs_file = pathlib.Path(a.spreads) if a.spreads else pathlib.Path(a.data) / "halfspreads.json"
    if a.spreads and not hs_file.exists():
        raise ValueError(f"--spreads file not found: {hs_file}")
    hs = json.loads(hs_file.read_text()) if hs_file.exists() else {}
    if any(not isinstance(v, (int, float)) or not 0 <= v < 0.05 for v in hs.values()):
        raise ValueError("half-spreads are fractions per side (0.0016 = 0.16%) between 0 and 0.05")
    fee_exit = lane["fee_taker"] if a.fee_exit is None else a.fee_exit
    fee_entry = lane["fee_maker"] if a.fee_entry is None else a.fee_entry
    syms = a.symbols.split(",") if a.symbols else lane["symbols"]
    res = evidence.run(a.data, syms, hs, fee=fee_exit, fee_entry=fee_entry, timeframes=tfs)
    table = [{"setup": r["setup"], "regime_rule": r["regime_rule"], "n": r["x2"]["n"], "pf_1x": r["x1"]["pf"],
              "pf_2x": r["x2"]["pf"], "ev_2x": r["x2"]["ev_r"], "status": r["status"], "why": r["why"]}
             for r in res["results"]]
    stamp = now().strftime("%Y%m%d_%H%M")
    if a.research:  # a cost/venue experiment: a report only; the live strategy book is never changed
        path = runtime_dir("reports") / f"research_costs_{stamp}.json"
        path.write_text(json.dumps({"label": "BACKTEST", "research": True, "costs": {
            "fee_entry": fee_entry, "fee_exit": fee_exit, "half_spreads": hs}, "result": res}, indent=1))
        return {"label": "BACKTEST (research: strategy book unchanged)", "full_result": str(path),
                "costs": {"fee_entry": fee_entry, "fee_exit": fee_exit, "half_spreads": hs},
                "passes": sum(r["status"] == "PASS" for r in res["results"]), "table": table}
    book = {**(db.get_state("strategy_book", {}) or {}), **evidence.strategy_book(res)}  # keeps Lane B's entry
    db.set_state("strategy_book", book)
    path = runtime_dir("reports") / f"evidence_laneA_{stamp}.json"
    path.write_text(json.dumps(res, indent=1))
    return {"label": "BACKTEST", "book": book, "full_result": str(path), "table": table}


def h_replay(a):
    from . import replay
    return replay.run(a.data, a.frm, a.to)


def h_report(a):
    from . import reports
    if a.kind == "check":
        text = open(a.text_file, encoding="utf-8").read()
        rep = {"morning": reports.morning, "close": reports.close, "weekly": reports.weekly,
               "scorecards": reports.scorecards}[a.against]()
        return reports.check_numbers(text, rep)
    if a.kind == "case":
        return reports.case_report(a.id)
    return {"morning": reports.morning, "close": reports.close, "weekly": reports.weekly,
            "scorecards": reports.scorecards, "risk": reports.risk_sheet}[a.kind]()


def h_audit(a):
    from . import audit
    if a.kind == "secrets":
        return audit.secrets_scan(a.root)
    if a.kind == "votes":
        return audit.votes(a.posts)
    return {"daily": audit.daily, "weekly": audit.weekly, "reconcile": audit.reconcile}[a.kind]()


def h_integrity(a):
    from . import integrity
    if a.action == "record":
        _need(a.actor, "integrity record")
        return integrity.record(a.actor)
    return integrity.check()


def h_limits(a):
    return {"limits": limits.snapshot(), "note": "limits live in the database; only the owner's Telegram LIMIT "
                                                 "command changes them. Editing config/desk.yaml changes nothing."}


def h_rules(a):
    from . import learning
    if a.action == "list":
        return [dict(r) for r in db.q("SELECT * FROM rules ORDER BY id")]
    return {"ok": True, "rule": learning.propose_rule(a.actor, a.text, a.because, a.test, a.from_trade)}


def h_graveyard(a):
    from . import learning
    return {"ok": True, "until": learning.graveyard(a.setup, a.reason, a.actor, a.days)}


def h_blacklist(a):
    from . import learning
    learning.blacklist(a.kind, a.value, a.reason, a.actor)
    return {"ok": True}


def h_usage(a):
    from . import counsel, webhooks
    return {"bot_runs_today": webhooks.runs_today(), "bot_run_cap": limits.get("bots.run_cap_per_day"),
            "counsel_usd_today": round(counsel.spent_today(), 4), "counsel_cap": limits.get("counsel.daily_usd_cap")}


def h_doctor(a):
    from . import ops
    return ops.doctor(fix=a.fix)


def h_up(a):
    from . import ops
    return ops.up()


def h_down(a):
    from . import ops
    return ops.down()


def h_tick(a):
    from . import ops
    return ops.tick()


def h_selftest(a):
    from . import selftest
    return selftest.run()


def h_bot(a):
    from . import webhooks
    webhooks.set_online(a.seat.upper())
    return {"ok": True, "seat": a.seat.upper(), "note": "seat marked online; webhooks resume"}


# ------------------------------------------------------------------ parser

def build() -> argparse.ArgumentParser:
    P = argparse.ArgumentParser(prog="desk", description="meme-desk Engine CLI (paper only)")
    P.add_argument("--as", dest="actor", required=True, help="your seat, e.g. --as PARANOID")
    sp = P.add_subparsers(dest="cmd", required=True)

    def cmd(name, fn, key=None):
        p = sp.add_parser(name)
        p.set_defaults(func=fn, key=key or name)
        return p

    cmd("now", h_now)
    cmd("status", h_status)
    p = cmd("case", h_case)
    p.add_argument("action", choices=["list", "show"])
    p.add_argument("id", nargs="?")
    p.add_argument("--open", action="store_true")
    p = cmd("pitch", h_pitch)
    p.add_argument("id")
    p.add_argument("--narrative", required=True)
    p.add_argument("--stage", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--source", action="append")
    p = cmd("vote", h_vote)
    p.add_argument("id")
    p.add_argument("--vote", required=True, choices=["YES", "NO"])
    p.add_argument("--confidence", type=float, required=True, help="probability T1 hits before the stop")
    p.add_argument("--reason", required=True)
    p.add_argument("--risk", help="the strongest risk you weighed (required for YES)")
    p.add_argument("--source", action="append", help="required for a NO from INSPECTOR/PARANOID")
    p.add_argument("--post", required=True, help="the exact text you post in COURT")
    p = cmd("judge", h_judge)
    p.add_argument("id")
    p.add_argument("decision", choices=["approve", "reject"])
    p.add_argument("--reason", required=True)
    p.add_argument("--confirmed", default="", help="comma list of seats whose YES matches their COURT post")
    p = cmd("ticket", h_ticket)
    p.add_argument("action", choices=["list", "show", "shrink", "block"])
    p.add_argument("id", nargs="?")
    p.add_argument("--qty", type=float)
    p.add_argument("--reason", default="")
    p = cmd("position", h_position)
    p.add_argument("action", choices=["list", "show"])
    p.add_argument("id", nargs="?")
    for name, fn in (("exit", h_exit), ("partial", h_partial), ("tighten", h_tighten)):
        p = cmd(name, fn)
        p.add_argument("id")
        p.add_argument("--reason", required=True)
        p.add_argument("--source", required=True)
        if name == "partial":
            p.add_argument("--fraction", type=float, required=True)
        if name == "tighten":
            p.add_argument("--stop", type=float, required=True)
    p = cmd("narrative", h_narrative, "narrative move")
    p.add_argument("move", choices=["move"])
    p.add_argument("id")
    p.add_argument("--to", required=True)
    p.add_argument("--reason", required=True)
    p = cmd("halt", h_halt)
    p.add_argument("--lane", required=True, choices=["A", "B", "DESK", "a", "b", "desk"])
    p.add_argument("--reason", required=True)
    p = cmd("stop", h_stop)
    p.add_argument("--reason", required=True)
    p = cmd("intel", h_intel)
    p.add_argument("add", choices=["add"])
    p.add_argument("kind", choices=["wallet", "call", "catalyst", "note"])
    p.add_argument("--json", required=True)
    p = cmd("evidence", h_evidence)
    p.add_argument("--setup")
    p = cmd("backtest", h_backtest)
    p.add_argument("--data", required=True)
    p.add_argument("--symbols")
    p.add_argument("--spreads", help="JSON file {symbol: half-spread fraction} measured on the venue being tested")
    p.add_argument("--fee-entry", dest="fee_entry", type=float, help="maker fee fraction (resting limit entry)")
    p.add_argument("--fee-exit", dest="fee_exit", type=float, help="taker fee fraction (stops, targets, exits)")
    p.add_argument("--timeframes", default="1,4", help="bar sizes in hours: 1, 4 or 1,4")
    p.add_argument("--research", action="store_true", help="venue/cost experiment: never changes the strategy book")
    p = cmd("replay", h_replay)
    p.add_argument("--data", required=True)
    p.add_argument("--from", dest="frm", required=True)
    p.add_argument("--to", required=True)
    p = cmd("report", h_report)
    p.add_argument("kind", choices=["morning", "close", "weekly", "case", "scorecards", "risk", "check"])
    p.add_argument("id", nargs="?")
    p.add_argument("--text-file")
    p.add_argument("--against", default="morning")
    p = cmd("audit", h_audit)
    p.add_argument("kind", choices=["daily", "weekly", "secrets", "votes", "reconcile"])
    p.add_argument("--root")
    p.add_argument("--posts")
    p = cmd("integrity", h_integrity)
    p.add_argument("action", nargs="?", choices=["check", "record"], default="check")
    p = cmd("limits", h_limits, "limits show")
    p.add_argument("show", choices=["show"])
    p = cmd("rules", h_rules)
    p.add_argument("action", choices=["propose", "list"])
    p.add_argument("--text")
    p.add_argument("--because")
    p.add_argument("--test")
    p.add_argument("--from-trade", dest="from_trade", default="-")
    p = cmd("graveyard", h_graveyard, "graveyard add")
    p.add_argument("add", choices=["add"])
    p.add_argument("--setup", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--days", type=float)
    p = cmd("blacklist", h_blacklist, "blacklist add")
    p.add_argument("add", choices=["add"])
    p.add_argument("--kind", required=True, choices=["deployer", "wallet", "pattern", "token"])
    p.add_argument("--value", required=True)
    p.add_argument("--reason", required=True)
    cmd("usage", h_usage)
    p = cmd("doctor", h_doctor)
    p.add_argument("--fix", action="store_true")
    cmd("up", h_up)
    cmd("down", h_down)
    cmd("tick", h_tick)
    cmd("selftest", h_selftest)
    p = cmd("bot", h_bot, "bot online")
    p.add_argument("online", choices=["online"])
    p.add_argument("seat")
    return P


def command_key(a) -> str:
    k = a.key
    if a.cmd in ("case", "ticket", "position", "rules", "audit"):
        k = f"{a.cmd} {a.action if hasattr(a, 'action') else a.kind}"
    if a.cmd == "audit":
        k = f"audit {a.kind}"
    if a.cmd == "intel":
        k = f"intel add {a.kind}"
    if a.cmd == "report":
        k = f"report {a.kind}"
    if a.cmd == "integrity":
        k = "integrity record" if a.action == "record" else "integrity"
    return k


def main(argv=None) -> int:
    P = build()
    try:
        a = P.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 2)
    a.actor = a.actor.upper()
    key = command_key(a)
    try:
        if a.actor in permissions.PRIVILEGED:
            raise permissions.PermissionDenied(f"{a.actor} is not a seat: the Engine and the owner never use the CLI")
        _need(a.actor, key)
        res = a.func(a)
        _log(a.actor, key, a, True, res)
        return _out(res, True)
    except Exception as e:
        err = {"ok": False, "error": f"{type(e).__name__}: {e}", "command": key, "actor": a.actor}
        _log(a.actor, key, a, False, err)
        return _out(err, False)


if __name__ == "__main__":
    sys.exit(main())
