"""Lane B: fresh Solana launches. READ-ONLY: no wallet, no keys, no signing, ever. SHADOW first.

Throughput design (~10 launches a minute on pump.fun):
1. FREE pre-filter: the launch feed (RugCheck new tokens) already carries mint/freeze authority; not revoked = dead,
   zero extra calls.
2. BATCH pre-screen: DexScreener takes 30 tokens per call: pair exists, pair age >= 15 min, pool liquidity >= $50k.
3. DEEP check only for survivors: RugCheck report + on-chain mint (authorities, Token-2022 extensions) + Jupiter
   round-trip quote for our exact size + paid placements + SOL regime -> every rug gate.
4. Setup: second-leg breakout on GeckoTerminal 5-minute candles, then the retest rule (never the first pump).
5. Every launch keeps its price path: hourly marks for 24 h plus a +7 d snapshot (batched); shadow trades are
   marked every tick. Rugs are kept: a vanished price is recorded as one.
SHADOW trades: entry is a real Jupiter quote for our exact size at the trigger, plus the network fee and the
sandwich haircut (ESTIMATE). A setup earns voted PAPER trades only after >= 30 shadow trades pass the quant exam
AND the owner turns B.paper_enabled on via Telegram; in tick mode Lane B stays SHADOW.
"""
from __future__ import annotations

import datetime as dt
import json

from . import court, db, feeds, gates, limits, paper, regime, risk, scoring
from .signals import find_retest
from .util import iso, now, parse_ts

SETUP = "second_leg"
SETUP_VERSION = "2"
DEEP_PER_TICK = 6
PRESCREEN_PER_TICK = 60          # two batched DexScreener calls
MARK_CALLS_PER_TICK = 4          # 120 tokens a minute
RETEST_BARS, RETEST_TOL = 6, 0.01


class LaneBData:
    """Live sources. Tests and simulations swap in a recorded provider."""

    def new_tokens(self):
        return feeds.rugcheck_new_tokens()

    def pairs(self, mints):
        return feeds.dexscreener_pairs(mints)

    def paid_orders(self, mint):
        return feeds.dexscreener_paid_orders(mint)

    def rug(self, mint):
        return feeds.parse_rug(feeds.rugcheck_report(mint))

    def onchain(self, mint):
        return feeds.onchain_mint(mint)

    def roundtrip(self, mint, usd, decimals):
        sol = feeds.sol_usd()
        if not sol:
            return {"fetched_at": iso(now()), "sell_route_ok": False, "roundtrip_impact": None, "price_usd": None}
        return feeds.jupiter_roundtrip(mint, usd, sol, decimals)

    def ohlcv(self, pool):
        return feeds.gecko_ohlcv(pool, 5, 288)

    def sol_bars(self):
        start = iso(now() - dt.timedelta(days=45))
        return feeds.closed_only(feeds.alpaca_bars("SOL/USD", start), 60)


DATA = LaneBData()


def _st(mint):
    return db.get_state(f"lb:{mint}")


def _put(mint, st):
    db.set_state(f"lb:{mint}", st)


def _die(mint, st, reason):
    st["status"], st["death"] = "dead", reason
    _put(mint, st)


def stage(setup: str = SETUP) -> str:
    """'paper' only when the owner enabled it, the setup PASSED its exam, and the Engine runs as a daemon."""
    book = (db.get_state("strategy_book", {}) or {}).get(setup, {})
    if limits.get("B.paper_enabled") and book.get("status") == "PASS" and db.get_state("run_mode") == "daemon":
        return "paper"
    return "shadow"


# ------------------------------------------------------------------ 1. launch feed + free pre-filter

def poll_launches() -> int:
    try:
        toks = DATA.new_tokens()
    except Exception as e:
        from .pipeline import _source_failed
        _source_failed("B", f"launch feed: {type(e).__name__}")
        return 0
    db.set_state("data_ok:B", iso(now()))
    n = 0
    for t in toks:
        mint = t.get("mint")
        cid = f"CAND-B-{mint}"
        if not mint or _st(mint) or db.one("SELECT 1 FROM candidates WHERE id=?", (cid,)):
            continue
        db.insert("candidates", {"id": cid, "lane": "B", "symbol": mint, "setup": SETUP,
                                 "setup_version": SETUP_VERSION, "ts": iso(now()),
                                 "data": {"source": "rugcheck:new_tokens", "created_at": t.get("createAt"),
                                          "creator": t.get("creator"), "decimals": t.get("decimals"),
                                          "untrusted_text": {"symbol": t.get("symbol")}}})
        st = {"cid": cid, "first_seen": iso(now()), "created_at": t.get("createAt") or iso(now()),
              "creator": t.get("creator"), "decimals": t.get("decimals") or 6, "symbol": t.get("symbol"),
              "status": "waiting", "evals": 0, "last_eval": None}
        db.insert("shadow", {"id": f"SH-{cid}", "candidate_id": cid, "lane": "B", "symbol": mint, "setup": SETUP,
                             "kind": "CANDIDATE", "entry": None, "stop": None, "t1": None, "t2": None, "qty": None,
                             "quote_ref": None, "ts": iso(now()), "data": {"note": "price path 24h + 7d"}})
        if t.get("creator"):
            db.set_state(f"deployer:{mint}", t.get("creator"))
        bad = [k for k in ("mintAuthority", "freezeAuthority") if t.get(k)]
        if bad:
            gates.record(cid, "gates", [gates.g(k.replace("Authority", "_authority").lower(), False,
                                                f"{k} not revoked at launch", "rugcheck:new_tokens", iso(now()))
                                        for k in bad])
            _die(mint, st, f"{' and '.join(bad)} not revoked at launch")
        else:
            _put(mint, st)
        n += 1
    return n


def ingest_signals() -> int:
    """Smart-money clusters and caller clusters become (or annotate) Lane B candidates. Leads only: they still go
    through every gate, LATE and the retest rule."""
    from . import smartmoney
    n = 0
    sigs = [("smart_money_cluster", c["mint"], None, f"{len(c['wallets'])} vetted wallets") for c in
            smartmoney.clusters()]
    sigs += [("caller_cluster", c["mint"], c["first_call_price"], f"{len(c['callers'])} unmuted callers") for c in
             smartmoney.caller_clusters()]
    for setup, mint, first_px, why in sigs:
        st = _st(mint)
        cid = f"CAND-B-{mint}"
        if st is None:
            if db.one("SELECT 1 FROM candidates WHERE id=?", (cid,)):
                continue
            db.insert("candidates", {"id": cid, "lane": "B", "symbol": mint, "setup": setup,
                                     "setup_version": SETUP_VERSION, "ts": iso(now()),
                                     "data": {"source": setup, "why": why}})
            st = {"cid": cid, "first_seen": iso(now()), "created_at": iso(now() - dt.timedelta(hours=1)),
                  "creator": None, "decimals": 6, "symbol": None, "status": "waiting", "evals": 0, "last_eval": None}
        if st["status"] in ("dead", "shadow_trade") or st.get("signal"):
            continue
        st["signal"] = {"setup": setup, "why": why, "first_price": first_px, "at": iso(now())}
        if st["status"] == "waiting":
            st["last_eval"] = None  # check it on the next pre-screen
        _put(mint, st)
        n += 1
    return n


# ------------------------------------------------------------------ 2. batched pre-screen

def _due_waiting(limit):
    out = []
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'"):
        st = json.loads(r["value"])
        if st["status"] != "waiting":
            continue
        born = parse_ts(st.get("created_at") or st["first_seen"])
        if (now() - born).total_seconds() < limits.get("B.min_pair_age_min") * 60:
            continue
        last = st.get("last_eval")
        if last is None or (now() - parse_ts(last)).total_seconds() >= 600:
            out.append((st["first_seen"], r["key"][3:]))
    return [m for _, m in sorted(out)[:limit]]


def prescreen(mints: list[str]) -> list[str]:
    """Returns the mints that survive the cheap checks and deserve a deep check."""
    if not mints:
        return []
    try:
        pairs = DATA.pairs(mints)
    except Exception:
        return []
    deep = []
    for mint in mints:
        st = _st(mint)
        cid = st["cid"]
        st["evals"] += 1
        st["last_eval"] = iso(now())
        pair = pairs.get(mint)
        age_h = (now() - parse_ts(st["first_seen"])).total_seconds() / 3600
        if not pair:
            st["last"] = "no DEX pair yet"
            if age_h > 6:
                gates.record(cid, "gates", [gates.g("pair", False, "no DEX pair within 6h", "dexscreener", None)])
                _die(mint, st, "no DEX pair within 6h")
            else:
                _put(mint, st)
            continue
        st["pool"], st["liq"], st["pair_created_at"] = pair["pair"], pair.get("liquidity_usd"), pair.get("created_at")
        db.set_state(f"pool:{mint}", pair["pair"])
        db.set_state(f"decimals:{mint}", st["decimals"])
        if pair.get("liquidity_usd"):
            db.set_state(f"liq:{mint}", pair["liquidity_usd"])
        created = pair.get("created_at") or st["created_at"]
        if (now() - parse_ts(created)).total_seconds() / 60 < limits.get("B.min_pair_age_min"):
            st["last"] = "pair younger than 15 min"
            _put(mint, st)
            continue
        liq = pair.get("liquidity_usd") or 0.0
        if liq < limits.get("B.min_liquidity_usd"):
            gates.record(cid, "gates", [gates.g("liquidity", False, f"pool liquidity ${liq:,.0f} (min "
                                                f"${limits.get('B.min_liquidity_usd'):,.0f})", "dexscreener",
                                                pair["fetched_at"])])
            st["last"] = f"thin: ${liq:,.0f}"
            if st["evals"] >= 3 or age_h > 6:
                _die(mint, st, f"liquidity ${liq:,.0f} < floor (checked {st['evals']}x)")
            else:
                _put(mint, st)
            continue
        st["pair"] = pair
        _put(mint, st)
        deep.append(mint)
    return deep


# ------------------------------------------------------------------ 3. deep check

def _sol_regime() -> dict:
    cached = db.get_state("regime:B:cache")
    if cached and (now() - parse_ts(cached["at"])).total_seconds() < 3600:
        return cached["r"]
    bars = DATA.sol_bars()
    feeds.cache_bars("SOL/USD", bars)
    r = regime.classify([b["t"] for b in bars], [b["c"] for b in bars])
    r.update(symbol="SOL/USD", fetched_at=iso(now()))
    db.set_state("regime:B:cache", {"at": iso(now()), "r": r})
    db.set_state("regime:B", r.get("regime"))
    db.set_state("warm:B", r.get("regime") is not None)
    return r


def _catalysts(mint):
    out = []
    for r in db.q("SELECT data FROM intel WHERE kind='catalyst' ORDER BY id DESC LIMIT 300"):
        d = json.loads(r["data"])
        if d.get("symbol") in (None, "", mint) or d.get("event") in ("CPI", "FOMC", "NFP", "SOLANA_INCIDENT"):
            out.append(d)
    return out


def _first_mention_price(mint):
    r = db.one("SELECT data FROM intel WHERE kind='call' AND json_extract(data,'$.token')=? ORDER BY id LIMIT 1",
               (mint,))
    return json.loads(r["data"]).get("onchain_price") if r else None


def snapshot(mint: str, st: dict, pair: dict) -> dict:
    rug = DATA.rug(mint)
    chain = DATA.onchain(mint)
    if chain:  # on-chain proof overrides third-party claims for authorities and extensions
        rug["mint_authority"], rug["freeze_authority"] = chain["mint_authority"], chain["freeze_authority"]
        rug["extensions"] = chain["extensions"] if chain["extensions"] is not None else rug["extensions"]
        rug["source"] = "rugcheck+onchain"
        st["decimals"] = chain.get("decimals") or st["decimals"]
    paid = DATA.paid_orders(mint)
    reg = _sol_regime()
    fresh_pair = DATA.pairs([mint]).get(mint) or pair  # price source 1, fetched right before the quote
    usd = paper.lane_equity("B") * limits.get("B.max_position")
    quote = DATA.roundtrip(mint, usd, st["decimals"])  # LAST: the 10-second freshness gate reads this one
    return {"symbol": mint, "mint": mint, "setup": SETUP, "deployer": st.get("creator"), "rug": rug, "quote": quote,
            "liquidity_usd": fresh_pair.get("liquidity_usd"), "liquidity_source": "dexscreener",
            "liquidity_at": fresh_pair.get("fetched_at"),
            "pair_created_at": fresh_pair.get("created_at") or st["created_at"],
            "prices": {"dexscreener": fresh_pair.get("price_usd"), "jupiter": quote.get("price_usd")},
            "prices_at": iso(now()), "price": fresh_pair.get("price_usd"), "regime": reg,
            "catalysts": _catalysts(mint),
            "first_mention_price": (st.get("signal") or {}).get("first_price") or _first_mention_price(mint),
            "top_trending": False, "paid_placement": bool(fresh_pair.get("boosted") or paid),
            "onchain_confirmed": chain is not None, "stop_at_structure": True}


def gate_all(snap: dict) -> list[dict]:
    res = gates.lane_b_gates(snap)
    res.append(gates.g("paid_promo", not snap["paid_placement"],
                       "boosted/paid placement on DexScreener: red flag" if snap["paid_placement"]
                       else "no paid placement seen", "dexscreener", snap.get("liquidity_at")))
    return res


def deep_check(mint: str) -> dict:
    st = _st(mint)
    snap = snapshot(mint, st, st["pair"])
    res = gate_all(snap)
    if not gates.record(st["cid"], "gates", res):
        bad = [f"{r['gate']}: {r['reason']}" for r in res if not r["passed"]]
        if snap["rug"].get("rugged"):
            bad.insert(0, "RUGGED per RugCheck")
        _die(mint, st, "; ".join(bad)[:400])
        return {"mint": mint, "result": "gated", "why": bad}
    bars = DATA.ohlcv(st["pool"])
    sig = detect_second_leg(bars)
    setup = SETUP
    if not sig and st.get("signal") and bars:
        if not st["signal"].get("first_price"):
            st["signal"]["first_price"] = snap.get("price")  # ESTIMATE: price when the cluster was seen
        sig = (len(bars) - 1, bars[-1]["h"])  # the cluster's bar high is the level a pullback must hold above
        setup = st["signal"]["setup"]
    if not sig:
        st["last"] = "clean, no setup yet"
        st["status"] = "waiting"
        _put(mint, st)
        return {"mint": mint, "result": st["last"]}
    i, level = sig
    st.update(status="watch", level=level, signal_t=bars[i]["t"], setup=setup)
    _put(mint, st)
    if stage(setup) == "paper":
        _open_paper_case(mint, st, bars, i, level, res, snap)
    return {"mint": mint, "result": f"{setup} at {level:.3g}: watching for a retest ({stage(setup)})"}


def detect_second_leg(bars: list[dict]):
    """First pump >= +50%, then a tight 12-bar range (<= 15% high-to-low) after the peak, then a close above the
    range high on >= 2x the range's average volume. Returns (index, level) or None. Closed bars only."""
    if len(bars) < 20:
        return None
    i = len(bars) - 1
    rng = bars[i - 12:i]
    pre = bars[:i - 12]
    if len(pre) < 3:
        return None
    p = max(range(len(pre)), key=lambda k: pre[k]["h"])
    low0 = min(b["l"] for b in pre[:p + 1])
    if low0 <= 0 or pre[p]["h"] / low0 < 1.5:
        return None
    hi, lo = max(b["h"] for b in rng), min(b["l"] for b in rng)
    if hi <= 0 or (hi - lo) / hi > 0.15:
        return None
    vavg = sum(b["v"] for b in rng) / len(rng)
    if bars[i]["c"] > hi and vavg > 0 and bars[i]["v"] >= 2 * vavg:
        return i, hi
    return None


# ------------------------------------------------------------------ 4. watch, shadow trade, paper path

def _plan(bars, i, level):
    stop = min(min(b["l"] for b in bars[max(0, i - 3):i + 1]) * 0.98, level * (1 - RETEST_TOL) * 0.99)
    entry = level * 1.01
    r = entry - stop
    return {"entry_zone": [level, level * 1.02], "stop": stop, "t1": entry + 2 * r, "t2": entry + 3.5 * r,
            "invalidation": level * 0.97, "entry": entry}


def _open_paper_case(mint, st, bars, i, level, res, snap):
    plan = _plan(bars, i, level)
    qty, _ = risk.size("B", plan["entry"], plan["stop"], snap["liquidity_usd"],
                       (snap["regime"] or {}).get("regime") or "")
    book = (db.get_state("strategy_book", {}) or {}).get(SETUP, {})
    sc = scoring.score("B", res, snap, plan["entry"], plan["stop"], qty > 0)
    if sc["total"] < limits.get("desk.min_score") or qty <= 0:
        return None
    cand = {"candidate_id": st["cid"], "lane": "B", "symbol": mint, "mint": mint,
            "links": [f"https://solscan.io/token/{mint}", f"https://dexscreener.com/solana/{st['pool']}"],
            "setup": SETUP, "setup_version": SETUP_VERSION, "signals": [SETUP], "entry_zone": plan["entry_zone"],
            "breakout": level, "stop": plan["stop"], "t1": plan["t1"], "t2": plan["t2"],
            "invalidation": plan["invalidation"], "gates": res, "score": sc, "evidence": {**book, "label": "SHADOW"},
            "proposed_qty": qty, "untrusted_text": {"symbol": st.get("symbol")}, "finder": "ENGINE-SCAN"}
    return court.open_case(cand, "REAL")


def watching(cid: str) -> bool:
    st = _st(cid.replace("CAND-B-", ""))
    return bool(st) and st["status"] == "watch"


def _armed_ticket(cid):
    r = db.one("SELECT t.id FROM tickets t JOIN cases c ON c.id=t.case_id WHERE c.candidate_id=? "
               "ORDER BY t.ts DESC LIMIT 1", (cid,))
    if not r:
        return None
    t = court.ticket_state(r["id"])
    return t if t["state"] == "ARMED" else None


def watch_retest(mint: str) -> dict:
    st = _st(mint)
    bars = DATA.ohlcv(st["pool"])
    idx = next((k for k, b in enumerate(bars) if b["t"] == st["signal_t"]), None)
    if idx is None:
        _die(mint, st, "signal bar vanished from the feed")
        return {"mint": mint, "result": "lost signal"}
    status, r, stop = find_retest(bars, idx, st["level"], RETEST_BARS, RETEST_TOL)
    tk = _armed_ticket(st["cid"])
    if status == "waiting":
        return {"mint": mint, "result": "waiting for retest"}
    if status == "failed":
        if tk:
            court.ticket_event(tk["id"], "CANCELLED", "retest failed")
        _die(mint, st, "retest failed (first pump not bought, second leg did not hold)")
        return {"mint": mint, "result": "retest failed"}
    out = open_shadow_trade(mint, st, bars, r, stop)
    if tk and r == len(bars) - 1:
        out["paper"] = _trigger_paper(tk, mint, bars[r]["c"])
    elif tk:
        court.ticket_event(tk["id"], "CANCELLED", "retest already passed: missed, never chase")
    return out


def _trigger_paper(tk: dict, mint: str, limit_px: float) -> dict:
    from . import execution, killswitch
    fails = recheck(court.get_case(tk["case_id"]))
    ok, why = killswitch.entries_allowed("B")
    fails += why
    if stage() != "paper":
        fails.append("Lane B is SHADOW (tick mode, owner switch off, or no PASS evidence)")
    qty, notes = risk.size("B", limit_px, tk["stop"], db.get_state(f"liq:{mint}"), db.get_state("regime:B") or "",
                           approved_qty=tk["qty"])
    fails += risk.exposure_failures("B", tk["narrative"], qty * (limit_px - tk["stop"]))
    if qty <= 0:
        fails.append("size rounds to zero")
    if fails:
        court.ticket_event(tk["id"], "CANCELLED", "trigger re-check failed: " + "; ".join(fails)[:300])
        return {"ok": False, "why": fails}
    res = execution.enter(tk, qty, limit_px, decimals=(_st(mint) or {}).get("decimals", 6))
    court.ticket_event(tk["id"], "FIRED", f"retest held; order {res.get('order_id')}; {'; '.join(notes)}"[:300], qty)
    return res


def recheck(case: dict) -> list[str]:
    """Re-run every Lane B gate on fresh data (at approval and at the trigger)."""
    mint = case["token"]["mint"] or case["token"]["symbol"]
    st = _st(mint) or {}
    try:
        pair = DATA.pairs([mint]).get(mint)
        if not pair:
            return ["no DEX pair on fresh data"]
        snap = snapshot(mint, {**st, "decimals": st.get("decimals", 6), "created_at": st.get("created_at", iso(now()))},
                        pair)
    except Exception as e:
        return [f"fresh data unavailable: {type(e).__name__}"]
    return [f"{r['gate']}: {r['reason']}" for r in gate_all(snap) if not r["passed"]]


def open_shadow_trade(mint, st, bars, r, stop) -> dict:
    cid = st["cid"]
    est_entry = bars[r]["c"]
    qty, notes = risk.size("B", est_entry, stop, db.get_state(f"liq:{mint}") or st.get("liq"),
                           db.get_state("regime:B") or "")
    usd = min(qty * est_entry, paper.lane_equity("B") * limits.get("B.max_position"))
    q = DATA.roundtrip(mint, usd, st["decimals"]) if usd > 0 else {}
    if not q.get("buy_tokens") or not q.get("sell_route_ok"):
        _die(mint, st, "no Jupiter route for our size at the trigger: the trade does not exist")
        return {"mint": mint, "result": "no route"}
    entry = usd / q["buy_tokens"]
    risk_unit = entry - stop
    if risk_unit <= 0:
        _die(mint, st, "stop at or above the real quoted entry: no trade")
        return {"mint": mint, "result": "no valid stop"}
    fee = limits.get("B.network_fee_usd") + usd * limits.get("B.sandwich_haircut")
    sid = f"SHT-{cid}"
    db.insert("shadow", {"id": sid, "candidate_id": cid, "lane": "B", "symbol": mint,
                         "setup": st.get("setup", SETUP), "kind": "SHADOW_TRADE", "entry": entry, "stop": stop, "t1": entry + 2 * risk_unit,
                         "t2": entry + 3.5 * risk_unit, "qty": q["buy_tokens"], "quote_ref": q["quote_ref"],
                         "ts": iso(now()), "data": {"usd": usd, "entry_fee_usd_estimate": fee, "label": "SHADOW",
                                                    "sizing": notes, "roundtrip_impact": q["roundtrip_impact"]}})
    st["status"] = "shadow_trade"
    _put(mint, st)
    db.set_state(f"practice_pool:{cid}", {"lane": "B", "shadow_id": sid, "ts": iso(now())})
    return {"mint": mint, "result": f"SHADOW trade: ${usd:.2f} at {entry:.4g} (Jupiter quote {q['quote_ref']})"}


# ------------------------------------------------------------------ 5. price paths and shadow outcomes

def _open_shadow_trades():
    rows = db.q("SELECT * FROM shadow WHERE kind='SHADOW_TRADE' AND lane='B'")
    return [dict(r) for r in rows if not db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND note LIKE 'CLOSED%'",
                                                (r["id"],))]


def mark_paths() -> int:
    """Hourly marks for 24 h + one at +7 d for every launch (rugs included); every tick for open shadow trades."""
    due: dict[str, list[str]] = {}
    trades = _open_shadow_trades()
    for t in trades:
        due.setdefault(t["symbol"], []).append(t["id"])
    day_ago, wk_ago, wk8_ago = (iso(now() - dt.timedelta(hours=24)), iso(now() - dt.timedelta(days=7)),
                                iso(now() - dt.timedelta(days=8)))
    rows = db.q("SELECT s.id, s.symbol, s.ts, (SELECT MAX(m.ts) FROM shadow_marks m WHERE m.shadow_id=s.id) last_mark,"
                " EXISTS(SELECT 1 FROM shadow_marks m WHERE m.shadow_id=s.id AND m.note='+7d') has7d"
                " FROM shadow s WHERE s.lane='B' AND s.kind='CANDIDATE' AND (s.ts>=? OR (s.ts<=? AND s.ts>=?))"
                " ORDER BY s.ts", (day_ago, wk_ago, wk8_ago))
    hour_ago = iso(now() - dt.timedelta(hours=1))
    for r in rows:
        if len(due) >= MARK_CALLS_PER_TICK * 30:
            break
        ok = (r["last_mark"] is None or r["last_mark"] <= hour_ago) if r["ts"] >= day_ago else not r["has7d"]
        if ok:
            due.setdefault(r["symbol"], []).append(r["id"])
    mints = list(due)
    try:
        pairs = DATA.pairs(mints) if mints else {}
    except Exception:
        return 0
    n = 0
    for mint in mints:
        p = pairs.get(mint) or {}
        px, liq = p.get("price_usd"), p.get("liquidity_usd")
        for sid in due[mint]:
            age = (now() - parse_ts(db.one("SELECT ts FROM shadow WHERE id=?", (sid,))["ts"])).total_seconds()
            note = "+7d" if age > 24 * 3600 else "path"
            db.insert("shadow_marks", {"shadow_id": sid, "price": px, "liquidity": liq,
                                       "note": note if px else note + " (no price: possibly rugged)",
                                       "ts": iso(now())})
            n += 1
        if liq:
            db.set_state(f"liq:{mint}", liq)
    for t in trades:
        _manage_shadow(t)
    return n


def _manage_shadow(t: dict) -> None:
    last = db.one("SELECT price FROM shadow_marks WHERE shadow_id=? ORDER BY id DESC LIMIT 1", (t["id"],))
    if last is None:
        return
    px = last["price"]
    risk_unit = t["entry"] - t["stop"]
    age_h = (now() - parse_ts(t["ts"])).total_seconds() / 3600
    data = json.loads(t["data"])
    half = db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND note LIKE 'T1%'", (t["id"],)) is not None
    cur_stop = t["entry"] if half else t["stop"]
    out = None
    if px is None:
        out = ("CLOSED rug: no price, -100%", -t["entry"])
    elif px <= cur_stop:
        out = (f"CLOSED {'stop at entry' if half else 'stop'} at {px:.4g} (software stop: gaps fill at the mark)",
               px - t["entry"])
    elif not half and px >= t["t1"]:
        db.insert("shadow_marks", {"shadow_id": t["id"], "price": px, "liquidity": None, "note": "T1 half sold",
                                   "ts": iso(now())})
    elif half and px >= t["t2"]:
        out = (f"CLOSED T2 at {px:.4g}", px - t["entry"])
    elif age_h >= limits.get("B.time_stop_hours"):
        out = (f"CLOSED time stop at {px:.4g}", px - t["entry"])
    if out:
        note, pnl_unit = out
        r_val = (pnl_unit if not half else 0.5 * (t["t1"] - t["entry"]) + 0.5 * pnl_unit) / risk_unit
        fees_r = (2 * data.get("entry_fee_usd_estimate", 0.0)) / max(1e-9, risk_unit * t["qty"])
        db.insert("shadow_marks", {"shadow_id": t["id"], "price": px, "liquidity": None,
                                   "note": f"{note} | R={r_val - fees_r:+.3f} | fees_R={fees_r:.3f} (SHADOW)",
                                   "ts": iso(now())})


def shadow_results() -> list[dict]:
    out = []
    for m in db.q("SELECT s.id, s.setup, sm.note FROM shadow s JOIN shadow_marks sm ON sm.shadow_id=s.id "
                  "WHERE s.kind='SHADOW_TRADE' AND sm.note LIKE 'CLOSED%'"):
        parts = dict(p.split("=", 1) for p in m["note"].replace(" (SHADOW)", "").split(" | ")[1:])
        out.append({"id": m["id"], "setup": m["setup"], "r": float(parts["R"]), "fees_r": float(parts["fees_R"])})
    return out


LANE_B_SETUPS = (SETUP, "smart_money_cluster", "caller_cluster")


def update_book() -> dict:
    """Lane B evidence per setup: no claims until >= 30 shadow trades; then the same bar as Lane A, at 2x costs."""
    res = shadow_results()
    book = db.get_state("strategy_book", {}) or {}
    out = {}
    for setup in LANE_B_SETUPS:
        rs2 = [x["r"] - x["fees_r"] for x in res if x["setup"] == setup]  # 2x costs: subtract fees once more
        g = sum(r for r in rs2 if r > 0)
        loss = -sum(r for r in rs2 if r < 0)
        pf = (g / loss) if loss else (float("inf") if g else 0.0)
        ev = sum(rs2) / len(rs2) if rs2 else 0.0
        why = []
        if len(rs2) < 30:
            why.append(f"{len(rs2)} shadow trades < 30: no claims yet")
        if not pf > 1.3:
            why.append(f"PF {pf:.2f} <= 1.3")
        if ev < limits.get("desk.min_ev_r"):
            why.append(f"EV {ev:+.3f}R < {limits.get('desk.min_ev_r')}R at 2x costs")
        out[setup] = {"status": "PASS" if not why else "REJECT", "label": "SHADOW", "lane": "B",
                      "version": SETUP_VERSION, "n": len(rs2), "ev_2x": round(ev, 3),
                      "oos_pf": round(pf, 3) if pf != float("inf") else 99.0,
                      "median_r": round(sorted(rs2)[len(rs2) // 2], 3) if rs2 else 0.0,
                      "worst_r": round(min(rs2), 3) if rs2 else 0.0, "t1_rate": 0.0, "why": why}
        book[setup] = out[setup]
    db.set_state("strategy_book", book)
    return out


# ------------------------------------------------------------------ tick

def _every(name: str, seconds: float) -> bool:
    last = db.get_state(f"laneb:due:{name}")
    if last and (now() - parse_ts(last)).total_seconds() < seconds:
        return False
    db.set_state(f"laneb:due:{name}", iso(now()))
    return True


def tick() -> dict:
    from . import smartmoney
    out = {"new": poll_launches(), "deep": [], "watch": [], "marks": 0}
    try:
        if _every("wallets", 300):
            out["wallet_moves"] = smartmoney.poll_wallets()
        if _every("calls", 3600):
            out["calls_scored"] = smartmoney.score_calls()
        out["signals"] = ingest_signals()
    except Exception as e:
        out["signals_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    try:
        out["regime"] = _sol_regime().get("regime")  # cached hourly; also sets warm:B
    except Exception as e:
        out["regime"] = f"unavailable: {type(e).__name__}"
    deep = prescreen(_due_waiting(PRESCREEN_PER_TICK))
    for mint in deep[:DEEP_PER_TICK]:
        try:
            res = deep_check(mint)
        except Exception as e:
            res = {"mint": mint, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        out["deep"].append(res)
        st = _st(mint)
        st["last"] = res.get("result") or res.get("error")
        _put(mint, st)
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'"):
        st = json.loads(r["value"])
        if st["status"] == "watch":
            try:
                out["watch"].append(watch_retest(r["key"][3:]))
            except Exception as e:
                out["watch"].append({"mint": r["key"][3:], "error": type(e).__name__})
    out["marks"] = mark_paths()
    out["stage"] = stage()
    out["pruned"] = prune()
    return out


def prune(days: float = 2.0) -> int:
    """Drop the WORKING state of launches that are finished (dead, or traded in shadow) after `days`. Their full
    history stays in candidates, gate_results, shadow and shadow_marks; this only keeps each tick fast."""
    if not _due_prune():
        return 0
    cut = iso(now() - dt.timedelta(days=days))
    n = 0
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'"):
        st = json.loads(r["value"])
        if st["status"] in ("dead", "shadow_trade") and st["first_seen"] < cut:
            db.del_state(r["key"])
            n += 1
    return n


def _due_prune() -> bool:
    last = db.get_state("laneb:pruned_at")
    if last and (now() - parse_ts(last)).total_seconds() < 3600:
        return False
    db.set_state("laneb:pruned_at", iso(now()))
    return True


def deaths(limit: int = 200) -> list[dict]:
    out = []
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'"):
        st = json.loads(r["value"])
        out.append({"mint": r["key"][3:], "symbol": (st.get("symbol") or "")[:16], "status": st["status"],
                    "why": st.get("death"), "last": st.get("last"), "evals": st["evals"],
                    "first_seen": st["first_seen"]})
    return sorted(out, key=lambda x: x["first_seen"])[-limit:]
