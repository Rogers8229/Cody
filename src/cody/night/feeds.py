"""Live market data: DexScreener, GeckoTerminal, RugCheck and Solana RPC.

Each source has a pure ``parse_*`` function (tested against saved real
responses) and a thin client that fetches and calls it. Clients raise
``FeedError``; the desk turns that into an "unverified" layer, never a guess.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Optional

from .http import FeedError, JsonHttp
from .models import Holder, MarketView, NewPool, RugReport

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTE_MINTS = frozenset({SOL_MINT, USDC_MINT, USDT_MINT})


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _opt_f(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _i(value: Any) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _iso_ts(value: Any) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# DexScreener
# ---------------------------------------------------------------------------
def parse_dexscreener_pairs(pairs: Iterable[dict], now: float
                            ) -> dict[str, MarketView]:
    """Best pair per token: the most liquid, then the most traded."""
    best: dict[str, tuple[tuple[float, float], MarketView]] = {}
    for p in pairs or []:
        if not isinstance(p, dict) or p.get("chainId") != "solana":
            continue
        base = p.get("baseToken") or {}
        quote = p.get("quoteToken") or {}
        mint = base.get("address")
        if not mint or mint in QUOTE_MINTS or quote.get("address") not in QUOTE_MINTS:
            continue
        price = _opt_f(p.get("priceUsd"))
        if not price or price <= 0:
            continue
        txns = p.get("txns") or {}
        vol = p.get("volume") or {}
        chg = p.get("priceChange") or {}
        liq = (p.get("liquidity") or {}).get("usd")
        created = p.get("pairCreatedAt")
        mv = MarketView(
            mint=mint,
            symbol=str(base.get("symbol") or mint[:6]),
            name=str(base.get("name") or ""),
            dex=str(p.get("dexId") or ""),
            pair_address=str(p.get("pairAddress") or ""),
            price_usd=price,
            liquidity_usd=_opt_f(liq),
            market_cap_usd=_opt_f(p.get("marketCap") or p.get("fdv")),
            volume_m5=_f(vol.get("m5")),
            volume_h1=_f(vol.get("h1")),
            buys_m5=_i((txns.get("m5") or {}).get("buys")),
            sells_m5=_i((txns.get("m5") or {}).get("sells")),
            buys_h1=_i((txns.get("h1") or {}).get("buys")),
            sells_h1=_i((txns.get("h1") or {}).get("sells")),
            change_m5=_f(chg.get("m5")) / 100.0,
            change_h1=_f(chg.get("h1")) / 100.0,
            pair_created_ts=(float(created) / 1000.0) if created else None,
            ts=now,
        )
        rank = (mv.liquidity_usd or 0.0, mv.volume_h1)
        if mint not in best or rank > best[mint][0]:
            best[mint] = (rank, mv)
    return {m: mv for m, (_, mv) in best.items()}


class DexScreener:
    BASE = "https://api.dexscreener.com"

    def __init__(self, http: JsonHttp) -> None:
        self.http = http

    def latest_solana_tokens(self) -> list[str]:
        """Tokens that just set up a profile or bought a boost."""
        mints: list[str] = []
        for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1"):
            rows = self.http.get(self.BASE + path) or []
            for r in rows if isinstance(rows, list) else []:
                if r.get("chainId") == "solana" and r.get("tokenAddress"):
                    mints.append(r["tokenAddress"])
        return list(dict.fromkeys(mints))

    def markets(self, mints: list[str], now: float) -> dict[str, MarketView]:
        out: dict[str, MarketView] = {}
        unique = list(dict.fromkeys(mints))
        for i in range(0, len(unique), 30):
            chunk = ",".join(unique[i:i + 30])
            rows = self.http.get(f"{self.BASE}/tokens/v1/solana/{chunk}") or []
            out.update(parse_dexscreener_pairs(rows, now))
        return out


# ---------------------------------------------------------------------------
# GeckoTerminal
# ---------------------------------------------------------------------------
def parse_gecko_new_pools(payload: dict) -> list[NewPool]:
    out: list[NewPool] = []
    for row in (payload or {}).get("data") or []:
        attrs = row.get("attributes") or {}
        rel = row.get("relationships") or {}
        base_id = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
        dex = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
        if not base_id.startswith("solana_"):
            continue
        mint = base_id[len("solana_"):]
        if mint in QUOTE_MINTS:
            continue
        out.append(NewPool(
            mint=mint,
            pool_address=str(attrs.get("address") or ""),
            dex=dex,
            created_ts=_iso_ts(attrs.get("pool_created_at")),
            reserve_usd=_opt_f(attrs.get("reserve_in_usd")),
        ))
    return out


def parse_gecko_ohlcv(payload: dict) -> list[tuple[int, float]]:
    """(minute start, USD volume) pairs, oldest first. Minutes with no trades
    are simply absent; the Bull fills them with zero."""
    try:
        rows = payload["data"]["attributes"]["ohlcv_list"]
    except (KeyError, TypeError):
        return []
    out = []
    for r in rows or []:
        if isinstance(r, list) and len(r) >= 6:
            out.append((int(r[0]) // 60 * 60, _f(r[5])))
    return sorted(out)


class GeckoTerminal:
    BASE = "https://api.geckoterminal.com/api/v2"

    def __init__(self, http: JsonHttp) -> None:
        self.http = http

    def new_pools(self, pages: int = 1) -> list[NewPool]:
        out: list[NewPool] = []
        for page in range(1, pages + 1):
            out += parse_gecko_new_pools(self.http.get(
                f"{self.BASE}/networks/solana/new_pools", {"page": page}))
        return out

    def trending_pools(self) -> list[NewPool]:
        return parse_gecko_new_pools(self.http.get(
            f"{self.BASE}/networks/solana/trending_pools", {"page": 1}))

    def minute_candles(self, pool_address: str, limit: int = 60
                       ) -> list[tuple[int, float]]:
        return parse_gecko_ohlcv(self.http.get(
            f"{self.BASE}/networks/solana/pools/{pool_address}/ohlcv/minute",
            {"aggregate": 1, "limit": limit, "currency": "usd"}))


# ---------------------------------------------------------------------------
# RugCheck
# ---------------------------------------------------------------------------
POOL_ACCOUNT_TYPES = {"AMM", "LOCKER"}


def parse_rugcheck(payload: dict) -> RugReport:
    if not isinstance(payload, dict) or not payload.get("mint"):
        raise FeedError("rugcheck: empty report")
    token = payload.get("token") or {}
    supply = _i(token.get("supply"))
    decimals = _i(token.get("decimals"))
    if supply <= 0:
        raise FeedError("rugcheck: no supply in report")

    pools: set[str] = set()
    for m in payload.get("markets") or []:
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if m.get(k):
                pools.add(m[k])
    for addr, info in (payload.get("knownAccounts") or {}).items():
        if (info or {}).get("type") in POOL_ACCOUNT_TYPES:
            pools.add(addr)

    holders = []
    for h in payload.get("topHolders") or []:
        owner = h.get("owner") or h.get("address")
        if owner:
            holders.append(Holder(owner=owner, pct=_f(h.get("pct")) / 100.0,
                                  insider=bool(h.get("insider"))))

    ext = payload.get("token_extensions") or {}
    dangerous = []
    if ext.get("permanentDelegate"):
        dangerous.append("permanent delegate")
    if ext.get("nonTransferable"):
        dangerous.append("non-transferable")
    state = ext.get("defaultAccountState")
    if state and "frozen" in str(state).lower():
        dangerous.append("accounts frozen by default")
    fee_pct = _f((payload.get("transferFee") or {}).get("pct"))
    if fee_pct > 0:
        dangerous.append(f"transfer fee {fee_pct:g}%")

    creator_tokens = []
    for t in payload.get("creatorTokens") or []:
        mint = t.get("mint") if isinstance(t, dict) else t
        if isinstance(mint, str):
            creator_tokens.append(mint)

    creator_balance = payload.get("creatorBalance")
    return RugReport(
        mint=payload["mint"],
        creator=payload.get("creator"),
        creator_pct=(_i(creator_balance) / supply) if creator_balance is not None else None,
        mint_authority=payload.get("mintAuthority"),
        freeze_authority=payload.get("freezeAuthority"),
        supply_raw=supply,
        decimals=decimals,
        top_holders=tuple(holders),
        pool_owners=frozenset(pools),
        risks=tuple((str(r.get("name", "")), str(r.get("value", "")),
                     str(r.get("level", ""))) for r in payload.get("risks") or []),
        total_holders=payload.get("totalHolders"),
        liquidity_usd=_opt_f(payload.get("totalMarketLiquidity")),
        insiders_detected=_i(payload.get("graphInsidersDetected")),
        rugged=bool(payload.get("rugged")),
        transfer_fee_pct=fee_pct,
        dangerous_extensions=tuple(dangerous),
        creator_tokens=tuple(creator_tokens),
    )


class RugCheck:
    BASE = "https://api.rugcheck.xyz/v1"

    def __init__(self, http: JsonHttp) -> None:
        self.http = http

    def report(self, mint: str) -> RugReport:
        return parse_rugcheck(self.http.get(f"{self.BASE}/tokens/{mint}/report"))


# ---------------------------------------------------------------------------
# Solana JSON-RPC
# ---------------------------------------------------------------------------
class SolanaRpc:
    def __init__(self, http: JsonHttp, url: str) -> None:
        self.http = http
        self.url = url

    def call(self, method: str, params: list) -> Any:
        out = self.http.post(self.url, {"jsonrpc": "2.0", "id": 1,
                                        "method": method, "params": params})
        if not isinstance(out, dict):
            raise FeedError(f"rpc {method}: no response")
        if out.get("error"):
            raise FeedError(f"rpc {method}: {out['error'].get('message', out['error'])}")
        return out.get("result")

    def signatures(self, address: str, limit: int = 1000,
                   before: Optional[str] = None) -> list[dict]:
        opts: dict[str, Any] = {"limit": limit}
        if before:
            opts["before"] = before
        return self.call("getSignaturesForAddress", [address, opts]) or []

    def transaction(self, signature: str) -> Optional[dict]:
        return self.call("getTransaction", [signature, {
            "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
