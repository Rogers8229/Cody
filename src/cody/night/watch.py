"""The watchlist and the cheap first look.

Thousands of coins pass through a night ("it scanned 2,616 pairs"). Only a
few deserve the expensive checks, so every coin first gets a free look at
numbers the price feed already has.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..config import NightConfig
from .models import MarketView


@dataclass
class WatchEntry:
    mint: str
    first_seen: float
    source: str
    pool: Optional[str] = None
    reserve_usd: Optional[float] = None
    created_ts: Optional[float] = None
    tracked_by: list[str] = field(default_factory=list)
    last_volume_h1: float = 0.0


def first_look(mv: MarketView, cfg: NightConfig, now: float,
               created_ts: Optional[float] = None) -> Optional[str]:
    """Why a coin is not worth a deep check right now, or None if it is."""
    age = mv.age_s(now)
    if age is None and created_ts is not None:
        age = max(0.0, now - created_ts)
    if age is None:
        return "age unknown"
    if age < cfg.min_age_min * 60:
        return "too new: the first blocks belong to the snipers"
    if age > cfg.max_age_h * 3600:
        return "too old"
    cap = mv.market_cap_usd
    if cap is None or not cfg.min_market_cap_usd <= cap <= cfg.max_market_cap_usd:
        return "market cap out of range"
    if mv.volume_h1 < cfg.min_volume_h1_usd:
        return "quiet"
    if mv.buys_m5 + mv.sells_m5 < 10:
        return "few trades in 5m"
    if mv.buy_share_m5 < cfg.min_buy_share:
        return "sellers in control"
    if mv.change_m5 <= cfg.min_change_m5:
        return "not rising"
    return None


def prune(watch: dict[str, WatchEntry], now: float, cfg: NightConfig,
          keep: set[str], max_size: int = 400) -> None:
    """Drop coins that have had their chance; keep held and tracked ones."""
    for mint, e in list(watch.items()):
        if mint in keep or e.tracked_by:
            continue
        if now - e.first_seen > cfg.watch_hours * 3600:
            del watch[mint]
    if len(watch) > max_size:
        def rank(e: WatchEntry) -> tuple:
            # a coin found in the last 10 minutes and not yet priced gets its
            # first look; without this a full list never admits a new coin
            new = e.last_volume_h1 == 0.0 and now - e.first_seen < 600
            return (e.mint in keep or bool(e.tracked_by), new, e.last_volume_h1)
        for e in sorted(watch.values(), key=rank, reverse=True)[max_size:]:
            del watch[e.mint]
