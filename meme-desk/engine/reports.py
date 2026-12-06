"""Reports. Every number comes from the database; SCRIBE turns this JSON into prose and may add no number that is
not in it (`check_numbers`). Every report is labelled; PAPER and LIVE never share a total (there is no LIVE here).
"""
from __future__ import annotations

import datetime as dt
import json
import re

from . import db, halts, limits, paper, risk, webhooks
from .config import cfg
from .util import central, iso, now, parse_ts


def _since(hours: float) -> str:
    return iso(now() - dt.timedelta(hours=hours))


def funnel(hours: float) -> dict:
    s = _since(hours)
    seen = db.one("SELECT COUNT(*) n FROM candidates WHERE ts>=?", (s,))["n"]
    gated = db.one("SELECT COUNT(DISTINCT candidate_id) n FROM gate_results WHERE stage='gates' AND passed=0 AND ts>=?",
                   (s,))["n"]
    late = db.one("SELECT COUNT(DISTINCT candidate_id) n FROM gate_results WHERE stage='gates' AND gate='late' AND "
                  "passed=0 AND ts>=?", (s,))["n"]
    vetoed = db.one("SELECT COUNT(DISTINCT case_id) n FROM case_status WHERE status='REJECTED' AND ts>=?", (s,))["n"]
    courts = db.one("SELECT COUNT(*) n FROM cases WHERE kind='REAL' AND opened_at>=?", (s,))["n"]
    practice = db.one("SELECT COUNT(*) n FROM cases WHERE kind='PRACTICE' AND opened_at>=?", (s,))["n"]
    traded = db.one("SELECT COUNT(*) n FROM positions WHERE label='PAPER' AND ts>=?", (s,))["n"]
    shadow = db.one("SELECT COUNT(*) n FROM shadow WHERE kind='SHADOW_TRADE' AND ts>=?", (s,))["n"]
    return {"seen": seen, "gated": gated, "late": late, "vetoed": vetoed, "courts": courts, "practice": practice,
            "traded": traded, "shadow": shadow}


def closed_since(hours: float) -> list[dict]:
    s = _since(hours)
    return [r for r in paper.closed_results(500) if r["closed_at"] >= s]


def lane_pnl(lane: str) -> tuple[float, float]:
    eq = paper.lane_equity(lane)
    b = paper.bankroll(lane)
    return eq - b, (eq / b - 1) * 100


def _usd(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):.2f}"


def telegram_line() -> str:
    from . import RELEASE, integrity
    d = central(now()).strftime("%Y-%m-%d")
    f = funnel(24)
    tr = closed_since(24)
    wins = sum(1 for t in tr if t["r"] > 0)
    a, ap = lane_pnl("A")
    b, bp = lane_pnl("B")
    ra, rb = db.get_state("regime:A") or "?", db.get_state("regime:B") or "?"
    runs = webhooks.runs_today()
    cap = int(limits.get("bots.run_cap_per_day"))
    status = "HALTED" if halts.active() else "OK"
    line = (f"{d} | PAPER | {RELEASE} {integrity.current_code_hash()} | regime A {ra} B {rb} | "
            f"A {_usd(a)} ({ap:+.2f}%) | B {_usd(b)} ({bp:+.2f}%) | trades {len(tr)} win {wins}/{len(tr)} | "
            f"seen {f['seen']} gated {f['gated']} late {f['late']} vetoed {f['vetoed']} | courts {f['courts']} | "
            f"Bot runs {runs}/{cap} | risk left ${risk.risk_left_usd():.2f} | {status}")
    if db.get_state("run_mode") == "tick":
        age = db.state_age_seconds("hb:engine")
        line += f" | tick mode: last tick {age / 60:.0f} min ago" if age is not None else " | tick mode: no tick yet"
    return line


def _numbers(obj, out=None) -> list:
    out = [] if out is None else out
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        out.append(obj)
    elif isinstance(obj, str):
        out += [float(x) for x in re.findall(r"[-+]?\d+(?:\.\d+)?", obj.replace(",", ""))]
    elif isinstance(obj, dict):
        for v in obj.values():
            _numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _numbers(v, out)
    return out


def check_numbers(text: str, report: dict) -> dict:
    """SCRIBE rule: any number in the text that is not in the report input is rejected."""
    allowed = _numbers(report)
    found = re.findall(r"[-+]?\$?\d[\d,]*(?:\.\d+)?%?", text)
    bad = []
    for tok in found:
        v = float(tok.replace("$", "").replace("%", "").replace(",", "").replace("+", ""))
        if not any(abs(abs(v) - abs(a)) <= max(0.005, 0.0051 * abs(a)) for a in allowed):
            bad.append(tok)
    return {"ok": not bad, "unsupported_numbers": sorted(set(bad))}


def open_book() -> list[dict]:
    out = []
    for lane in ("A", "B"):
        for pid in paper.open_positions(lane):
            p = paper.position(pid)
            out.append({k: p[k] for k in ("id", "lane", "symbol", "setup", "qty", "entry", "current_stop", "t1",
                                          "t2", "time_stop_at", "mark", "pnl_usd", "narratives")})
    return out


def kills(hours: float) -> list[dict]:
    s = _since(hours)
    rows = db.q("SELECT gr.candidate_id, gr.gate, gr.reason, c.symbol, c.lane FROM gate_results gr JOIN candidates c "
                "ON c.id=gr.candidate_id WHERE gr.stage='gates' AND gr.passed=0 AND gr.ts>=? ORDER BY gr.id DESC "
                "LIMIT 50", (s,))
    reasons: dict[str, int] = {}
    for r in rows:
        reasons[r["gate"]] = reasons.get(r["gate"], 0) + 1
    vetoes = [dict(r) for r in db.q("SELECT case_id, reason, ts FROM case_status WHERE status='REJECTED' AND ts>=? "
                                    "ORDER BY id DESC LIMIT 20", (s,))]
    return [{"gate_failures_by_gate": reasons}, {"court_rejections": vetoes}]


def morning() -> dict:
    line = telegram_line()
    rep = {"kind": "morning", "generated_at": iso(now()), "label": "PAPER", "text": line,
           "numbers": {"funnel_24h": funnel(24), "lane_A_equity": round(paper.lane_equity("A"), 2),
                       "lane_B_equity": round(paper.lane_equity("B"), 2), "open_risk": round(risk.open_risk_usd(), 2),
                       "risk_left": round(risk.risk_left_usd(), 2), "bot_runs_today": webhooks.runs_today()},
           "open_positions": open_book(), "halts": halts.active(), "kills_24h": kills(24),
           "court_24h": [c for c in _cases(24)], "watch": list((db.get_state("watch:A", {}) or {}).values())[:3]}
    return rep


def _cases(hours):
    from . import court
    s = _since(hours)
    return [{"id": r["id"], "lane": r["lane"], "kind": r["kind"], "status": court.status(r["id"])}
            for r in db.q("SELECT id, lane, kind FROM cases WHERE opened_at>=? ORDER BY opened_at", (s,))]


def close() -> dict:
    tr = closed_since(24)
    return {"kind": "close", "generated_at": iso(now()), "label": "PAPER", "text": telegram_line(),
            "numbers": {"closed_trades": len(tr), "r_values": [round(t["r"], 3) for t in tr],
                        "pnl_usd": round(sum(t["pnl"] for t in tr), 2), "funnel_24h": funnel(24),
                        "equity_A": round(paper.lane_equity("A"), 2), "equity_B": round(paper.lane_equity("B"), 2)},
            "open_positions": open_book(), "halts": halts.active(), "kills_24h": kills(24)}


def _hold_return(symbol: str, days: int) -> float | None:
    from . import feeds
    bars = feeds.cached_bars(symbol)
    cut = iso(now() - dt.timedelta(days=days))
    seg = [b["c"] for b in bars if b["t"] >= cut]
    return (seg[-1] / seg[0] - 1) * 100 if len(seg) > 2 else None


def grade_shadow(sh: dict) -> str:
    """Did a vetoed/expired/practice case's plan reach T1 before its stop? Uses bars after the case (no hindsight
    inside a bar: if both touch, the stop counts first)."""
    from . import feeds
    if sh["lane"] == "A":
        bars = [b for b in feeds.cached_bars(sh["symbol"]) if b["t"] > sh["ts"]]
        for b in bars:
            if b["l"] <= sh["stop"]:
                return "STOP"
            if b["h"] >= sh["t1"]:
                return "T1"
        return "OPEN"
    marks = db.q("SELECT price FROM shadow_marks WHERE shadow_id=? ORDER BY id", (sh["id"],))
    for m in marks:
        if m["price"] is None:
            return "STOP"
        if m["price"] <= sh["stop"]:
            return "STOP"
        if m["price"] >= sh["t1"]:
            return "T1"
    return "OPEN"


def scorecards(days: int = 7) -> dict:
    s = iso(now() - dt.timedelta(days=days))
    out = {}
    outcomes = {}
    for sh in db.q("SELECT * FROM shadow WHERE kind IN ('VETOED','EXPIRED','PRACTICE') AND ts>=?", (s,)):
        cid = json.loads(sh["data"]).get("case_id")
        if cid and sh["t1"] is not None:
            outcomes[cid] = grade_shadow(dict(sh))
    for seat in ("INSPECTOR", "PARANOID", "QUANT", "RISK"):
        vs = db.q("SELECT * FROM votes WHERE seat=? AND ts>=?", (seat, s))
        n = len(vs)
        nos = [v for v in vs if v["vote"] == "NO"]
        late = [v for v in vs if v["filed_by"] == "SILENCE"]
        brier = [(v["confidence"] - (1.0 if outcomes.get(v["case_id"]) == "T1" else 0.0)) ** 2
                 for v in vs if outcomes.get(v["case_id"]) in ("T1", "STOP")]
        vetoed_wins = sum(1 for v in nos if outcomes.get(v["case_id"]) == "T1")
        recent = db.q("SELECT vote FROM votes WHERE seat=? AND filed_by='BOT' ORDER BY id DESC LIMIT 10", (seat,))
        rubber = len(recent) >= 10 and sum(1 for v in recent if v["vote"] == "YES") >= 9
        out[seat] = {"votes": n, "no_rate": round(len(nos) / n, 3) if n else None, "deadline_misses": len(late),
                     "brier": round(sum(brier) / len(brier), 3) if brier else None,
                     "vetoed_that_would_have_won": vetoed_wins, "rubber_stamping": rubber}
    return {"kind": "scorecards", "generated_at": iso(now()), "label": "PAPER", "numbers": out,
            "text": f"Seat scorecards, last {days} days (graded on SHADOW outcomes)",
            "median_webhook_to_vote_min": webhooks.median_webhook_to_vote_minutes(days)}


def entry_slippage_pct(hours: float) -> float | None:
    """Paper fills vs the order's own limit/quote: mean of (fill / limit - 1) for entries (PAPER)."""
    rows = db.q("SELECT f.price, o.limit_price FROM fills f JOIN orders o ON o.id=f.order_id "
                "WHERE o.purpose='ENTRY' AND f.label='PAPER' AND f.ts>=? AND o.limit_price>0", (_since(hours),))
    vals = [(r["price"] / r["limit_price"] - 1) * 100 for r in rows]
    return round(sum(vals) / len(vals), 3) if vals else None


def ladder() -> dict:
    """This build stops at PAPER. Reports whether the PAPER -> MICRO bar is met (MICRO needs the separate live
    bridge on the owner's machine)."""
    first = db.one("SELECT MIN(ts) t FROM positions WHERE label='PAPER'")["t"]
    days = (now() - parse_ts(first)).days if first else 0
    res = paper.closed_results(10_000)
    rs = [r["r"] for r in res]
    g, l_ = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    pf = g / l_ if l_ else None
    breaches = db.one("SELECT COUNT(*) n FROM incidents WHERE kind='rule_breach'")["n"]
    slip = entry_slippage_pct(24 * 3650)
    why = []
    if days < 30:
        why.append(f"{days} paper days < 30")
    if len(rs) < 30:
        why.append(f"{len(rs)} paper trades < 30")
    if pf is None or pf <= 1.3:
        why.append(f"PF {pf if pf is None else round(pf, 2)} <= 1.3")
    if breaches:
        why.append(f"{breaches} rule breach(es): rules followed < 100%")
    if slip is not None and abs(slip) > 1.0:
        why.append(f"paper fills {slip}% from quotes (> 1%)")
    return {"step": "PAPER", "decision": "stay" if why else "eligible for MICRO (needs the separate LIVE BRIDGE)",
            "because": "; ".join(why) or "all PAPER-step conditions met"}


def setup_verdicts() -> dict:
    out = {}
    for k, v in (db.get_state("strategy_book", {}) or {}).items():
        rows = [r for r in paper.closed_results(10_000) if r["setup"] == k]
        if v.get("status") == "PASS":
            out[k] = "keep" if not rows or sum(r["r"] for r in rows) >= 0 else "test next: paper below backtest"
        else:
            out[k] = "kill (exam REJECT)" if v.get("lane") != "B" else f"test next: {v.get('n', 0)}/30 shadow trades"
    return out


def one_decision(funnel_week: dict, verdicts: dict) -> str:
    owner_halts = [h for h in halts.active() if h["lift_rule"] in ("owner_ok", "owner_resume")]
    if owner_halts:
        return f"Lift '{owner_halts[0]['reason'][:60]}'? Reply OK (soft) or RESUME (hard) on Telegram, or keep it."
    if not any(v.startswith("keep") for v in verdicts.values()):
        return ("No setup passes its exam. Approve QUANT testing a cheaper venue (Kraken/Coinbase) for Lane A, "
                "or keep waiting?")
    return "Nothing to decide this week."


def weekly() -> dict:
    from . import RELEASE
    tr = closed_since(24 * 7)
    rs = [t["r"] for t in tr]
    g = sum(r for r in rs if r > 0)
    l_ = -sum(r for r in rs if r < 0)
    marks = db.q("SELECT ts, SUM(equity) eq FROM equity_marks WHERE ts>=? GROUP BY ts ORDER BY ts",
                 (_since(24 * 7),))
    peak, dd = None, 0.0
    for m in marks:
        peak = m["eq"] if peak is None else max(peak, m["eq"])
        dd = max(dd, (peak - m["eq"]) / peak if peak else 0)
    f = funnel(24 * 7)
    sc = scorecards(7)
    a_syms = cfg()["lanes"]["A"]["symbols"]
    holds = [x for x in (_hold_return(s, 7) for s in a_syms) if x is not None]
    vetoed_win = sum(v["vetoed_that_would_have_won"] for v in sc["numbers"].values())
    book = db.get_state("strategy_book", {}) or {}
    verdicts = setup_verdicts()
    by_setup: dict[str, list[float]] = {}
    for t in tr:
        by_setup.setdefault(t["setup"], []).append(t["r"])
    ranked = sorted(by_setup.items(), key=lambda kv: sum(kv[1]))
    lad = ladder()
    decision = one_decision(f, verdicts)
    start, end = central(now() - dt.timedelta(days=7)).strftime("%Y-%m-%d"), central(now()).strftime("%Y-%m-%d")
    nums = {"week": [start, end], "funnel": f, "pnl_usd": round(sum(t["pnl"] for t in tr), 2),
            "pnl_pct": round(sum(t["pnl"] for t in tr) / (paper.bankroll("A") + paper.bankroll("B")) * 100, 3),
            "max_dd_pct": round(dd * 100, 3), "pf": round(g / l_, 3) if l_ else None,
            "win_pct": round(100 * sum(1 for r in rs if r > 0) / len(rs), 1) if rs else None,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None, "worst_r": round(min(rs), 3) if rs else None,
            "hold_sol_pct": _hold_return("SOL/USD", 7),
            "hold_laneA_equal_weight_pct": round(sum(holds) / len(holds), 3) if holds else None,
            "killed_would_have_won": vetoed_win, "entry_slippage_pct": entry_slippage_pct(24 * 7),
            "bot_runs_week": db.one("SELECT COUNT(*) n FROM webhook_calls WHERE ok=1 AND ts>=?",
                                    (_since(24 * 7),))["n"],
            "median_webhook_to_vote_min": sc["median_webhook_to_vote_min"],
            "rules_added": db.one("SELECT COUNT(*) n FROM rules WHERE ts>=?", (_since(24 * 7),))["n"],
            "rules_removed": 0,
            "best_setup": ranked[-1][0] if ranked else None, "worst_setup": ranked[0][0] if ranked else None,
            "setups": {k: {kk: v.get(kk) for kk in ("status", "label", "n", "ev_2x", "oos_pf", "mae_med", "mfe_med")}
                       for k, v in book.items()},
            "verdicts": verdicts, "ladder": lad}
    brier = ", ".join(f"{k} {v['brier']}" for k, v in sc["numbers"].items())
    maemfe = ", ".join(f"{k} {v.get('mae_med')}/{v.get('mfe_med')}" for k, v in book.items()
                       if v.get("mae_med") is not None)
    text = (f"WEEK {start}..{end} | MODE PAPER | release {RELEASE}\n"
            f"Seen {f['seen']} -> gated out {f['gated']} -> late {f['late']} -> vetoed {f['vetoed']} -> traded "
            f"{f['traded']} | shadow {f['shadow']} | practice {f['practice']}\n"
            f"P&L ${nums['pnl_usd']} ({nums['pnl_pct']}%) | max DD {nums['max_dd_pct']}% | PF {nums['pf']} | "
            f"win {nums['win_pct']}% | avg R {nums['avg_r']} | worst trade {nums['worst_r']}R\n"
            f"Baseline, same week: holding SOL {nums['hold_sol_pct']}%, holding Lane A's coins equal-weight "
            f"{nums['hold_laneA_equal_weight_pct']}%\n"
            f"Killed trades that would have won: {vetoed_win} | paper vs real-quote slippage "
            f"{nums['entry_slippage_pct']}%\n"
            f"Seat scorecards (Brier): {brier} | MAE/MFE per setup (R, BACKTEST): {maemfe or 'n/a'} | Bot runs used "
            f"{nums['bot_runs_week']} | median webhook-to-vote {nums['median_webhook_to_vote_min']} min\n"
            f"Best setup {nums['best_setup']} / worst setup {nums['worst_setup']} | per setup: "
            f"{'; '.join(f'{k}: {v}' for k, v in verdicts.items())} | rules added {nums['rules_added']} removed 0\n"
            f"Ladder: {lad['decision']} because {lad['because']}\n"
            f"One decision for me: {decision}\n"
            f"Most weeks the honest answer is \"nothing worth trading\". That means the filters work.")
    text = text.replace("None", "n/a")
    return {"kind": "weekly", "generated_at": iso(now()), "label": "PAPER", "numbers": nums, "text": text,
            "scorecards": sc["numbers"], "median_webhook_to_vote_min": sc["median_webhook_to_vote_min"]}


def case_report(case_id: str) -> dict:
    from . import court
    c = court.get_case(case_id)
    return {"kind": "case", "generated_at": iso(now()), "label": "PAPER", "text": f"case {case_id}",
            "numbers": {k: c.get(k) for k in ("score", "evidence", "proposed_qty", "open_risk_after", "stop",
                                              "breakout", "targets")}, "case": c}


def _counsel_spent() -> float:
    from . import counsel
    return counsel.spent_today()


def risk_sheet() -> dict:
    nar = {}
    for lane in ("A", "B"):
        for pid in paper.open_positions(lane):
            for n in paper.narratives(pid):
                nar[n] = nar.get(n, 0) + 1
    return {"kind": "risk_sheet", "generated_at": iso(now()), "label": "PAPER", "text": "risk sheet",
            "numbers": {"desk_equity": round(paper.desk_equity(), 2), "open_risk": round(risk.open_risk_usd(), 2),
                        "risk_left": round(risk.risk_left_usd(), 2), "open_positions": len(open_book()),
                        "narratives_held": nar, "regime_A": db.get_state("regime:A"),
                        "regime_B": db.get_state("regime:B"), "halts": [h["reason"] for h in halts.active()],
                        "bot_runs_today": webhooks.runs_today(),
                        "counsel_spent_today": round(_counsel_spent(), 4),
                        "limits": limits.snapshot()}}

