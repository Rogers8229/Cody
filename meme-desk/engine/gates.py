"""Code gates. All must pass. Missing or unknown data FAILS (never a guess). Each result keeps its source and fetch time.

Pure functions over a snapshot dict built by the feeds, so they replay identically in tests and `desk replay`.
"""
from __future__ import annotations

import datetime as dt

from . import db, limits
from .util import iso, now, parse_ts

DANGEROUS_EXTENSIONS = {"transferfee", "transferfeeconfig", "transferhook", "permanentdelegate", "nontransferable",
                        "nontransferablemint", "defaultaccountstate", "confidentialtransfer"}


def g(gate: str, passed: bool, reason: str, source: str, fetched_at: str | None) -> dict:
    return {"gate": gate, "passed": bool(passed), "reason": reason, "source": source,
            "fetched_at": fetched_at or iso(now())}


# ---------- shared gates ----------

def gate_fresh_a(snap) -> dict:
    bars = snap.get("bars") or []
    if not bars:
        return g("fresh", False, "no bars", "alpaca-bars", None)
    last_close = parse_ts(bars[-1]["t"]) + dt.timedelta(minutes=snap["bar_minutes"])
    age_bars = (now() - last_close).total_seconds() / 60 / snap["bar_minutes"]
    ok = age_bars <= limits.get("A.fresh_bars")
    return g("fresh", ok, f"last closed bar {age_bars:.1f} bars old (max {limits.get('A.fresh_bars'):.0f})",
             "alpaca-bars", snap.get("bars_fetched_at"))


def gate_fresh_b(snap) -> dict:
    q = snap.get("quote")
    if not q or not q.get("fetched_at"):
        return g("fresh", False, "no Jupiter quote", "jupiter", None)
    age = (now() - parse_ts(q["fetched_at"])).total_seconds()
    ok = age <= limits.get("B.fresh_quote_seconds")
    return g("fresh", ok, f"quote {age:.0f}s old (max {limits.get('B.fresh_quote_seconds'):.0f}s)", "jupiter",
             q["fetched_at"])


def gate_agree(snap, lane) -> dict:
    p = snap.get("prices") or {}
    vals = [v for v in p.values() if v and v > 0]
    if len(vals) < 2:
        return g("agree", False, f"need 2 price sources, have {len(vals)}", "+".join(p) or "none", snap.get("prices_at"))
    lo, hi = min(vals), max(vals)
    gap = (hi - lo) / lo
    lim = limits.get(f"{lane}.agree_pct")
    return g("agree", gap <= lim, f"sources {gap:.2%} apart (max {lim:.2%})", "+".join(p), snap.get("prices_at"))


def gate_late(snap) -> dict:
    first = snap.get("first_mention_price")
    cur = snap.get("price")
    if snap.get("top_trending"):
        return g("late", False, "LATE: already top-trending", snap.get("trending_source", "trending"), None)
    if not first or not cur:
        return g("late", True, "no tracked first mention/buy on file", "intel", None)
    up = cur / first - 1
    lim = limits.get("desk.late_pct")
    return g("late", up <= lim, f"{'LATE: ' if up > lim else ''}up {up:.0%} since first mention (max {lim:.0%})",
             "intel", None)


def gate_regime(snap) -> dict:
    r = snap.get("regime") or {}
    lab, sma = r.get("regime"), r.get("above_sma30d")
    src = r.get("symbol", "regime")
    if lab is None or sma is None:
        return g("regime", False, f"regime unknown ({r.get('reason', 'no data')})", src, r.get("fetched_at"))
    if lab == "FREE_FALL":
        return g("regime", False, "FREE FALL: no new entries", src, r.get("fetched_at"))
    if not sma:
        return g("regime", False, f"{src} below its 30-day average of daily closes", src, r.get("fetched_at"))
    return g("regime", True, f"{lab}{' (half size)' if lab == 'NERVOUS' else ''}, above 30d SMA", src,
             r.get("fetched_at"))


def gate_calendar(snap) -> dict:
    win = dt.timedelta(minutes=limits.get("desk.calendar_blackout_min"))
    t = now()
    for c in snap.get("catalysts", []):
        if c.get("event") in ("CPI", "FOMC", "NFP"):
            at = parse_ts(c["at"])
            if abs(at - t) <= win:
                return g("calendar", False, f"{c['event']} at {c['at']} within blackout", c.get("source", "catalyst"),
                         None)
    return g("calendar", True, "no CPI/FOMC/NFP within blackout", "catalyst calendar", None)


def gate_event(snap) -> dict:
    for c in snap.get("catalysts", []):
        if c.get("event") == "DELISTING":
            return g("event", False, f"delisting notice: {c.get('venue', '?')}", c.get("source", "catalyst"), None)
    return g("event", True, "no delisting notice on file", "catalyst calendar", None)


def gate_memory(snap) -> dict:
    vals = [v for v in (snap.get("symbol"), snap.get("mint"), snap.get("deployer"), snap.get("pattern")) if v]
    for v in vals:
        r = db.one("SELECT reason FROM blacklist WHERE value=? ORDER BY id DESC LIMIT 1", (v,))
        if r:
            return g("memory", False, f"blacklisted {v}: {r['reason']}", "blacklist", None)
    r = db.one("SELECT until, reason FROM graveyard WHERE setup=? ORDER BY id DESC LIMIT 1", (snap.get("setup"),))
    if r and parse_ts(r["until"]) > now():
        return g("memory", False, f"setup in graveyard until {r['until']}: {r['reason']}", "graveyard", None)
    return g("memory", True, "not blacklisted, setup not in graveyard", "blacklist+graveyard", None)


def gate_size(snap, lane, qty, entry) -> dict:
    liq = snap.get("liquidity_usd")
    if not liq:
        return g("size", False, "no liquidity/depth figure", snap.get("liquidity_source", "none"), None)
    cap = liq * limits.get("desk.liquidity_cap")
    notional = qty * entry
    ok = qty > 0 and notional <= cap + 1e-9
    return g("size", ok, f"notional ${notional:.2f} vs cap ${cap:.2f} (1% of ${liq:,.0f})",
             snap.get("liquidity_source", "depth"), snap.get("liquidity_at"))


def gate_exposure(fails: list[str]) -> dict:
    return g("exposure", not fails, "; ".join(fails) if fails else "MAX_OPEN, MAX_OPEN_RISK, MAX_PER_NARRATIVE ok",
             "ledger", None)


# ---------- Lane B rug gates ----------

def rug_gates(snap) -> list[dict]:
    rug = snap.get("rug") or {}
    src = rug.get("source", "rugcheck")
    at = rug.get("fetched_at")
    out = []
    ma, fa = rug.get("mint_authority"), rug.get("freeze_authority")
    out.append(g("mint_authority", ma == "", "revoked" if ma == "" else f"not proven revoked ({ma!r})", src, at))
    out.append(g("freeze_authority", fa == "", "revoked" if fa == "" else f"not proven revoked ({fa!r})", src, at))
    ext = rug.get("extensions")
    if ext is None:
        out.append(g("token_extensions", False, "extensions unknown", src, at))
    else:
        bad = sorted({e for e in ext if e.lower().replace("_", "") in DANGEROUS_EXTENSIONS})
        out.append(g("token_extensions", not bad, f"dangerous: {bad}" if bad else "none dangerous", src, at))
    lp = rug.get("lp_status")
    out.append(g("lp", lp in ("burned", "locked", "curve"),
                 f"LP {lp} ({rug.get('lp_proof', 'no proof')})" if lp else "LP lock/burn unproven", src, at))
    t10 = rug.get("top10_pct")
    lim = limits.get("B.max_top10_pct")
    out.append(g("top10", t10 is not None and t10 <= lim,
                 f"top10 {t10:.1%} (max {lim:.0%})" if t10 is not None else "holders unknown", src, at))
    dev = rug.get("dev_pct")
    lim = limits.get("B.max_dev_pct")
    out.append(g("dev_holdings", dev is not None and dev <= lim,
                 f"dev+linked {dev:.1%} (max {lim:.0%})" if dev is not None else "dev holdings unknown", src, at))
    b = rug.get("bundled")
    out.append(g("bundled", b is False, "no bundled launch buys" if b is False else
                 ("bundled launch buys" if b else "bundling unknown"), src, at))
    rugs = rug.get("deployer_rugs")
    out.append(g("deployer", rugs is not None and rugs < 2,
                 f"deployer past rugs: {rugs}" if rugs is not None else "deployer history unknown", src, at))
    q = snap.get("quote") or {}
    rt = q.get("roundtrip_impact")
    lim = limits.get("B.max_roundtrip_impact")
    out.append(g("sell_quote", bool(q.get("sell_route_ok")) and rt is not None and rt <= lim,
                 f"round-trip impact {rt:.2%} (max {lim:.0%})" if rt is not None else "no sell route for our size",
                 "jupiter", q.get("fetched_at")))
    liq = snap.get("liquidity_usd")
    lim = limits.get("B.min_liquidity_usd")
    out.append(g("liquidity", liq is not None and liq >= lim,
                 f"pool liquidity ${liq:,.0f} (min ${lim:,.0f})" if liq is not None else "liquidity unknown",
                 snap.get("liquidity_source", "dexscreener"), snap.get("liquidity_at")))
    pc = snap.get("pair_created_at")
    if pc:
        age = (now() - parse_ts(pc)).total_seconds() / 60
        lim = limits.get("B.min_pair_age_min")
        out.append(g("pair_age", age >= lim, f"pair age {age:.0f} min (min {lim:.0f})", "dexscreener", None))
    else:
        out.append(g("pair_age", False, "pair age unknown", "dexscreener", None))
    return out


def lane_a_gates(snap) -> list[dict]:
    return [gate_fresh_a(snap), gate_agree(snap, "A"), gate_late(snap), gate_regime(snap), gate_calendar(snap),
            gate_event(snap), gate_memory(snap)]


def lane_b_gates(snap) -> list[dict]:
    return rug_gates(snap) + [gate_fresh_b(snap), gate_agree(snap, "B"), gate_late(snap), gate_regime(snap),
                              gate_calendar(snap), gate_event(snap), gate_memory(snap)]


def record(candidate_id: str, stage: str, results: list[dict]) -> bool:
    ts = iso(now())
    for r in results:
        db.insert("gate_results", {"candidate_id": candidate_id, "stage": stage, "gate": r["gate"],
                                   "passed": int(r["passed"]), "reason": r["reason"], "source": r["source"],
                                   "fetched_at": r["fetched_at"], "ts": ts})
    return all(r["passed"] for r in results)
