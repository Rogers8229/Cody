"""Plain data objects for the event desk. No I/O here."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Optional


class NoticeKind(str, Enum):
    DELIST = "delist"            # spot delisting / end of trading support
    PERP_DELIST = "perp_delist"  # futures contract removed
    WARNING = "warning"          # monitoring tag / investment warning
    OTHER = "other"              # pair removal, maintenance, unrelated


@dataclass(frozen=True)
class RawNotice:
    exchange: str
    notice_id: str
    title: str
    url: str
    published_ts: Optional[float]  # unix seconds, None if the source omits it


@dataclass
class Notice:
    exchange: str
    notice_id: str
    title: str
    url: str
    published_ts: Optional[float]
    kind: NoticeKind
    coins: list[str] = field(default_factory=list)
    removal_ts: Optional[float] = None
    seen_ts: Optional[float] = None

    @property
    def key(self) -> str:
        return f"{self.exchange}:{self.notice_id}"

    @property
    def tradeable_kind(self) -> bool:
        return self.kind in (NoticeKind.DELIST, NoticeKind.PERP_DELIST)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["kind"] = self.kind.value
        return d


@dataclass(frozen=True)
class Liquidation:
    """One forced order. `side` is the side of the forced order itself:
    SELL means a long was liquidated, BUY means a short was."""

    symbol: str
    side: str
    price: float
    qty: float
    ts: float

    @property
    def usd(self) -> float:
        return self.price * self.qty

    @property
    def liquidated(self) -> str:
        return "longs" if self.side == "SELL" else "shorts"


@dataclass
class Cluster:
    symbol: str
    side: str  # forced-order side, as in Liquidation
    start_ts: float
    end_ts: float
    usd: float = 0.0
    count: int = 0
    first_price: float = 0.0
    extreme_price: float = 0.0
    last_price: float = 0.0

    @property
    def liquidated(self) -> str:
        return "longs" if self.side == "SELL" else "shorts"

    @property
    def fade_direction(self) -> str:
        """The snap-back trade: longs flushed -> buy, shorts flushed -> sell."""
        return "long" if self.side == "SELL" else "short"

    def add(self, liq: Liquidation) -> None:
        if self.count == 0:
            self.first_price = self.extreme_price = liq.price
        if self.side == "SELL":
            self.extreme_price = min(self.extreme_price, liq.price)
        else:
            self.extreme_price = max(self.extreme_price, liq.price)
        self.last_price = liq.price
        self.usd += liq.usd
        self.count += 1
        self.end_ts = max(self.end_ts, liq.ts)


@dataclass
class CascadeVerdict:
    cluster: Cluster
    passed: bool
    pre_move: Optional[float]   # signed move against the liquidated side
    trend: Optional[str]        # "up" / "down" / None if unknown
    reasons: list[str] = field(default_factory=list)
