"""Lane A pipeline: SCAN -> GATES -> SCORE -> WATCH -> COURT -> TRIGGER -> FILL (-> MANAGE in exits.py).

Each stage writes one record and reads only the one before it: candidates -> gate_results(stage=gates) ->
gate_results(stage=score) -> state watch entry -> cases -> tickets -> orders/fills. Nothing skips a stage.
Bots are woken only for survivors (court), never on a timer to look for work.
"""
from __future__ import annotations

import datetime as dt
import hashlib

from . import court, db, feeds, gates, journal, limits, regime, risk, scoring
from .config import cfg, lane_cfg
from .signals import SETUPS, SIGNAL_FN
from .util import iso, now, parse_ts


class LaneAData:
    """Live market data. `desk replay` and the simulations swap in a recorded provider."""

    def bars(self, symbol: str) -> list[dict]:
        """Incremental: after the first 45-day load, fetch only the last few bars (Alpaca's data limits are shared
        with the owner's trend bot on the same login: stay far under them)."""
        cached = feeds.cached_bars(symbol)
        fresh_enough = cached and len(cached) > 200 and parse_ts(cached[-1]["t"]) > now() - dt.timedelta(days=2)
        if fresh_enough:
            new = feeds.alpaca_bars(symbol, cached[-3]["t"])  # re-fetch the last bars: one may have been forming
            merged = {b["t"]: b for b in cached}
            merged.update({b["t"]: b for b in new})
            bars = sorted(merged.values(), key=lambda b: b["t"])[-1200:]
        else:
            bars = feeds.alpaca_bars(symbol, iso(now() - dt.timedelta(days=45)))
        return feeds.closed_only(bars, lane_cfg("A")["bar_minutes"])

    def quotes(self, symbols):
        return feeds.alpaca_quotes(symbols)

    def last_minute_close(self, symbol):
        start = iso(now() - dt.timedelta(minutes=15))
        b = feeds.alpaca_bars(symbol, start, timeframe="1Min")
        return (b[-1]["c"], b[-1]["t"]) if b else (None, None)

    def depth(self, symbol):
        book = feeds.alpaca_orderbook(symbol)
        return feeds.depth_within(book, 0.01), (book or {}).get("fetched_at")


DATA = LaneAData()


TIMEFRAMES = (1, 4)  # hours. A 4-hour setup is a separate setup with its own exam and its own book entry.


def setup_key(name: str, tf: int) -> str:
    return name if tf == 1 else f"{name}_{tf}h"


def split_key(key: str) -> tuple[str, int]:
    for tf in TIMEFRAMES:
        if tf > 1 and key.endswith(f"_{tf}h"):
            return key[: -len(f"_{tf}h")], tf
    return key, 1


def tf_bars(hourly: list[dict], tf: int) -> list[dict]:
    from .evidence import to_hours
    return to_hours(hourly, tf)


def params_for(name: str, tf: int) -> dict:
    """Live params = the ones the latest walk-forward window picked (falls back to the setup default)."""
    return (book().get(setup_key(name, tf)) or {}).get("params") or SETUPS[name].default


def book() -> dict:
    return db.get_state("strategy_book", {}) or {}


def catalysts() -> list[dict]:
    import json
    out = []
    for r in db.q("SELECT data FROM intel WHERE kind='catalyst' ORDER BY id DESC LIMIT 500"):
        out.append(json.loads(r["data"]))
    return out


def first_mention_price(symbol: str):
    import json
    r = db.one("SELECT data FROM intel WHERE kind='call' AND json_extract(data,'$.token')=? ORDER BY id LIMIT 1",
               (symbol,))
    return json.loads(r["data"]).get("onchain_price") if r else None


def _cand_id(symbol, setup, t):
    return "CAND-A-" + hashlib.sha256(f"{symbol}|{setup}|{t}".encode()).hexdigest()[:14]


def snapshot(symbol: str, setup: str, bars: list[dict], reg: dict, quote: dict | None, tf: int = 1) -> dict:
    mclose, mt = DATA.last_minute_close(symbol)
    mid = (quote["bid"] + quote["ask"]) / 2 if quote else None
    depth, depth_at = DATA.depth(symbol)
    sym_catalysts = [c for c in catalysts() if c.get("symbol") in (None, "", symbol.split("/")[0], symbol)]
    return {"symbol": symbol, "setup": setup, "pattern": f"{setup}:{symbol}", "bars": bars,
            "bar_minutes": lane_cfg("A")["bar_minutes"] * tf, "bars_fetched_at": iso(now()),
            "prices": {"alpaca_quote_mid": mid, "alpaca_1min_close": mclose}, "prices_at": iso(now()),
            "price": mid, "first_mention_price": first_mention_price(symbol), "regime": reg,
            "catalysts": sym_catalysts, "liquidity_usd": depth, "liquidity_source": "alpaca orderbook +-1%",
            "liquidity_at": depth_at, "stop_at_structure": True}


def evidence_gate(setup: str) -> dict:
    b = book().get(setup)
    if not b:
        return gates.g("evidence", False, "no evidence on file for this setup", "strategy_book", None)
    ok = b["status"] == "PASS" and b["ev_2x"] >= limits.get("desk.min_ev_r")
    return gates.g("evidence", ok, f"{b['status']}: n={b['n']} EV {b['ev_2x']}R at 2x, OOS PF {b['oos_pf']}"
                                   f"{'' if ok else ' -> No evidence, no trade'}", "strategy_book (BACKTEST)", None)


def regime_now(symbol_bars: list[dict]) -> dict:
    r = regime.classify([b["t"] for b in symbol_bars], [b["c"] for b in symbol_bars])
    r.update(symbol=lane_cfg("A")["regime_symbol"], fetched_at=iso(now()))
    return r


def scan() -> dict:
    """One Lane A scan on closed candles. Returns a funnel summary for this pass."""
    c = lane_cfg("A")
    syms = c["symbols"]
    funnel = {"seen": 0, "gated": 0, "late": 0, "watch": 0, "cases": 0, "triggers": 0, "errors": []}
    try:
        btc = DATA.bars(c["regime_symbol"])
        feeds.cache_bars(c["regime_symbol"], btc)
        allbars = {}
        for s in syms:
            allbars[s] = DATA.bars(s)
            feeds.cache_bars(s, allbars[s])
        quotes = DATA.quotes(syms)
    except Exception as e:
        _source_failed("A", f"{type(e).__name__}: {e}")
        funnel["errors"].append(str(e))
        return funnel
    db.del_state("source_fail:A")
    newest = max((parse_ts(b[-1]["t"]) for b in allbars.values() if b), default=None)
    if newest and (now() - newest).total_seconds() <= (limits.get("A.fresh_bars") + 1) * c["bar_minutes"] * 60:
        db.set_state("data_ok:A", iso(now()))
    warm = len(btc) >= regime.MIN_BARS + 24 and all(len(b) >= 200 for b in allbars.values())
    db.set_state("warm:A", warm)
    reg = regime_now(btc)
    db.set_state("regime:A", reg.get("regime"))
    for s in syms:
        for tf in TIMEFRAMES:
            bars = tf_bars(allbars[s], tf)
            if len(bars) < 130:
                continue
            i = len(bars) - 1
            for name, setup in SETUPS.items():
                key = setup_key(name, tf)
                lvl = SIGNAL_FN[name](bars, i, params_for(name, tf))
                if lvl is None:
                    continue
                cid = _cand_id(s, key, bars[i]["t"])
                if db.one("SELECT 1 FROM candidates WHERE id=?", (cid,)):
                    continue  # same symbol + same signal = one candidate, ever
                funnel["seen"] += 1
                db.insert("candidates", {"id": cid, "lane": "A", "symbol": s, "setup": key,
                                         "setup_version": setup.version, "ts": iso(now()),
                                         "data": {"level": lvl, "signal_t": bars[i]["t"], "timeframe_hours": tf,
                                                  "params": params_for(name, tf), "regime": reg.get("regime")}})
                res = _gate_and_score(cid, s, key, setup.version, lvl, bars, reg, quotes.get(s), i, tf)
                for k in ("gated", "late", "watch", "cases"):
                    funnel[k] += res.get(k, 0)
    funnel["triggers"] = check_watch(allbars, reg, quotes)
    return funnel


def _source_failed(lane: str, why: str) -> None:
    """A failing source gets one retry (net.py); then its lane halts and alerts. Nothing retries forever."""
    from . import halts
    halts.add("SOFT", lane, f"data source failed: {why[:120]}", "data_fresh", "ENGINE", key=f"stale:{lane}")


def _plan(bars, i, lvl):
    tol = cfg()["desk"]["retest_tolerance"]
    stop = min(min(b["l"] for b in bars[max(0, i - 3):i + 1]) * 0.998, lvl * (1 - tol) * 0.999)
    entry = lvl * 1.005
    r = entry - stop
    return {"entry_zone": [lvl, lvl * 1.01], "stop": stop, "t1": entry + cfg()["desk"]["t1_r"] * r,
            "t2": entry + cfg()["desk"]["t2_r"] * r, "invalidation": lvl * 0.99, "entry": entry}


def _gate_and_score(cid, s, name, version, lvl, bars, reg, quote, i, tf=1) -> dict:
    out = {}
    snap = snapshot(s, name, bars, reg, quote, tf)
    res = gates.lane_a_gates(snap) + [evidence_gate(name)]
    plan = _plan(bars, i, lvl)
    qty, notes = risk.size("A", plan["entry"], plan["stop"], snap["liquidity_usd"], reg.get("regime") or "")
    res.append(gates.gate_size(snap, "A", qty, plan["entry"]))
    exp = [f for f in risk.exposure_failures("A", "__pending__", qty * (plan["entry"] - plan["stop"]))
           if "narrative" not in f]  # the narrative is tagged by HOUND's pitch; re-checked at approval
    res.append(gates.gate_exposure(exp))
    gates.record(cid, "gates", res)
    sc = scoring.score("A", res, snap, plan["entry"], plan["stop"], qty > 0)
    gates.record(cid, "score", [gates.g("score", sc["total"] >= limits.get("desk.min_score"),
                                        f"{sc['total']}/10 {sc}", "scoring", None)])
    failed = [r for r in res if not r["passed"]]
    if failed:
        out["gated"] = 1
        if any(r["gate"] == "late" for r in failed):
            out["late"] = 1
        only_evidence = all(r["gate"] in ("evidence",) for r in failed)
        if only_evidence:  # keep as a calibration/practice candidate
            db.set_state(f"practice_pool:{cid}", {"lane": "A", "symbol": s, "setup": name, "version": version,
                                                  "level": lvl, "plan": plan, "qty": qty, "gates": res, "score": sc,
                                                  "ts": iso(now())})
        return out
    if sc["total"] < limits.get("desk.min_score"):
        journal.append_md("watchlist.md", f"- {iso(now())} | {s} {name} | score {sc['total']}/10 | watchlist only")
        return out
    w = db.get_state("watch:A", {}) or {}
    w[cid] = {"symbol": s, "setup": name, "level": lvl, "signal_t": bars[i]["t"], "plan": plan, "tf": tf}
    db.set_state("watch:A", w)
    out["watch"] = 1
    cand = {"candidate_id": cid, "lane": "A", "symbol": s, "mint": None,
            "links": [], "setup": name,
            "setup_version": version, "signals": [name], "entry_zone": plan["entry_zone"], "breakout": lvl,
            "stop": plan["stop"], "t1": plan["t1"], "t2": plan["t2"], "invalidation": plan["invalidation"],
            "gates": res, "score": sc, "evidence": {**book().get(name, {}), "label": "BACKTEST"},
            "proposed_qty": qty, "untrusted_text": {}, "finder": "ENGINE-SCAN"}
    r = court.open_case(cand, "REAL")
    out["cases"] = 1 if r.get("ok") else 0
    return out


def check_watch(allbars: dict, reg: dict, quotes: dict) -> int:
    """Retest rule on each watched candidate, identical to the backtest: only the FIRST pullback-that-holds counts,
    and only if it closes while the ticket is ARMED. A retest before approval is a missed trade: never chase."""
    from .signals import find_retest
    w = db.get_state("watch:A", {}) or {}
    fired = 0
    for cid, e in list(w.items()):
        bars = tf_bars(allbars.get(e["symbol"]) or [], e.get("tf", 1))
        idx = next((k for k, b in enumerate(bars) if b["t"] == e["signal_t"]), None)
        tk = _ticket_for(cid)
        if idx is None or _case_dead(cid):
            w.pop(cid, None)
            continue
        st, r, stop = find_retest(bars, idx, e["level"], int(limits.get("desk.retest_max_bars")),
                                  cfg()["desk"]["retest_tolerance"])
        if st == "waiting":
            continue
        w.pop(cid, None)
        if st == "failed":
            gates.record(cid, "watch", [gates.g("retest", False, "pullback failed or never came: dropped", "bars",
                                                None)])
            if tk:
                court.ticket_event(tk["id"], "CANCELLED", "retest failed")
        elif r == len(bars) - 1 and tk:
            if trigger(tk, e, bars, reg, quotes.get(e["symbol"]), stop):
                fired += 1
        else:
            gates.record(cid, "watch", [gates.g("retest", False, "first retest came before the ticket was armed: "
                                                "missed (never chase)", "bars", None)])
            if tk:
                court.ticket_event(tk["id"], "CANCELLED", "retest already passed: missed")
    db.set_state("watch:A", w)
    return fired


def watching(cid: str) -> bool:
    return cid in (db.get_state("watch:A", {}) or {})


def _case_dead(cid: str) -> bool:
    r = db.one("SELECT id FROM cases WHERE candidate_id=? ORDER BY opened_at DESC LIMIT 1", (cid,))
    return bool(r) and court.status(r["id"]) in ("REJECTED", "PRACTICE_DONE")


def _ticket_for(cid):
    r = db.one("SELECT t.id FROM tickets t JOIN cases c ON c.id=t.case_id WHERE c.candidate_id=? "
               "ORDER BY t.ts DESC LIMIT 1", (cid,))
    if not r:
        return None
    t = court.ticket_state(r["id"])
    return t if t["state"] == "ARMED" else None


def recheck(case: dict) -> list[str]:
    """Re-run every Lane A gate on fresh data (used at approval and at the trigger)."""
    s = case["token"]["symbol"]
    _, tf = split_key(case["setup"])
    try:
        bars = tf_bars(DATA.bars(s), tf)
        reg = regime_now(DATA.bars(lane_cfg("A")["regime_symbol"]))
        quote = DATA.quotes([s]).get(s)
    except Exception as e:
        return [f"fresh data unavailable: {type(e).__name__}"]
    snap = snapshot(s, case["setup"], bars, reg, quote, tf)
    res = gates.lane_a_gates(snap) + [evidence_gate(case["setup"])]
    return [f"{r['gate']}: {r['reason']}" for r in res if not r["passed"]]



def trigger(tk: dict, e: dict, bars, reg, quote, retest_stop) -> bool:
    """Retest held: re-run every gate on fresh data, re-size (never up), check limits + heartbeats, then fill."""
    from . import execution, killswitch
    case = court.get_case(tk["case_id"])
    fails = recheck(case)
    ok, why = killswitch.entries_allowed("A")
    fails += why
    limit_px = bars[-1]["c"]
    depth, _ = DATA.depth(e["symbol"])
    qty, notes = risk.size("A", limit_px, tk["stop"], depth, (reg or {}).get("regime") or "", approved_qty=tk["qty"])
    fails += risk.exposure_failures("A", tk["narrative"], qty * (limit_px - tk["stop"]))
    if qty <= 0:
        fails.append("size rounds to zero")
    if fails:
        court.ticket_event(tk["id"], "CANCELLED", "trigger re-check failed: " + "; ".join(fails)[:300])
        return False
    res = execution.enter(tk, qty, limit_px, bar_minutes=lane_cfg("A")["bar_minutes"] * e.get("tf", 1))
    court.ticket_event(tk["id"], "FIRED", f"retest held; order {res.get('order_id')}; {'; '.join(notes)}"[:300], qty)
    return bool(res.get("ok"))


def _practice_from_shadow(cid: str, p: dict) -> dict | None:
    sh = db.one("SELECT * FROM shadow WHERE id=?", (p["shadow_id"],))
    if not sh or sh["entry"] is None:
        return None
    gs = [{"gate": r["gate"], "passed": bool(r["passed"]), "reason": r["reason"], "source": r["source"],
           "fetched_at": r["fetched_at"]} for r in db.q("SELECT * FROM gate_results WHERE candidate_id=? AND "
                                                         "stage='gates' ORDER BY id DESC LIMIT 20", (cid,))]
    if not gs:
        return None
    book_entry = (db.get_state("strategy_book", {}) or {}).get(sh["setup"], {"status": "REJECT", "n": 0,
                                                                             "median_r": 0, "worst_r": 0,
                                                                             "ev_2x": 0, "oos_pf": 0})
    return {"candidate_id": cid, "lane": "B", "symbol": sh["symbol"], "mint": sh["symbol"],
            "links": [f"https://solscan.io/token/{sh['symbol']}"], "setup": sh["setup"], "setup_version": "2",
            "signals": [sh["setup"]], "entry_zone": [sh["entry"], sh["entry"]], "breakout": sh["entry"],
            "stop": sh["stop"], "t1": sh["t1"], "t2": sh["t2"], "invalidation": sh["stop"], "gates": gs,
            "score": {"total": 8, "source": 2, "contract": 3, "timing": 1, "trade": 2, "note": "practice"},
            "evidence": {**book_entry, "label": "SHADOW"}, "proposed_qty": sh["qty"] or 1.0,
            "untrusted_text": {}, "finder": "ENGINE-SCAN"}


def practice_case_if_due() -> dict | None:
    """COURT_PRACTICE: one calibration case a day from the shadow/practice pool. Never arms a ticket."""
    if court.cases_today("PRACTICE") >= limits.get("court.practice_per_day"):
        return None
    import json
    rows = db.q("SELECT key, value FROM state WHERE key LIKE 'practice_pool:%' ORDER BY updated_at DESC LIMIT 20")
    for r in rows:
        p = json.loads(r["value"])
        cid = r["key"].split(":", 1)[1]
        db.del_state(r["key"])
        if p["lane"] == "B":
            cand = _practice_from_shadow(cid, p)
            if cand:
                return court.open_case(cand, "PRACTICE")
            continue
        if p["qty"] <= 0:
            continue
        cand = {"candidate_id": cid, "lane": "A", "symbol": p["symbol"], "mint": None, "links": [],
                "setup": p["setup"], "setup_version": p["version"], "signals": [p["setup"]],
                "entry_zone": p["plan"]["entry_zone"], "breakout": p["level"], "stop": p["plan"]["stop"],
                "t1": p["plan"]["t1"], "t2": p["plan"]["t2"], "invalidation": p["plan"]["invalidation"],
                "gates": p["gates"], "score": p["score"],
                "evidence": {**book().get(p["setup"], {"status": "REJECT", "n": 0, "median_r": 0, "worst_r": 0,
                                                       "ev_2x": 0, "oos_pf": 0}), "label": "BACKTEST"},
                "proposed_qty": p["qty"], "untrusted_text": {}, "finder": "ENGINE-SCAN"}
        return court.open_case(cand, "PRACTICE")
    return None

