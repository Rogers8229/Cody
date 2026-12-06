# facts.py -- fetch and trim. no model, no opinions in this file
import time, requests

RC = "https://api.rugcheck.xyz/v1/tokens"
DS = "https://api.dexscreener.com"


def new_solana_tokens() -> list[str]:
    r = requests.get(f"{DS}/token-profiles/latest/v1", timeout=15)
    r.raise_for_status()
    return [t["tokenAddress"] for t in r.json() if t.get("chainId") == "solana"]


def lp_locked_pct(markets: list[dict]) -> float | None:
    """Rugcheck has no top-level lpLockedPct: it sits per pool under markets[].lp.
    Weight each pool by its USD size, so a big locked pool is not hidden by a dust pool
    (and a big unlocked pool is not hidden by a small locked one)."""
    num = den = 0.0
    for mk in markets:
        lp = mk.get("lp") or {}
        pct = lp.get("lpLockedPct")
        if pct is None:
            continue
        usd = (lp.get("baseUSD") or 0) + (lp.get("quoteUSD") or 0)
        num += pct * usd
        den += usd
    if den:
        return round(num / den, 1)
    pcts = [(mk.get("lp") or {}).get("lpLockedPct") for mk in markets]
    pcts = [p for p in pcts if p is not None]
    return min(pcts) if pcts else None          # no USD figures: assume the worst pool


def real_holders(d: dict) -> list[dict]:
    """topHolders includes the liquidity pool itself (often 30-80% of supply).
    That is not a whale, so drop pool accounts before counting concentration."""
    pools = {mk.get("pubkey") for mk in d.get("markets") or []}
    pools |= {mk.get("liquidityA") for mk in d.get("markets") or []}
    pools |= {mk.get("liquidityB") for mk in d.get("markets") or []}
    known = d.get("knownAccounts") or {}
    pools |= {addr for addr, info in known.items() if (info or {}).get("type") == "AMM"}
    pools.discard(None)
    return [h for h in d.get("topHolders") or []
            if h.get("owner") not in pools and h.get("address") not in pools]


def chain(mint: str) -> dict:
    """On-chain safety facts from rugcheck. Field names drift: print one raw report first."""
    r = requests.get(f"{RC}/{mint}/report", timeout=15)
    r.raise_for_status()
    return parse_report(r.json())


def parse_report(d: dict) -> dict:
    tok = d.get("token") or {}
    holders = real_holders(d)
    supply = tok.get("supply") or 0
    return {
        "symbol": (d.get("tokenMeta") or {}).get("symbol"),
        "risk_score": d.get("score_normalised"),
        "danger": [x.get("name") for x in d.get("risks") or [] if x.get("level") == "danger"],
        "mint_open": bool(tok.get("mintAuthority")),
        "freeze_open": bool(tok.get("freezeAuthority")),
        "lp_locked_pct": lp_locked_pct(d.get("markets") or []),
        "top10_pct": round(sum(h.get("pct", 0) for h in holders[:10]), 1),
        "insider_hold_pct": round(sum(h.get("pct", 0) for h in holders if h.get("insider")), 1),
        "insider_nets": len(d.get("insiderNetworks") or []),
        "creator_pct": round(100 * (d.get("creatorBalance") or 0) / supply, 2) if supply else None,
    }


def market(mint: str) -> dict | None:
    r = requests.get(f"{DS}/latest/dex/tokens/{mint}", timeout=15)
    r.raise_for_status()
    pairs = [p for p in r.json().get("pairs") or [] if p.get("chainId") == "solana"]
    if not pairs:
        return None
    p = max(pairs, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
    h1 = (p.get("txns") or {}).get("h1") or {}
    born = p.get("pairCreatedAt")
    return {
        "price": float(p["priceUsd"]),
        "liq": (p.get("liquidity") or {}).get("usd") or 0,
        "fdv": p.get("fdv") or 0,
        "vol_1h": (p.get("volume") or {}).get("h1") or 0,
        "buys_1h": h1.get("buys") or 0, "sells_1h": h1.get("sells") or 0,
        "chg_5m": (p.get("priceChange") or {}).get("m5") or 0,
        "age_min": round((time.time() * 1000 - born) / 60000) if born else None,
    }
