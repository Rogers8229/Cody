"""Public, keyless data feeds that fill a TokenIntel.

  DexScreener     price, market cap, liquidity, volume, txns, discovery
  GeckoTerminal   one-minute candles for the Quant
  RugCheck        Solana contract and holder forensics
  GoPlus          Base contract, tax, LP and holder forensics
  honeypot.is     Base buy/sell simulation

Every fetch failure is written to ``intel.data_gaps``. The Forensicist treats
an unverified safety check as failed, so a feed outage means REJECT, never BUY.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .intel import TokenIntel

UA = "cody-apex/0.1 (paper trading research)"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
DEAD_ADDRESSES = {"0x000000000000000000000000000000000000dead",
                  "0x0000000000000000000000000000000000000000"}
GECKO_NETWORK = {"solana": "solana", "base": "base"}
GOPLUS_CHAIN = {"base": "8453"}

Fetcher = Callable[[str], Any]


def http_json(url: str, timeout: float = 25.0, retries: int = 2) -> Any:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 403, 404):
                break
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{urllib.parse.urlsplit(url).netloc}: {last}")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


# ---------------------------------------------------------------------------
# DexScreener
# ---------------------------------------------------------------------------
def best_pair(pairs: list[dict], address: str) -> Optional[dict]:
    mine = [p for p in pairs or []
            if p.get("baseToken", {}).get("address", "").lower() == address.lower()]
    if not mine:
        return None
    return max(mine, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)


def apply_pair(intel: TokenIntel, p: dict) -> None:
    intel.symbol = p.get("baseToken", {}).get("symbol") or intel.symbol
    intel.price_usd = float(p.get("priceUsd") or 0)
    intel.market_cap_usd = float(p.get("marketCap") or p.get("fdv") or 0)
    intel.liquidity_usd = float((p.get("liquidity") or {}).get("usd") or 0)
    vol = p.get("volume") or {}
    intel.volume_5m_usd = float(vol.get("m5") or 0)
    intel.volume_1h_usd = float(vol.get("h1") or 0)
    m5 = (p.get("txns") or {}).get("m5") or {}
    intel.buys_5m = int(m5.get("buys") or 0)
    intel.sells_5m = int(m5.get("sells") or 0)
    intel.pair_address = p.get("pairAddress", "")
    intel.pair_created_ms = p.get("pairCreatedAt")
    if intel.pair_created_ms:
        intel.age_min = max(0.0, time.time() - intel.pair_created_ms / 1000.0) / 60.0
    if intel.unique_wallets_15m is None:
        # DexScreener does not expose distinct wallets. Proxy: 5m buys x3 is
        # an upper bound on 15m buyers if the pace held. Flagged as a proxy.
        intel.unique_wallets_15m = intel.buys_5m * 3
        intel.unique_wallets_is_proxy = True
    info = p.get("info") or {}
    intel.socials = [s.get("type", "") for s in info.get("socials") or []]
    intel.sources.append("dexscreener")


def leader_change_5m(chain: str, leader: str, fetch: Fetcher = http_json
                     ) -> Optional[float]:
    try:
        data = fetch(f"https://api.dexscreener.com/tokens/v1/{chain}/{leader}")
        p = best_pair(data if isinstance(data, list) else data.get("pairs", []), leader)
        if p is None:
            return None
        return float((p.get("priceChange") or {}).get("m5") or 0) / 100.0
    except Exception:
        return None


# ---------------------------------------------------------------------------
# GeckoTerminal candles
# ---------------------------------------------------------------------------
def apply_candles(intel: TokenIntel, data: dict) -> None:
    rows = (((data or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    rows = sorted(rows, key=lambda r: r[0])          # API returns newest first
    intel.closes_1m = [float(r[4]) for r in rows]
    intel.volumes_1m = [float(r[5]) for r in rows]
    intel.sources.append("geckoterminal")


# ---------------------------------------------------------------------------
# RugCheck (Solana)
# ---------------------------------------------------------------------------
def apply_rugcheck(intel: TokenIntel, rc: dict, now_s: float) -> None:
    token = rc.get("token") or {}
    supply = float(token.get("supply") or 0)
    intel.mint_frozen = rc.get("mintAuthority") is None
    freeze = rc.get("freezeAuthority")
    exts = rc.get("token_extensions") or {}
    if not isinstance(exts, dict):
        exts = {}

    def ext_on(name: str) -> bool:
        v = exts.get(name)
        if isinstance(v, dict):
            return any(x not in (None, "", SYSTEM_PROGRAM) for k, x in v.items()
                       if k.lower().endswith(("authority", "programid", "delegate")))
        return v not in (None, False, "", SYSTEM_PROGRAM)

    hook = ext_on("transferHook")
    das = exts.get("defaultAccountState")
    frozen_default = isinstance(das, (str, dict)) and "frozen" in str(das).lower()
    intel.honeypot = (bool(freeze) or hook or frozen_default
                      or bool(exts.get("nonTransferable")) or bool(rc.get("rugged")))
    fee = rc.get("transferFee") or {}
    fee_pct = float(fee.get("pct") or 0) / 100.0
    intel.buy_tax = intel.sell_tax = fee_pct
    fee_auth = fee.get("authority")
    intel.owner_controls = (
        fee_auth not in (None, "", SYSTEM_PROGRAM)
        or ext_on("transferFeeConfig") or ext_on("permanentDelegate")
        or ext_on("pausableConfig"))

    # LP: liquidity-weighted share burned or locked across all pools
    tot = locked = 0.0
    for m in rc.get("markets") or []:
        lp = m.get("lp") or {}
        usd = float(lp.get("baseUSD") or 0) + float(lp.get("quoteUSD") or 0)
        tot += usd
        locked += usd * float(lp.get("lpLockedPct") or 0) / 100.0
    if tot > 0:
        intel.lp_locked_pct = locked / tot
        intel.lp_status = "burned_or_locked" if intel.lp_locked_pct >= 0.9 else "unlocked"
    lock_days = []
    for lk in (rc.get("lockers") or {}).values():
        ud = float(lk.get("unlockDate") or 0)
        if ud > 0 and float(lk.get("usdcLocked") or 0) > 0.1 * max(tot, 1):
            lock_days.append((ud - now_s) / 86400.0)
    if lock_days:
        intel.lp_lock_days = min(lock_days)
        if intel.lp_status != "unlocked":
            intel.lp_status = "locked"

    known = rc.get("knownAccounts") or {}
    pool_like = {a for a, v in known.items() if v.get("type") in ("AMM", "LOCKER")}
    holders = [h for h in rc.get("topHolders") or []
               if h.get("owner") not in pool_like and h.get("address") not in pool_like]
    intel.top10_holder_pct = sum(float(h.get("pct") or 0) for h in holders[:10]) / 100.0
    insiders_top5 = sum(1 for h in holders[:5] if h.get("insider"))
    held = sum(float(n.get("currentHolding") or 0) for n in rc.get("insiderNetworks") or [])
    intel.insider_supply_pct = held / supply if supply else None
    intel.insider_clustering = insiders_top5 >= 2

    ct = rc.get("creatorTokens")
    if isinstance(ct, list) and ct:
        rows = [t for t in ct if isinstance(t, dict) and "rugged" in t]
        if rows:
            intel.dev_rugged_before = any(bool(t["rugged"]) for t in rows)
    norm = rc.get("score_normalised")
    intel.external_risk_score = float(norm) if norm is not None else None
    intel.risk_flags = [f"{r.get('level', 'info')}: {r.get('name', '')}"
                        for r in rc.get("risks") or []]
    intel.sources.append("rugcheck")


# ---------------------------------------------------------------------------
# GoPlus + honeypot.is (Base)
# ---------------------------------------------------------------------------
def _flag(d: dict, key: str) -> Optional[bool]:
    v = d.get(key)
    if v in (None, ""):
        return None
    return str(v) == "1"


def apply_goplus(intel: TokenIntel, gp: dict, now_s: float) -> None:
    res = (gp or {}).get("result") or {}
    r = res.get(intel.address.lower()) or next(iter(res.values()), None)
    if not r:
        intel.data_gaps.append("goplus: token not indexed")
        return
    hp = _flag(r, "is_honeypot")
    cant_sell = _flag(r, "cannot_sell_all")
    intel.honeypot = None if hp is None else (hp or bool(cant_sell))
    try:
        intel.buy_tax = float(r["buy_tax"]) if r.get("buy_tax") not in (None, "") else None
        intel.sell_tax = float(r["sell_tax"]) if r.get("sell_tax") not in (None, "") else None
    except ValueError:
        pass
    mintable = _flag(r, "is_mintable")
    intel.mint_frozen = None if mintable is None else not mintable
    ctrl = [_flag(r, k) for k in ("transfer_pausable", "slippage_modifiable",
                                  "personal_slippage_modifiable", "is_blacklisted",
                                  "hidden_owner", "can_take_back_ownership",
                                  "owner_change_balance")]
    known = [c for c in ctrl if c is not None]
    intel.owner_controls = any(known) if known else None

    lp_locked = 0.0
    lock_days = []
    lps = r.get("lp_holders") or []
    for h in lps:
        pct = float(h.get("percent") or 0)
        if str(h.get("address", "")).lower() in DEAD_ADDRESSES:
            lp_locked += pct
        elif str(h.get("is_locked")) == "1":
            lp_locked += pct
            for det in h.get("locked_detail") or []:
                try:
                    end = datetime.fromisoformat(str(det.get("end_time")).replace(
                        "Z", "+00:00")).timestamp()
                    lock_days.append((end - now_s) / 86400.0)
                except ValueError:
                    pass
    if lps:
        intel.lp_locked_pct = min(lp_locked, 1.0)
        intel.lp_status = "unlocked" if lp_locked < 0.9 else (
            "locked" if lock_days else "burned")
        intel.lp_lock_days = min(lock_days) if lock_days else None

    holders = [h for h in r.get("holders") or [] if str(h.get("is_contract")) != "1"
               and str(h.get("address", "")).lower() not in DEAD_ADDRESSES]
    if r.get("holders") is not None:
        intel.top10_holder_pct = sum(float(h.get("percent") or 0) for h in holders[:10])
    same_creator = _flag(r, "honeypot_with_same_creator")
    intel.dev_rugged_before = same_creator
    intel.risk_flags += [f"danger: {k}" for k in ("is_proxy", "external_call")
                         if _flag(r, k)]
    intel.sources.append("goplus")


def apply_honeypot_is(intel: TokenIntel, hp: dict) -> None:
    res = (hp or {}).get("honeypotResult") or {}
    sim = (hp or {}).get("simulationResult") or {}
    if "isHoneypot" in res:
        intel.honeypot = bool(res["isHoneypot"]) or bool(intel.honeypot)
    if "sellTax" in sim:
        st = float(sim["sellTax"]) / 100.0
        intel.sell_tax = st if intel.sell_tax is None else max(intel.sell_tax, st)
    if "buyTax" in sim:
        bt = float(sim["buyTax"]) / 100.0
        intel.buy_tax = bt if intel.buy_tax is None else max(intel.buy_tax, bt)
    intel.sources.append("honeypot.is")


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------
def _try(intel: TokenIntel, label: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception as exc:          # noqa: BLE001 - recorded, never swallowed silently
        intel.data_gaps.append(f"{label}: {exc}")


def build_intel(chain: str, address: str, leaders: dict[str, str] | None = None,
                fetch: Fetcher = http_json, candles: int = 120) -> TokenIntel:
    chain = chain.lower()
    if chain not in ("solana", "base"):
        raise ValueError("chain must be solana or base")
    now_s = time.time()
    intel = TokenIntel(symbol="?", chain=chain, address=address, timestamp=now_iso(),
                       price_usd=0.0, market_cap_usd=0.0, liquidity_usd=0.0)

    def dex() -> None:
        data = fetch(f"https://api.dexscreener.com/tokens/v1/{chain}/{address}")
        pairs = data if isinstance(data, list) else data.get("pairs", [])
        p = best_pair(pairs, address)
        if p is None:
            raise RuntimeError("no pair found")
        apply_pair(intel, p)
    _try(intel, "dexscreener", dex)

    if intel.pair_address:
        _try(intel, "geckoterminal", lambda: apply_candles(intel, fetch(
            f"https://api.geckoterminal.com/api/v2/networks/{GECKO_NETWORK[chain]}"
            f"/pools/{intel.pair_address}/ohlcv/minute?aggregate=1&limit={candles}")))

    if chain == "solana":
        _try(intel, "rugcheck", lambda: apply_rugcheck(intel, fetch(
            f"https://api.rugcheck.xyz/v1/tokens/{address}/report"), now_s))
    else:
        _try(intel, "goplus", lambda: apply_goplus(intel, fetch(
            f"https://api.gopluslabs.io/api/v1/token_security/{GOPLUS_CHAIN[chain]}"
            f"?contract_addresses={address}"), now_s))
        _try(intel, "honeypot.is", lambda: apply_honeypot_is(intel, fetch(
            f"https://api.honeypot.is/v2/IsHoneypot?address={address}&chainID=8453")))

    leader = (leaders or {}).get(chain)
    if leader:
        intel.leader_change_5m = leader_change_5m(chain, leader, fetch)
    return intel


def discover(chains: tuple[str, ...] = ("solana", "base"), fetch: Fetcher = http_json
             ) -> list[tuple[str, str]]:
    """Recently boosted and newly profiled tokens on DexScreener, de-duplicated.
    Boosts are paid promotion: discovery only, never a signal."""
    seen: dict[tuple[str, str], None] = {}
    for url in ("https://api.dexscreener.com/token-boosts/latest/v1",
                "https://api.dexscreener.com/token-profiles/latest/v1",
                "https://api.dexscreener.com/token-boosts/top/v1"):
        try:
            rows = fetch(url)
        except Exception:
            continue
        for r in rows if isinstance(rows, list) else []:
            c, a = r.get("chainId"), r.get("tokenAddress")
            if c in chains and a:
                seen.setdefault((c, a), None)
    return list(seen)


def batch_pairs(chain: str, addresses: list[str], fetch: Fetcher = http_json
                ) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(addresses), 30):
        chunk = addresses[i:i + 30]
        try:
            data = fetch(f"https://api.dexscreener.com/tokens/v1/{chain}/" + ",".join(chunk))
        except Exception:
            continue
        pairs = data if isinstance(data, list) else data.get("pairs", [])
        for a in chunk:
            p = best_pair(pairs, a)
            if p:
                out[a] = p
    return out
