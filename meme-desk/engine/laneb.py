"""Lane B: fresh Solana launches. READ-ONLY: no wallet, no keys, no signing, ever. SHADOW first.

Every candidate from the launch feed (RugCheck new tokens) is kept, rugs included, with its price path for 24 h and a
+7 d snapshot. Candidates that pass every gate and hit the second-leg setup become SHADOW trades: entry is a real
Jupiter quote for our exact size at the trigger, with network fee and sandwich haircut (ESTIMATE). No court, no Bot.
A setup earns voted PAPER trades only after >= 30 shadow cases pass the quant exam AND the owner enables
B.paper_enabled on Telegram. In tick mode Lane B stays SHADOW (software stops can't be trusted).
"""
from __future__ import annotations

import datetime as dt
import json

from . import db, feeds, gates, limits, regime, risk
from .signals import find_retest
from .util import iso, now, parse_ts

SETUP = "second_leg"
SETUP_VERSION = "1"
EVAL_PER_TICK = 8
MARKS_PER_TICK = 8


class LaneBData:
    def new_tokens(self):
        return feeds.rugcheck_new_tokens()

    def pair(self, mint):
        return feeds.dexscreener_pair(mint)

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

    def price(self, mint):
        p = feeds.dexscreener_pair(mint)
        return (p or {}).get("price_usd"), (p or {}).get("liquidity_usd")


DATA = LaneBData()


def _st(mint):
    return db.get_state(f"lb:{mint}")


def _put(mint, st):
    db.set_state(f"lb:{mint}", st)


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
        if not mint or _st(mint):
            continue
        cid = f"CAND-B-{mint}"
        db.insert("candidates", {"id": cid, "lane": "B", "symbol": mint, "setup": SETUP,
                                 "setup_version": SETUP_VERSION, "ts": iso(now()),
                                 "data": {"source": "rugcheck:new_tokens", "created_at": t.get("createAt"),
                                          "creator": t.get("creator"), "decimals": t.get("decimals"),
                                          "untrusted_text": {"symbol": t.get("symbol")}}})
        _put(mint, {"cid": cid, "first_seen": iso(now()), "created_at": t.get("createAt") or iso(now()),
                    "creator": t.get("creator"), "decimals": t.get("decimals") or 6, "symbol": t.get("symbol"),
                    "status": "waiting", "evals": 0, "last_eval": None})
        db.insert("shadow", {"id": f"SH-{cid}", "candidate_id": cid, "lane": "B", "symbol": mint, "setup": SETUP,
                             "kind": "CANDIDATE", "entry": None, "stop": None, "t1": None, "t2": None, "qty": None,
                             "quote_ref": None, "ts": iso(now()), "data": {"note": "price path tracked 24h + 7d"}})
        if t.get("creator"):
            db.set_state(f"deployer:{mint}", t.get("creator"))
        n += 1
    return n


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


def _die(mint, st, reason):
    st["status"], st["death"] = "dead", reason
    _put(mint, st)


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


def evaluate(mint: str) -> dict:
    st = _st(mint)
    cid = st["cid"]
    st["evals"] += 1
    st["last_eval"] = iso(now())
    pair = DATA.pair(mint)
    if not pair:
        _put(mint, st)
        if (now() - parse_ts(st["first_seen"])).total_seconds() > 6 * 3600:
            gates.record(cid, "gates", [gates.g("pair", False, "no DEX pair within 6h of launch", "dexscreener",
                                                None)])
            _die(mint, st, "no DEX pair within 6h")
        return {"mint": mint, "result": "no pair yet"}
    st["pool"] = pair["pair"]
    db.set_state(f"pool:{mint}", pair["pair"])
    db.set_state(f"decimals:{mint}", st["decimals"])
    created = pair.get("created_at") or st["created_at"]
    age_min = (now() - parse_ts(created)).total_seconds() / 60
    if age_min < limits.get("B.min_pair_age_min"):
        _put(mint, st)
        return {"mint": mint, "result": f"waiting: pair age {age_min:.0f} min"}
    liq = pair.get("liquidity_usd")
    if not liq or liq < limits.get("B.min_liquidity_usd"):
        gates.record(cid, "gates", [gates.g("liquidity", False,
                                            f"pool liquidity ${liq or 0:,.0f} (min ${limits.get('B.min_liquidity_usd'):,.0f})",
                                            "dexscreener", pair["fetched_at"])])
        if st["evals"] >= 3 or age_min > 360:
            _die(mint, st, f"liquidity ${liq or 0:,.0f} < floor")
        else:
            _put(mint, st)
        return {"mint": mint, "result": f"thin: ${liq or 0:,.0f}"}
    rug = DATA.rug(mint)
    chain = DATA.onchain(mint)
    if chain:  # on-chain proof overrides third-party claims for authorities and extensions
        rug["mint_authority"], rug["freeze_authority"] = chain["mint_authority"], chain["freeze_authority"]
        rug["extensions"] = chain["extensions"] if chain["extensions"] is not None else rug["extensions"]
        rug["source"] = "rugcheck+onchain"
        st["decimals"] = chain.get("decimals") or st["decimals"]
    reg = _sol_regime()
    eq = risk.paper.lane_equity("B")
    usd = eq * limits.get("B.max_position")
    quote = DATA.roundtrip(mint, usd, st["decimals"])
    paid = DATA.paid_orders(mint)
    snap = {"symbol": mint, "mint": mint, "setup": SETUP, "deployer": st.get("creator"), "rug": rug, "quote": quote,
            "liquidity_usd": liq, "liquidity_source": "dexscreener", "liquidity_at": pair["fetched_at"],
            "pair_created_at": created, "prices": {"dexscreener": pair.get("price_usd"),
                                                   "jupiter": quote.get("price_usd")},
            "prices_at": iso(now()), "price": pair.get("price_usd"), "regime": reg, "catalysts": _catalysts(mint),
            "first_mention_price": None, "top_trending": False}
    res = gates.lane_b_gates(snap)
    res.append(gates.g("paid_promo", not (pair.get("boosted") or paid),
                       "boosted/paid placement on DexScreener: red flag" if (pair.get("boosted") or paid)
                       else "no paid placement seen", "dexscreener", pair["fetched_at"]))
    ok = gates.record(cid, "gates", res)
    if not ok:
        bad = [f"{r['gate']}: {r['reason']}" for r in res if not r["passed"]]
        if rug.get("rugged"):
            bad.insert(0, "RUGGED per RugCheck")
        _die(mint, st, "; ".join(bad)[:400])
        return {"mint": mint, "result": "gated", "why": bad}
    bars = DATA.ohlcv(pair["pair"])
    sig = detect_second_leg(bars)
    if not sig:
        _put(mint, st)
        return {"mint": mint, "result": "clean, no second-leg setup yet"}
    i, level = sig
    st.update(status="watch", level=level, signal_t=bars[i]["t"])
    _put(mint, st)
    return {"mint": mint, "result": f"second-leg breakout at {level:.3g}: watching for a retest"}


def _catalysts(mint):
    out = []
    for r in db.q("SELECT data FROM intel WHERE kind='catalyst' ORDER BY id DESC LIMIT 300"):
        d = json.loads(r["data"])
        if d.get("symbol") in (None, "", mint) or d.get("event") in ("CPI", "FOMC", "NFP", "SOLANA_INCIDENT"):
            out.append(d)
    return out


def watch_retest(mint: str) -> dict:
    st = _st(mint)
    bars = DATA.ohlcv(st["pool"])
    idx = next((k for k, b in enumerate(bars) if b["t"] == st["signal_t"]), None)
    if idx is None:
        _die(mint, st, "signal bar vanished from the feed")
        return {"mint": mint, "result": "lost signal"}
    status, r, stop = find_retest(bars, idx, st["level"], 6, 0.01)
    if status == "waiting":
        return {"mint": mint, "result": "waiting for retest"}
    if status == "failed":
        _die(mint, st, "retest failed (first pump not bought, second leg did not hold)")
        return {"mint": mint, "result": "retest failed"}
    return open_shadow_trade(mint, st, bars, r, stop)


def open_shadow_trade(mint, st, bars, r, stop) -> dict:
    cid = st["cid"]
    eq = risk.paper.lane_equity("B")
    est_entry = bars[r]["c"]
    qty, notes = risk.size("B", est_entry, stop, db.get_state(f"liq:{mint}") or limits.get("B.min_liquidity_usd"),
                           db.get_state("regime:B") or "")
    usd = min(qty * est_entry, eq * limits.get("B.max_position"))
    q = DATA.roundtrip(mint, usd, st["decimals"])
    if not q.get("buy_tokens") or not q.get("sell_route_ok"):
        _die(mint, st, "no Jupiter route for our size at the trigger: the trade does not exist")
        return {"mint": mint, "result": "no route"}
    entry = usd / q["buy_tokens"]
    fee = limits.get("B.network_fee_usd") + usd * limits.get("B.sandwich_haircut")
    risk_unit = entry - stop
    if risk_unit <= 0:
        _die(mint, st, "stop at or above the real quoted entry: no trade")
        return {"mint": mint, "result": "no valid stop"}
    sid = f"SHT-{cid}"
    db.insert("shadow", {"id": sid, "candidate_id": cid, "lane": "B", "symbol": mint, "setup": SETUP,
                         "kind": "SHADOW_TRADE", "entry": entry, "stop": stop, "t1": entry + 2 * risk_unit,
                         "t2": entry + 3.5 * risk_unit, "qty": q["buy_tokens"], "quote_ref": q["quote_ref"],
                         "ts": iso(now()), "data": {"usd": usd, "entry_fee_usd_estimate": fee, "label": "SHADOW",
                                                    "sizing": notes, "roundtrip_impact": q["roundtrip_impact"]}})
    st["status"] = "shadow_trade"
    _put(mint, st)
    return {"mint": mint, "result": f"SHADOW trade: ${usd:.2f} at {entry:.4g} (Jupiter quote {q['quote_ref']})"}


def _shadow_open_trades():
    rows = db.q("SELECT * FROM shadow WHERE kind='SHADOW_TRADE' AND lane='B'")
    return [dict(r) for r in rows if not db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND note LIKE 'CLOSED%'",
                                                (r["id"],))]


def mark_paths() -> int:
    """Price path for every Lane B candidate: every 15 min for 24 h, then one snapshot at +7 d. Rugs included."""
    n = 0
    for r in db.q("SELECT id, symbol, ts FROM shadow WHERE lane='B' ORDER BY ts DESC LIMIT 400"):
        if n >= MARKS_PER_TICK:
            break
        age = (now() - parse_ts(r["ts"])).total_seconds()
        last = db.one("SELECT ts FROM shadow_marks WHERE shadow_id=? ORDER BY id DESC LIMIT 1", (r["id"],))
        due = False
        if age <= 24 * 3600:
            due = last is None or (now() - parse_ts(last["ts"])).total_seconds() >= 900
        elif 7 * 86400 <= age <= 8 * 86400:
            due = not db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND note='+7d'", (r["id"],))
        if not due:
            continue
        try:
            px, liq = DATA.price(r["symbol"])
        except Exception:
            px, liq = None, None
        note = "+7d" if age > 24 * 3600 else "path"
        db.insert("shadow_marks", {"shadow_id": r["id"], "price": px, "liquidity": liq,
                                   "note": note if px else note + " (no price: possibly rugged)", "ts": iso(now())})
        if liq:
            db.set_state(f"liq:{r['symbol']}", liq)
        n += 1
    for t in _shadow_open_trades():
        _manage_shadow(t)
    return n


def _manage_shadow(t: dict) -> None:
    last = db.one("SELECT price FROM shadow_marks WHERE shadow_id=? AND price IS NOT NULL ORDER BY id DESC LIMIT 1",
                  (t["id"],))
    rug = db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND price IS NULL ORDER BY id DESC LIMIT 1",
                 (t["id"],))
    px = last["price"] if last else None
    risk_unit = t["entry"] - t["stop"]
    age_h = (now() - parse_ts(t["ts"])).total_seconds() / 3600
    data = json.loads(t["data"])
    half = db.one("SELECT 1 FROM shadow_marks WHERE shadow_id=? AND note LIKE 'T1%'", (t["id"],)) is not None
    out = None
    cur_stop = t["entry"] if half else t["stop"]
    if px is None and rug:
        out = ("CLOSED rug: no price, -100%", -t["entry"])
    elif px is not None and px <= cur_stop:
        out = (f"CLOSED {'stop at entry' if half else 'stop'} at {px:.4g} (software stop: gap fills at the mark)",
               px - t["entry"])
    elif px is not None and not half and px >= t["t1"]:
        db.insert("shadow_marks", {"shadow_id": t["id"], "price": px, "liquidity": None, "note": "T1 half sold",
                                   "ts": iso(now())})
    elif px is not None and half and px >= t["t2"]:
        out = (f"CLOSED T2 at {px:.4g}", px - t["entry"])
    elif age_h >= limits.get("B.time_stop_hours") and px is not None:
        out = (f"CLOSED time stop at {px:.4g}", px - t["entry"])
    if out:
        note, pnl_unit = out
        r_val = (pnl_unit if not half else 0.5 * (t["t1"] - t["entry"]) + 0.5 * pnl_unit) / risk_unit
        fees_r = (2 * data.get("entry_fee_usd_estimate", 0.0)) / max(1e-9, risk_unit * t["qty"])
        db.insert("shadow_marks", {"shadow_id": t["id"], "price": px, "liquidity": None,
                                   "note": f"{note} | R={r_val - fees_r:+.2f} after est. fees (SHADOW)",
                                   "ts": iso(now())})


def tick() -> dict:
    out = {"new": poll_launches(), "evaluated": [], "watch": [], "marks": 0}
    try:
        out["regime"] = _sol_regime().get("regime")  # cached hourly; also sets warm:B
    except Exception as e:
        out["regime"] = f"unavailable: {type(e).__name__}"
    cands = []
    for r in db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'"):
        st = json.loads(r["value"])
        mint = r["key"][3:]
        if st["status"] == "waiting":
            last = st.get("last_eval")
            born = parse_ts(st.get("created_at") or st["first_seen"])
            old_enough = (now() - born).total_seconds() >= limits.get("B.min_pair_age_min") * 60
            if old_enough and (last is None or (now() - parse_ts(last)).total_seconds() >= 600):
                cands.append((st["first_seen"], mint))
        elif st["status"] == "watch":
            try:
                out["watch"].append(watch_retest(mint))
            except Exception as e:
                out["watch"].append({"mint": mint, "error": type(e).__name__})
    for _, mint in sorted(cands)[:EVAL_PER_TICK]:
        try:
            res = evaluate(mint)
        except Exception as e:
            res = {"mint": mint, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        out["evaluated"].append(res)
        st = _st(mint)
        st["last"] = res.get("result") or res.get("error")
        _put(mint, st)
    out["marks"] = mark_paths()
    return out


def deaths(limit: int = 200) -> list[dict]:
    rows = db.q("SELECT key, value FROM state WHERE key LIKE 'lb:%'")
    out = []
    for r in rows:
        st = json.loads(r["value"])
        out.append({"mint": r["key"][3:], "symbol": (st.get("symbol") or "")[:16], "status": st["status"],
                    "why": st.get("death"), "last": st.get("last"), "evals": st["evals"],
                    "first_seen": st["first_seen"]})
    return sorted(out, key=lambda x: x["first_seen"])[-limit:]
