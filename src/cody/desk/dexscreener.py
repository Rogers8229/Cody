"""DexScreener client: where the paper desk's Finder looks for new pairs.

Free endpoints, no key. Limits: 60 req/min for the profile feeds, 300 req/min
for pair lookups. The client spaces its calls to stay under both.

Discovery is the weak spot of a free setup. DexScreener has no "every new
pair" feed; the closest are the latest token profiles and community takeovers.
Boosts (paid promotion) are deliberately not used: that would be the desk
buying because a coin is trending, which the prompt forbids.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

BASE = "https://api.dexscreener.com"
# A generic client name: the API's firewall refuses Python's default one.
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; paper-desk/0.1)",
           "Accept": "application/json"}


class DexError(RuntimeError):
    pass


@dataclass
class DexScreener:
    min_interval_s: float = 1.1
    timeout_s: float = 20.0
    retries: int = 3
    _last: float = field(default=0.0, init=False)

    def _get(self, path: str) -> Any:
        delay = 2.0
        for attempt in range(self.retries + 1):
            wait = self._last + self.min_interval_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            req = urllib.request.Request(BASE + path, headers=HEADERS)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise DexError(f"{path}: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise DexError(f"{path}: {exc}") from exc
        raise DexError(f"{path}: retries exhausted")

    def new_solana_tokens(self) -> list[str]:
        """Token addresses from the newest profiles and community takeovers."""
        out: list[str] = []
        for path in ("/token-profiles/latest/v1",
                     "/community-takeovers/latest/v1"):
            try:
                rows = self._get(path)
            except DexError:
                continue
            for r in rows or []:
                if r.get("chainId") == "solana" and r.get("tokenAddress"):
                    if r["tokenAddress"] not in out:
                        out.append(r["tokenAddress"])
        return out

    def pairs_for_tokens(self, tokens: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(tokens), 30):
            chunk = ",".join(tokens[i:i + 30])
            rows = self._get(f"/tokens/v1/solana/{chunk}")
            out.extend(rows or [])
        return out

    def pairs(self, pair_addresses: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(pair_addresses), 30):
            chunk = ",".join(pair_addresses[i:i + 30])
            data = self._get(f"/latest/dex/pairs/solana/{chunk}")
            out.extend((data or {}).get("pairs") or [])
        return out


def main_pair(pairs: list[dict], mint: str) -> Optional[dict]:
    """The deepest pool where `mint` is the base token."""
    own = [p for p in pairs if p.get("chainId") == "solana"
           and (p.get("baseToken") or {}).get("address") == mint]
    if not own:
        return None
    return max(own, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0.0)


def pair_fields(p: dict, now_ms: float) -> dict:
    """The DexScreener fields the Finder and Judge read, with safe defaults."""
    tx = (p.get("txns") or {}).get("h1") or {}
    tx24 = (p.get("txns") or {}).get("h24") or {}
    buys, sells = tx.get("buys", 0) or 0, tx.get("sells", 0) or 0
    liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
    vol1h = float((p.get("volume") or {}).get("h1") or 0.0)
    created = p.get("pairCreatedAt")
    return {
        "pair": p.get("pairAddress"),
        "dex": p.get("dexId"),
        "symbol": "$" + ((p.get("baseToken") or {}).get("symbol") or "?"),
        "price": float(p.get("priceUsd") or 0.0),
        "liquidity_usd": liq,
        "age_s": (now_ms - created) / 1000.0 if created else float("inf"),
        "buy_pressure": buys / (buys + sells) if buys + sells else 0.0,
        "vol_liq_ratio": vol1h / liq if liq else 0.0,
        "buyers_24h": int(tx24.get("buys", 0) or 0),
        "change_1h": float((p.get("priceChange") or {}).get("h1") or 0.0) / 100.0,
    }
