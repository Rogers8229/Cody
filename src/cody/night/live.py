"""LiveFeeds: the real data sources behind the night session, with caching.

The session asks for coins, prices, candles, rug reports and block-0
evidence; this class decides where each comes from and how long an answer is
good for. Swap it for a fake in tests and the session cannot tell.
"""
from __future__ import annotations

import time
from typing import Optional

from ..config import NightConfig
from .block0 import gather_block0_evidence, holdings_from_report
from .feeds import QUOTE_MINTS, DexScreener, GeckoTerminal, RugCheck, SolanaRpc
from .http import FeedError, JsonHttp
from .models import Block0Evidence, MarketView, RugReport
from .watch import WatchEntry


class LiveFeeds:
    RUG_TTL_S = 180.0
    UNVERIFIED_RETRY_S = 600.0

    def __init__(self, cfg: NightConfig, http: Optional[JsonHttp] = None,
                 clock=time.time) -> None:
        self.cfg = cfg
        self.http = http or JsonHttp()
        self.clock = clock
        self.dex = DexScreener(self.http)
        self.gecko = GeckoTerminal(self.http)
        self.rug = RugCheck(self.http)
        self.rpc = SolanaRpc(self.http, cfg.rpc_url)
        self._rug_cache: dict[str, tuple[float, RugReport]] = {}
        self._block0_cache: dict[str, tuple[float, Block0Evidence]] = {}
        self._wallet_last_sig: dict[str, str] = {}
        self.errors: list[str] = []

    # -- discovery ---------------------------------------------------------
    def discover(self, now: float) -> list[WatchEntry]:
        found: dict[str, WatchEntry] = {}
        for name, fetch in (("gecko-new", lambda: self.gecko.new_pools(1)),
                            ("gecko-trending", self.gecko.trending_pools)):
            try:
                for p in fetch():
                    found.setdefault(p.mint, WatchEntry(
                        p.mint, now, name, p.pool_address, p.reserve_usd,
                        p.created_ts))
            except FeedError as exc:
                self._note(f"{name}: {exc}")
        try:
            for mint in self.dex.latest_solana_tokens():
                found.setdefault(mint, WatchEntry(mint, now, "dexscreener"))
        except FeedError as exc:
            self._note(f"dexscreener: {exc}")
        return list(found.values())

    def tracked_buys(self, wallets: list[str], now: float
                     ) -> list[tuple[str, str, float]]:
        """(mint, wallet, when) for every new token buy by a tracked wallet."""
        out: list[tuple[str, str, float]] = []
        for wallet in wallets:
            try:
                sigs = self.rpc.signatures(wallet, limit=10)
            except FeedError as exc:
                self._note(f"wallet {wallet[:6]}: {exc}")
                continue
            if not sigs:
                continue
            last = self._wallet_last_sig.get(wallet)
            self._wallet_last_sig[wallet] = sigs[0]["signature"]
            for s in sigs:
                if s["signature"] == last:
                    break
                when = float(s.get("blockTime") or now)
                if s.get("err") is not None or now - when > 900:
                    continue
                try:
                    tx = self.rpc.transaction(s["signature"])
                except FeedError as exc:
                    self._note(f"wallet {wallet[:6]} tx: {exc}")
                    continue
                for mint in _tokens_bought(tx or {}, wallet):
                    out.append((mint, wallet, when))
        return out

    # -- market data -------------------------------------------------------
    def markets(self, mints: list[str], now: float) -> dict[str, MarketView]:
        try:
            return self.dex.markets(mints, now)
        except FeedError as exc:
            self._note(f"prices: {exc}")
            return {}

    def minute_candles(self, pool: str) -> Optional[list[tuple[int, float]]]:
        try:
            return self.gecko.minute_candles(pool, limit=self.cfg.volume_lookback_min + 5)
        except FeedError as exc:
            self._note(f"candles: {exc}")
            return None

    def rug_report(self, mint: str) -> RugReport:
        now = self.clock()
        hit = self._rug_cache.get(mint)
        if hit and now - hit[0] < self.RUG_TTL_S:
            return hit[1]
        report = self.rug.report(mint)  # FeedError goes to the caller
        self._rug_cache[mint] = (now, report)
        return report

    def block0(self, mint: str, rug: Optional[RugReport],
               pools: list[str]) -> Block0Evidence:
        """Launch facts never change, so they are read once a night. Who
        still holds what does change: that comes from the latest report."""
        now = self.clock()
        hit = self._block0_cache.get(mint)
        if hit and (hit[1].complete or now - hit[0] < self.UNVERIFIED_RETRY_S):
            ev = hit[1]
        else:
            ev = gather_block0_evidence(self.rpc, mint, self.cfg, rug, pools)
            self._block0_cache[mint] = (now, ev)
        if rug is not None and ev.complete:
            ev.holdings_pct, ev.smallest_listed_pct = holdings_from_report(rug)
        return ev

    def health(self) -> dict:
        return {"api_calls": self.http.calls, "api_failures": self.http.failures,
                "recent_errors": self.errors[-5:]}

    def _note(self, msg: str) -> None:
        self.errors.append(msg)
        del self.errors[:-50]


def _tokens_bought(tx: dict, wallet: str) -> list[str]:
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    for rows, into in ((meta.get("preTokenBalances"), before),
                       (meta.get("postTokenBalances"), after)):
        for b in rows or []:
            if b.get("owner") != wallet or b.get("mint") in QUOTE_MINTS:
                continue
            amount = int((b.get("uiTokenAmount") or {}).get("amount") or 0)
            into[b["mint"]] = into.get(b["mint"], 0) + amount
    return [m for m, a in after.items() if a > before.get(m, 0)]
