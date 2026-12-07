"""TokenIntel: everything the six agents are allowed to see about one token.

Optional fields are ``None`` when the data could not be obtained. The agents
treat ``None`` explicitly: a safety check that cannot be verified is never
counted as passed.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Optional


@dataclass
class TokenIntel:
    symbol: str
    chain: str                      # "solana" | "base"
    address: str
    timestamp: str                  # ISO-8601 UTC
    price_usd: float
    market_cap_usd: float
    liquidity_usd: float
    volume_5m_usd: float = 0.0
    volume_1h_usd: float = 0.0
    buys_5m: int = 0
    sells_5m: int = 0
    pair_address: str = ""
    pair_created_ms: Optional[int] = None
    age_min: Optional[float] = None             # minutes since the pool opened

    # Scout
    unique_wallets_15m: Optional[int] = None
    unique_wallets_is_proxy: bool = False

    # Quant: 1-minute candles, oldest first
    closes_1m: list[float] = field(default_factory=list)
    volumes_1m: list[float] = field(default_factory=list)
    whale_buys_5m: Optional[int] = None
    leader_change_5m: Optional[float] = None    # fraction, e.g. -0.06

    # Forensicist
    honeypot: Optional[bool] = None             # can sells be blocked?
    buy_tax: Optional[float] = None             # fraction
    sell_tax: Optional[float] = None
    mint_frozen: Optional[bool] = None          # supply can no longer grow
    owner_controls: Optional[bool] = None       # pause / change fees / blacklist
    lp_status: Optional[str] = None             # burned | locked | burned_or_locked | unlocked
    lp_locked_pct: Optional[float] = None       # fraction of pool liquidity
    lp_lock_days: Optional[float] = None        # shortest remaining lock, if known
    top10_holder_pct: Optional[float] = None    # excl. pools, lockers, CEX
    insider_clustering: Optional[bool] = None
    insider_supply_pct: Optional[float] = None
    dev_rugged_before: Optional[bool] = None
    external_risk_score: Optional[float] = None  # third-party, 0 good .. 100 bad
    risk_flags: list[str] = field(default_factory=list)

    # Oracle
    x_mentions_1h: Optional[int] = None
    mention_velocity: Optional[float] = None
    influencer_tier: Optional[int] = None
    top_influencers: list[str] = field(default_factory=list)
    narrative: Optional[str] = None
    narrative_alignment: Optional[float] = None
    sentiment_polarity: Optional[float] = None
    socials: list[str] = field(default_factory=list)

    sources: list[str] = field(default_factory=list)
    data_gaps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TokenIntel":
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown TokenIntel fields: {sorted(unknown)}")
        return cls(**d)

    def merge_sentiment(self, s: dict[str, Any]) -> None:
        allowed = {"x_mentions_1h", "mention_velocity", "influencer_tier",
                   "top_influencers", "narrative", "narrative_alignment",
                   "sentiment_polarity", "unique_wallets_15m", "whale_buys_5m"}
        unknown = set(s) - allowed
        if unknown:
            raise ValueError(f"sentiment file has unknown keys: {sorted(unknown)}")
        for k, v in s.items():
            setattr(self, k, v)
        if "unique_wallets_15m" in s:
            self.unique_wallets_is_proxy = False
        self.sources.append("manual-sentiment")
