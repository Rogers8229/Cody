"""Where the Finder gets new coins from.

`MigrationFeed` reads pump.fun graduations straight from the chain. Every coin
that completes its bonding curve is migrated to a PumpSwap pool by one
migration authority wallet, so that wallet's transactions are a list of new
pools as they open, with the coin's mint in each one. That is far closer to
"scan every new pair" than DexScreener's profile lists, which change a few
times an hour.

It needs a keyed RPC: one getSignaturesForAddress call per poll, plus one
getTransaction per new migration (~35 an hour).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .solana import RpcError, SolanaRPC

PUMP_MIGRATION_AUTHORITY = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
QUOTES = {WSOL, USDC}


@dataclass
class MigrationFeed:
    rpc: SolanaRPC
    authority: str = PUMP_MIGRATION_AUTHORITY
    backfill: int = 20            # on a fresh start, read only the newest N
    last_sig: Optional[str] = None
    seen_sigs: list = field(default_factory=list)

    def poll(self) -> list[str]:
        """Mints migrated since the last poll, oldest first."""
        params: dict = {"limit": 100 if self.last_sig else self.backfill}
        if self.last_sig:
            params["until"] = self.last_sig
        sigs = self.rpc.call("getSignaturesForAddress", [self.authority, params])
        if not sigs:
            return []
        self.last_sig = sigs[0]["signature"]
        mints: list[str] = []
        for s in reversed(sigs):                 # oldest first
            if s.get("err") or s["signature"] in self.seen_sigs:
                continue
            self.seen_sigs.append(s["signature"])
            try:
                tx = self.rpc.call("getTransaction", [s["signature"], {
                    "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
            except RpcError:
                continue
            for m in mints_in(tx):
                if m not in mints:
                    mints.append(m)
        self.seen_sigs = self.seen_sigs[-500:]
        return mints


def mints_in(tx: Optional[dict]) -> list[str]:
    """Non-quote mints a migration transaction touched."""
    if not tx or not tx.get("meta"):
        return []
    out: list[str] = []
    for b in tx["meta"].get("postTokenBalances") or []:
        m = b.get("mint")
        if m and m not in QUOTES and m not in out:
            out.append(m)
    return out
