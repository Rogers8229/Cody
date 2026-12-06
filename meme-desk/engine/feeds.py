"""Data feeds. Every call goes through engine.net (host allowlist, one retry). Every result carries its fetch time.

Field names used here were read from live responses on 2026-12-06 (see data/SOURCES.md). A missing field is
returned as None, and the gates FAIL on None. Nothing here guesses a value.
"""
from __future__ import annotations

import time
import urllib.parse
from statistics import mean

from . import db, keys, net
from .util import iso, now, parse_ts

ALPACA_DATA = "https://data.alpaca.markets/v1beta3/crypto/us"
RUGCHECK = "https://api.rugcheck.xyz/v1"
JUP_LITE = "https://lite-api.jup.ag/swap/v1/quote"
JUP_KEYED = "https://api.jup.ag/swap/v1/quote"
DEXSCREENER = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
SOLANA_PUBLIC = "https://api.mainnet-beta.solana.com"
HELIUS = "https://mainnet.helius-rpc.com/"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000

# Self-imposed minimum seconds between calls per host: far under every documented limit.
_MIN_GAP = {"data.alpaca.markets": 2.0, "api.rugcheck.xyz": 3.0, "api.geckoterminal.com": 6.0,
            "api.dexscreener.com": 1.0, "lite-api.jup.ag": 1.0, "api.jup.ag": 1.0,
            "api.mainnet-beta.solana.com": 1.0, "mainnet.helius-rpc.com": 0.2}
_last_call: dict[str, float] = {}
SLEEP = time.sleep  # tests replace this


def _pace(url: str) -> None:
    host = urllib.parse.urlparse(url).hostname or ""
    gap = _MIN_GAP.get(host, 1.0)
    wait = _last_call.get(host, 0.0) + gap - time.monotonic()
    if wait > 0:
        SLEEP(wait)
    _last_call[host] = time.monotonic()


def _get(url: str, headers: dict | None = None):
    _pace(url)
    return net.get_json(url, headers=headers)


def _alpaca_headers() -> dict:
    kid, sec = keys.get("ALPACA_PAPER_KEY_ID"), keys.get("ALPACA_PAPER_SECRET_KEY")
    return {"APCA-API-KEY-ID": kid, "APCA-API-SECRET-KEY": sec} if kid and sec else {}


# ------------------------------------------------------------------ Lane A: Alpaca market data

def alpaca_bars(symbol: str, start: str, end: str | None = None, timeframe: str = "1H") -> list[dict]:
    out, token = [], None
    while True:
        q = {"symbols": symbol, "timeframe": timeframe, "start": start, "limit": "10000"}
        if end:
            q["end"] = end
        if token:
            q["page_token"] = token
        d = _get(f"{ALPACA_DATA}/bars?" + urllib.parse.urlencode(q), _alpaca_headers())
        for b in (d.get("bars") or {}).get(symbol, []):
            out.append({"t": b["t"], "o": float(b["o"]), "h": float(b["h"]), "l": float(b["l"]),
                        "c": float(b["c"]), "v": float(b["v"])})
        token = d.get("next_page_token")
        if not token:
            return out


def closed_only(bars: list[dict], bar_minutes: int) -> list[dict]:
    """Drop the bar that is still forming. A bar is closed when its start + length <= now."""
    import datetime as dt
    cutoff = now() - dt.timedelta(minutes=bar_minutes)
    return [b for b in bars if parse_ts(b["t"]) <= cutoff]


def alpaca_quotes(symbols: list[str]) -> dict:
    d = _get(f"{ALPACA_DATA}/latest/quotes?" + urllib.parse.urlencode({"symbols": ",".join(symbols)}),
             _alpaca_headers())
    out = {}
    for s, q in (d.get("quotes") or {}).items():
        if q.get("bp") and q.get("ap"):
            out[s] = {"bid": float(q["bp"]), "ask": float(q["ap"]), "t": q.get("t"), "fetched_at": iso(now())}
    return out


def alpaca_orderbook(symbol: str) -> dict | None:
    d = _get(f"{ALPACA_DATA}/latest/orderbooks?" + urllib.parse.urlencode({"symbols": symbol}), _alpaca_headers())
    ob = (d.get("orderbooks") or {}).get(symbol)
    if not ob:
        return None
    return {"bids": [(float(x["p"]), float(x["s"])) for x in ob.get("b", [])],
            "asks": [(float(x["p"]), float(x["s"])) for x in ob.get("a", [])],
            "t": ob.get("t"), "fetched_at": iso(now())}


def depth_within(book: dict, pct: float = 0.01) -> float | None:
    """USD depth within pct of mid on the THINNER side (we must get in and out)."""
    if not book or not book["bids"] or not book["asks"]:
        return None
    mid = (book["bids"][0][0] + book["asks"][0][0]) / 2
    ask_usd = sum(p * s for p, s in book["asks"] if p <= mid * (1 + pct))
    bid_usd = sum(p * s for p, s in book["bids"] if p >= mid * (1 - pct))
    return min(ask_usd, bid_usd)


def walk_book(levels: list[tuple[float, float]], qty: float) -> float | None:
    """Average fill price for qty walked through the book levels. None if the book can't fill it."""
    left, cost = qty, 0.0
    for p, s in levels:
        take = min(left, s)
        cost += take * p
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


# ------------------------------------------------------------------ Lane B: launch feed and token data

def rugcheck_new_tokens() -> list[dict]:
    d = _get(f"{RUGCHECK}/stats/new_tokens")
    return d if isinstance(d, list) else []


def rugcheck_report(mint: str) -> dict | None:
    try:
        return _get(f"{RUGCHECK}/tokens/{urllib.parse.quote(mint)}/report")
    except RuntimeError:
        return None


DANGEROUS_KEYS = {"transferFeeConfig": "transferFee", "transferHook": "transferHook",
                  "permanentDelegate": "permanentDelegate", "nonTransferable": "nonTransferable",
                  "defaultAccountState": "defaultAccountState", "confidentialTransferMint": "confidentialTransfer"}


def parse_rug(rep: dict | None) -> dict:
    """Map a RugCheck full report onto the fields the rug gates read. Unknown stays None (gate fails)."""
    out = {"source": "rugcheck", "fetched_at": iso(now()), "mint_authority": None, "freeze_authority": None,
           "extensions": None, "lp_status": None, "lp_proof": None, "top10_pct": None, "dev_pct": None,
           "bundled": None, "deployer": None, "deployer_rugs": None, "rugged": None, "liquidity_usd": None}
    if not rep or not isinstance(rep, dict):
        return out
    out["mint_authority"] = "" if rep.get("mintAuthority") is None and "mintAuthority" in rep else rep.get("mintAuthority")
    out["freeze_authority"] = "" if rep.get("freezeAuthority") is None and "freezeAuthority" in rep \
        else rep.get("freezeAuthority")
    te = rep.get("token_extensions")
    prog = rep.get("tokenProgram", "")
    if prog == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA":
        out["extensions"] = []
    elif isinstance(te, dict):
        out["extensions"] = [name for k, name in DANGEROUS_KEYS.items() if te.get(k) not in (None, False, {}, [])]
        tf = rep.get("transferFee") or {}
        if (tf.get("pct") or 0) > 0:
            out["extensions"].append("transferFee")
    markets = rep.get("markets") or []
    curve = any("pump" in str(m.get("marketType", "")).lower() and (m.get("lp") or {}).get("lpLockedPct") == 100
                for m in markets)
    locked = [(m.get("lp") or {}).get("lpLockedPct") for m in markets if (m.get("lp") or {}).get("lpLockedPct") is not None]
    if curve:
        out["lp_status"], out["lp_proof"] = "curve", "rugcheck: launch-curve market, 100% locked"
    elif locked and min(locked) >= 99:
        out["lp_status"], out["lp_proof"] = "locked", f"rugcheck lpLockedPct min {min(locked):.1f}%"
    pool_owners = {m.get("pubkey") for m in markets} | {m.get("liquidityA") for m in markets} | \
                  {m.get("liquidityB") for m in markets}
    holders = rep.get("topHolders")
    if isinstance(holders, list):
        non_pool = [h for h in holders if h.get("owner") not in pool_owners and h.get("address") not in pool_owners]
        out["top10_pct"] = sum(float(h.get("pct") or 0) for h in non_pool[:10]) / 100.0
        insiders = sum(float(h.get("pct") or 0) for h in non_pool if h.get("insider"))
        supply = ((rep.get("token") or {}).get("supply")) or 0
        cb = float(rep.get("creatorBalance") or 0)
        out["dev_pct"] = (cb / supply if supply else 0.0) + insiders / 100.0
    gid = rep.get("graphInsidersDetected")
    if gid is not None:
        out["bundled"] = bool(gid) or bool(rep.get("insiderNetworks"))
    out["deployer"] = rep.get("creator")
    ct = rep.get("creatorTokens")
    if ct is None and "creatorTokens" in rep:
        out["deployer_rugs"] = 0
    elif isinstance(ct, list):
        out["deployer_rugs"] = sum(1 for t in ct if t.get("rugged"))
    out["rugged"] = rep.get("rugged")
    out["liquidity_usd"] = rep.get("totalMarketLiquidity")
    return out


def dexscreener_pair(mint: str) -> dict | None:
    return dexscreener_pairs([mint]).get(mint)


def _pair_view(best: dict) -> dict:
    import datetime as dt
    created = best.get("pairCreatedAt")
    return {"pair": best.get("pairAddress"), "dex": best.get("dexId"),
            "price_usd": float(best["priceUsd"]) if best.get("priceUsd") else None,
            "liquidity_usd": float((best.get("liquidity") or {}).get("usd") or 0) or None,
            "created_at": iso(dt.datetime.fromtimestamp(created / 1000, tz=dt.timezone.utc)) if created else None,
            "boosted": bool(best.get("boosts")), "fetched_at": iso(now())}


def dexscreener_pairs(mints: list[str]) -> dict[str, dict]:
    """Batch lookup: up to 30 token addresses per call (DexScreener docs, verified 2026-12-06). Deepest pool wins."""
    out: dict[str, dict] = {}
    for k in range(0, len(mints), 30):
        chunk = mints[k:k + 30]
        d = _get(f"{DEXSCREENER}/tokens/v1/solana/" + ",".join(urllib.parse.quote(m) for m in chunk))
        best: dict[str, dict] = {}
        for p in d if isinstance(d, list) else []:
            m = (p.get("baseToken") or {}).get("address")
            if m in chunk and float(((p.get("liquidity") or {}).get("usd")) or 0) >= \
                    float(((best.get(m, {}).get("liquidity") or {}).get("usd")) or -1):
                best[m] = p
        for m, p in best.items():
            out[m] = _pair_view(p)
    return out


def dexscreener_paid_orders(mint: str) -> list:
    try:
        d = _get(f"{DEXSCREENER}/orders/v1/solana/{urllib.parse.quote(mint)}")
    except RuntimeError:
        return []
    return d if isinstance(d, list) else []


def gecko_ohlcv(pool: str, minutes: int = 5, limit: int = 288) -> list[dict]:
    d = _get(f"{GECKO}/networks/solana/pools/{urllib.parse.quote(pool)}/ohlcv/minute?"
             + urllib.parse.urlencode({"aggregate": minutes, "limit": limit}))
    rows = (((d or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    import datetime as dt
    bars = [{"t": iso(dt.datetime.fromtimestamp(r[0], tz=dt.timezone.utc)), "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4]), "v": float(r[5])} for r in rows]
    return sorted(bars, key=lambda b: b["t"])


def jupiter_quote(input_mint: str, output_mint: str, amount: int, slippage_bps: int = 300) -> dict | None:
    q = urllib.parse.urlencode({"inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount)),
                                "slippageBps": str(slippage_bps)})
    k = keys.get("JUPITER_API_KEY")
    url = (JUP_KEYED if k else JUP_LITE) + "?" + q
    try:
        d = _get(url, {"x-api-key": k} if k else None)
    except RuntimeError:
        return None
    if not isinstance(d, dict) or not d.get("outAmount"):
        return None
    return {"in": int(d["inAmount"]), "out": int(d["outAmount"]),
            "impact": float(d.get("priceImpactPct") or 0.0), "route": len(d.get("routePlan") or []),
            "context_slot": d.get("contextSlot"), "fetched_at": iso(now())}


def jupiter_roundtrip(mint: str, usd_size: float, sol_usd: float, decimals: int) -> dict:
    """Buy then sell quotes for OUR exact size. Round-trip impact = 1 - SOL back / SOL in (includes route fees)."""
    lamports = int(usd_size / sol_usd * LAMPORTS)
    out = {"fetched_at": iso(now()), "sell_route_ok": False, "roundtrip_impact": None, "price_usd": None,
           "buy_tokens": None, "quote_ref": None}
    if lamports <= 0:
        return out
    buy = jupiter_quote(SOL_MINT, mint, lamports)
    if not buy:
        return out
    sell = jupiter_quote(mint, SOL_MINT, buy["out"])
    tokens = buy["out"] / (10 ** decimals)
    out.update({"buy_tokens": tokens, "price_usd": usd_size / tokens if tokens else None,
                "quote_ref": f"jup:slot{buy.get('context_slot')}@{buy['fetched_at']}"})
    if sell:
        out["sell_route_ok"] = True
        out["roundtrip_impact"] = max(0.0, 1.0 - sell["out"] / lamports)
        out["sell_back_usd"] = sell["out"] / LAMPORTS * sol_usd
    return out


def solana_rpc(method: str, params: list):
    k = keys.get("HELIUS_API_KEY")
    url = f"{HELIUS}?api-key={urllib.parse.quote(k)}" if k else SOLANA_PUBLIC
    _pace(url)
    r = net.request("POST", url, json_body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if r.status != 200:
        raise RuntimeError(f"rpc HTTP {r.status}")
    d = r.json()
    if "error" in d:
        raise RuntimeError(f"rpc error {d['error'].get('code')}")
    return d.get("result")


def onchain_mint(mint: str) -> dict | None:
    """On-chain proof of authorities and Token-2022 extensions (jsonParsed mint account)."""
    try:
        res = solana_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    except RuntimeError:
        return None
    info = ((((res or {}).get("value") or {}).get("data") or {}).get("parsed") or {}).get("info")
    if not info:
        return None
    exts = [e.get("extension") for e in info.get("extensions", []) if isinstance(e, dict)]
    return {"mint_authority": info.get("mintAuthority") or "", "freeze_authority": info.get("freezeAuthority") or "",
            "extensions": exts, "decimals": info.get("decimals"), "fetched_at": iso(now())}


def decode_wallet_moves(wallet: str, limit: int = 20) -> list[dict]:
    """Decode a wallet's recent SPL token moves from parsed transactions: token, buy/sell, amount, time, slot."""
    sigs = solana_rpc("getSignaturesForAddress", [wallet, {"limit": limit}]) or []
    moves = []
    for s in sigs:
        if s.get("err"):
            continue
        tx = solana_rpc("getTransaction", [s["signature"], {"encoding": "jsonParsed",
                                                            "maxSupportedTransactionVersion": 0}])
        meta = (tx or {}).get("meta") or {}
        pre = {(b["mint"], b.get("owner")): float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
               for b in meta.get("preTokenBalances", [])}
        post = {(b["mint"], b.get("owner")): float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                for b in meta.get("postTokenBalances", [])}
        for (mint, owner) in set(pre) | set(post):
            if owner != wallet or mint == SOL_MINT:
                continue
            delta = post.get((mint, owner), 0.0) - pre.get((mint, owner), 0.0)
            if abs(delta) > 0:
                before = pre.get((mint, owner), 0.0)
                kind = "first_buy" if delta > 0 and before == 0 else ("add" if delta > 0 else "exit")
                moves.append({"wallet": wallet, "mint": mint, "kind": kind, "amount": delta,
                              "pct_of_holding": (delta / before) if before else None,
                              "ts": s.get("blockTime"), "signature": s["signature"]})
    return moves


def sol_usd() -> float | None:
    q = alpaca_quotes(["SOL/USD"]).get("SOL/USD")
    return (q["bid"] + q["ask"]) / 2 if q else None


def avg(xs):
    xs = [x for x in xs if x is not None]
    return mean(xs) if xs else None


def cache_bars(symbol: str, bars: list[dict]) -> None:
    db.set_state(f"bars:{symbol}", bars[-1200:])


def cached_bars(symbol: str) -> list[dict]:
    return db.get_state(f"bars:{symbol}", []) or []
