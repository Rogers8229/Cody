"""Plain data types for the night desk.

Feeds turn API responses into these; the Bull, Bear and Judge only ever see
these. Nothing here does I/O, so every decision can be replayed in a test.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNVERIFIED = "UNVERIFIED"


# ---------------------------------------------------------------------------
# What the market shows
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarketView:
    """One token as the market shows it now (its most traded pair)."""

    mint: str
    symbol: str
    name: str
    dex: str
    pair_address: str
    price_usd: float
    liquidity_usd: Optional[float]
    market_cap_usd: Optional[float]
    volume_m5: float
    volume_h1: float
    buys_m5: int
    sells_m5: int
    buys_h1: int
    sells_h1: int
    change_m5: float  # fraction: 0.12 means +12%
    change_h1: float
    pair_created_ts: Optional[float]  # unix seconds
    ts: float  # when this view was fetched

    @property
    def buy_share_m5(self) -> float:
        n = self.buys_m5 + self.sells_m5
        return self.buys_m5 / n if n else 0.0

    def age_s(self, now: float) -> Optional[float]:
        if self.pair_created_ts is None:
            return None
        return max(0.0, now - self.pair_created_ts)


@dataclass(frozen=True)
class NewPool:
    """A pool from a discovery feed."""

    mint: str
    pool_address: str
    dex: str
    created_ts: Optional[float]
    reserve_usd: Optional[float]


@dataclass(frozen=True)
class Holder:
    owner: str
    pct: float  # 0..1 of total supply
    insider: bool = False


@dataclass(frozen=True)
class RugReport:
    """The parts of a RugCheck report the Bear reads."""

    mint: str
    creator: Optional[str]
    creator_pct: Optional[float]  # creator's current holdings, 0..1
    mint_authority: Optional[str]
    freeze_authority: Optional[str]
    supply_raw: int
    decimals: int
    top_holders: tuple[Holder, ...]
    pool_owners: frozenset[str]  # bonding curves, AMMs and lockers
    risks: tuple[tuple[str, str, str], ...]  # (name, value, level)
    total_holders: Optional[int]
    liquidity_usd: Optional[float]
    insiders_detected: int
    rugged: bool
    transfer_fee_pct: float
    dangerous_extensions: tuple[str, ...]
    creator_tokens: tuple[str, ...]

    def has_risk(self, name: str) -> bool:
        return any(r[0].lower() == name.lower() for r in self.risks)

    def holders_excluding_pools(self) -> list[Holder]:
        return [h for h in self.top_holders if h.owner not in self.pool_owners]


# ---------------------------------------------------------------------------
# The first blocks of a launch
# ---------------------------------------------------------------------------
@dataclass
class EarlyTx:
    """One transaction from a token's first blocks."""

    signature: str
    slot: int
    fee_payer: str
    signers: tuple[str, ...]
    is_create: bool
    failed: bool
    credits: dict[str, int] = field(default_factory=dict)  # owner -> raw tokens in
    debits: dict[str, int] = field(default_factory=dict)  # owner -> raw tokens out


@dataclass
class Block0Evidence:
    """Everything the BLOCK0 CHECK needs. ``complete`` is False when any part
    could not be fetched; the check then fails as unverified."""

    mint: str
    creator: Optional[str]
    creation_slot: Optional[int]
    supply_raw: int
    pool_owners: set[str] = field(default_factory=set)
    early_txs: list[EarlyTx] = field(default_factory=list)
    funders: dict[str, Optional[str]] = field(default_factory=dict)
    established: set[str] = field(default_factory=set)  # too active to be fresh
    creator_funder: Optional[str] = None
    holdings_pct: Optional[dict[str, float]] = None  # current share by owner
    smallest_listed_pct: Optional[float] = None  # smallest top-holder share
    complete: bool = True
    problems: list[str] = field(default_factory=list)

    def creator_bought_raw(self) -> int:
        if not self.creator:
            return 0
        return sum(t.credits.get(self.creator, 0)
                   for t in self.early_txs if not t.failed)


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------
@dataclass
class LayerResult:
    layer: int
    name: str
    status: Status
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status is Status.PASS

    def line(self) -> str:
        return f"{self.layer}. {self.name}: {self.status.value} - {self.reason}"


@dataclass
class BullCase:
    mint: str
    symbol: str
    ok: bool
    score: float  # 0..1, how strong the case is
    reasons: list[str]
    volume_spike: Optional[float] = None
    tracked_wallets: list[str] = field(default_factory=list)


@dataclass
class BearVerdict:
    layers: list[LayerResult]
    skipped: list[str] = field(default_factory=list)  # layers not run after a veto

    @property
    def veto(self) -> bool:
        return any(not r.passed for r in self.layers)

    def first_failure(self) -> Optional[LayerResult]:
        for r in self.layers:
            if not r.passed:
                return r
        return None


@dataclass
class JudgeDecision:
    ts: float
    mint: str
    symbol: str
    action: str  # "BUY" | "SKIP"
    size_pct: float
    notional_usd: float
    line: str
    paranoid: bool
    bull: BullCase
    bear: BearVerdict

    @property
    def buy(self) -> bool:
        return self.action == "BUY"


# ---------------------------------------------------------------------------
# The paper book
# ---------------------------------------------------------------------------
@dataclass
class PaperPosition:
    mint: str
    symbol: str
    qty: float
    entry_price: float
    entry_ts: float
    cost_usd: float  # cash that left the book, fees included
    proceeds_usd: float = 0.0  # cash returned by partial sells
    peak_price: float = 0.0
    took_profit: bool = False
    entry_liquidity_usd: Optional[float] = None
    why_bought: str = ""
    qty0: float = 0.0  # tokens bought; cost is shared out by this on sells

    def __post_init__(self) -> None:
        if self.qty0 <= 0:
            self.qty0 = self.qty
        if self.peak_price <= 0:
            self.peak_price = self.entry_price

    def value(self, price: float) -> float:
        return self.qty * price


@dataclass
class TradeRecord:
    ts: float
    side: str  # "BUY" | "SELL"
    mint: str
    symbol: str
    qty: float
    price: float
    notional_usd: float
    fees_usd: float
    why: str
    pnl_usd: Optional[float] = None  # sells only: proceeds minus cost share
    pnl_pct: Optional[float] = None
    closes_position: bool = False
