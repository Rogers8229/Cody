"""The Gambler's entry rule and the contract gate, written once.

Every engine Cody runs on — its own simulator, backtesting.py, vectorbt, and
freqtrade — imports these functions instead of re-typing the rule. If the rule
changes, it changes everywhere, and the cross-checks stay honest.

Each function accepts plain floats *or* array-likes (numpy arrays, pandas
Series / DataFrames) and returns the same kind back. Nothing here imports
numpy or pandas: arrays are handled through their own ``.clip`` and the
element-wise ``&`` / comparison operators.
"""
from __future__ import annotations

from typing import Any

from .config import GamblerConfig, RiskConfig

# Score weights. Changing these changes the strategy: they are constants, not
# config, on purpose, so a parameter sweep cannot quietly overfit them.
W_BUY_PRESSURE = 0.45
W_SURGE = 0.30
W_MOMENTUM = 0.25
SURGE_FULL = 3.0      # a 3x volume surge scores as 1.0
MOMENTUM_FULL = 0.15  # a +15% 5-minute move scores as 1.0


def _clip(x: Any, lo: float, hi: float) -> Any:
    if hasattr(x, "clip"):
        return x.clip(lo, hi)
    return min(max(x, lo), hi)


def _and(*conds: Any) -> Any:
    out = conds[0]
    for c in conds[1:]:
        out = out & c
    if isinstance(out, (bool, int)) and not hasattr(out, "shape"):
        return bool(out)
    return out


def gambler_score(buy_pressure: Any, volume_surge: Any, change_5m: Any) -> Any:
    """0..1 launch-momentum score."""
    surge = _clip(volume_surge / SURGE_FULL, float("-inf"), 1.0)
    momentum = _clip(_clip(change_5m, 0.0, float("inf")) / MOMENTUM_FULL,
                     float("-inf"), 1.0)
    return (W_BUY_PRESSURE * buy_pressure
            + W_SURGE * surge
            + W_MOMENTUM * momentum)


def gambler_entry(buy_pressure: Any, volume_surge: Any, change_5m: Any,
                  age_s: Any, cfg: GamblerConfig,
                  check_age: bool = True) -> Any:
    """True where the Gambler wants in (before risk gates and sizing).

    ``check_age=False`` drops the launch-window test, for venues such as a
    centralised exchange where "seconds since launch" has no meaning.
    """
    conds = [
        buy_pressure >= cfg.min_buy_pressure,
        volume_surge >= cfg.min_volume_surge,
        change_5m >= cfg.min_change_5m,
        gambler_score(buy_pressure, volume_surge, change_5m) >= cfg.min_score,
    ]
    if check_age:
        conds.insert(0, (age_s >= 0) & (age_s <= cfg.launch_window_s))
    return _and(*conds)


def contract_ok(mint_authority_revoked: Any, lp_locked: Any, honeypot: Any,
                top10_holder_pct: Any, liquidity_usd: Any, age_s: Any,
                risk: RiskConfig) -> Any:
    """Vectorisable form of ``risk.ContractGate``: True where the token passes.

    This is a gate, not a score: a False here means no order, at any size.
    """
    conds = [
        top10_holder_pct <= risk.max_top10_holder_pct,
        liquidity_usd >= risk.min_liquidity_usd,
        (age_s >= 0) & (age_s <= risk.max_token_age_s),
    ]
    if risk.require_mint_authority_revoked:
        conds.append(mint_authority_revoked == True)  # noqa: E712 (arrays)
    if risk.require_lp_locked:
        conds.append(lp_locked == True)  # noqa: E712
    if risk.reject_honeypot:
        conds.append(honeypot == False)  # noqa: E712
    return _and(*conds)
