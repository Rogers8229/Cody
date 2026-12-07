"""Bankroll rules for the $150 desk: tiers, reserve, survival mode, compounding.

Like Cody's ``fixed_fraction_size``, nothing here takes the last trade's result
as an argument. Size depends on the bankroll and the setup, never on a streak.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import BankrollCfg, Tier


@dataclass(frozen=True)
class Sizing:
    tier: Optional[str]
    size_usd: float
    reason: str
    mode: str                 # normal | compounding | survival
    sizing_base_usd: float
    reserve_usd: float
    available_usd: float


def mode_for(balance: float, cfg: BankrollCfg) -> str:
    if balance < cfg.survival_below_usd:
        return "survival"
    if balance >= cfg.compounding_threshold_usd:
        return "compounding"
    return "normal"


def sizing_base(balance: float, cfg: BankrollCfg) -> float:
    """Tiers are a % of the starting $150 until the bankroll reaches the
    compounding threshold ($300); from there they are a % of the live bankroll."""
    return balance if balance >= cfg.compounding_threshold_usd else cfg.start_usd


def pick_tier(win_probability: float, rug_risk: float, cfg: BankrollCfg,
              survival: bool = False) -> Optional[Tier]:
    tiers = cfg.tiers[:1] if survival else cfg.tiers
    for t in tiers:
        if win_probability >= t.min_win_probability and rug_risk < t.max_rug_risk:
            return t
    return None


def size_position(win_probability: Optional[float], rug_risk: float,
                  balance: float, cash: float, cfg: BankrollCfg) -> Sizing:
    mode = mode_for(balance, cfg)
    base = sizing_base(balance, cfg)
    reserve = round(cfg.reserve_pct * base, 2)
    available = round(max(0.0, cash - reserve), 2)

    def no(reason: str) -> Sizing:
        return Sizing(None, 0.0, reason, mode, base, reserve, available)

    if win_probability is None:
        return no("no win probability (not enough price history)")
    if win_probability < cfg.min_win_probability:
        return no(f"win probability {win_probability:.1f}% < floor "
                  f"{cfg.min_win_probability:.0f}%")
    if rug_risk > cfg.max_rug_risk:
        return no(f"rug risk {rug_risk:.0f} > {cfg.max_rug_risk:.0f}")
    tier = pick_tier(win_probability, rug_risk, cfg, survival=(mode == "survival"))
    if tier is None:
        extra = " (survival mode: Tier 1 only)" if mode == "survival" else ""
        return no("no tier matches win probability / rug risk" + extra)
    size = round(tier.pct * base, 2)
    if mode == "survival":
        size = min(size, cfg.survival_max_position_usd)
    if size > available:
        return no(f"{tier.name} needs ${size:.2f} but only ${available:.2f} "
                  f"is free above the ${reserve:.2f} reserve")
    return Sizing(tier.name, size, f"{tier.name} at {tier.pct:.0%} of "
                  f"${base:.2f}", mode, base, reserve, available)
