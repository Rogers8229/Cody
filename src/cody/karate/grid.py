"""Grid arithmetic for the Karate bot. Pure functions, no I/O.

Two rules carry the strategy:

* volatility is measured as a *percentage* of price (ATR / close), so the grid
  behaves the same on a $60 coin and a $60,000 coin;
* the step between levels is never thinner than two exchange fees plus a
  minimum edge, because a round trip that cannot pay its fees loses money
  every time it "wins".
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Sequence

# ccxt precision modes (ccxt.DECIMAL_PLACES, SIGNIFICANT_DIGITS, TICK_SIZE)
DECIMAL_PLACES, SIGNIFICANT_DIGITS, TICK_SIZE = 2, 3, 4

Candle = Sequence[float]  # [timestamp_ms, open, high, low, close, volume]


def timeframe_seconds(timeframe: str) -> int:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return int(timeframe[:-1]) * units[timeframe[-1]]


def atr_pct(candles: Sequence[Candle], period: int) -> float | None:
    """Average true range of the last `period` candles, as a fraction of the
    last close. Pass closed candles only. None when there is too little data."""
    if period < 1 or len(candles) < period + 1:
        return None
    rows = candles[-(period + 1):]
    total = 0.0
    for prev, cur in zip(rows, rows[1:]):
        high, low, prev_close = float(cur[2]), float(cur[3]), float(prev[4])
        total += max(high - low, abs(high - prev_close), abs(low - prev_close))
    last_close = float(rows[-1][4])
    return (total / period) / last_close if last_close > 0 else None


def grid_step(atr: float | None, cfg: Any) -> float:
    """Distance between grid levels as a fraction of price: volatility times
    atr_multiplier, clamped to [two fees + edge, max_step_pct]."""
    floor = cfg.step_floor
    if atr is None:
        return floor
    return min(cfg.max_step_pct, max(floor, atr * cfg.atr_multiplier))


def level_price(anchor: float, step: float, level: int) -> float:
    """Price of buy level `level` (1 = nearest) under `anchor`. A lot bought at
    level n takes profit one step up, at level n-1."""
    return anchor / (1.0 + step) ** level


def _snap(x: float, tick: float, rounding: Callable[[float], int]) -> float:
    if not tick or tick <= 0:
        return float(x)
    n = x / tick
    nearest = round(n)
    whole = nearest if abs(n - nearest) < 1e-9 else rounding(n)
    return float(Decimal(int(whole)) * Decimal(repr(float(tick))))


def floor_to(x: float, tick: float) -> float:
    """Round down to a multiple of tick (amounts, buy prices)."""
    return _snap(x, tick, math.floor)


def ceil_to(x: float, tick: float) -> float:
    """Round up to a multiple of tick (take-profit prices: never below target)."""
    return _snap(x, tick, math.ceil)


def tick_size(precision: Any, mode: int, reference: float) -> float | None:
    """Turn a ccxt precision value into a tick size, whatever the mode."""
    if precision is None:
        return None
    if mode == DECIMAL_PLACES:
        return 10.0 ** -int(precision)
    if mode == SIGNIFICANT_DIGITS:
        if not reference or reference <= 0:
            return None
        return 10.0 ** (math.floor(math.log10(abs(reference))) - int(precision) + 1)
    return float(precision)  # TICK_SIZE


@dataclass(frozen=True)
class MarketRules:
    price_tick: float
    amount_step: float
    min_amount: float
    min_cost: float

    @classmethod
    def from_market(cls, market: dict, precision_mode: int, ref_price: float,
                    ref_amount: float = 1.0) -> "MarketRules":
        prec = market.get("precision") or {}
        limits = market.get("limits") or {}
        return cls(
            price_tick=tick_size(prec.get("price"), precision_mode, ref_price) or 1e-8,
            amount_step=tick_size(prec.get("amount"), precision_mode, ref_amount) or 1e-8,
            min_amount=float((limits.get("amount") or {}).get("min") or 0.0),
            min_cost=float((limits.get("cost") or {}).get("min") or 0.0),
        )


def round_trip_profit(order_size: float, step: float, fee_pct: float) -> float:
    """Quote currency kept by one full round trip at `step`, after a fee on
    both fills."""
    return order_size * ((1 - fee_pct) ** 2 * (1 + step) - 1)


def stop_loss_cost(order_size: float, stop_pct: float, fee_pct: float) -> float:
    """Quote currency lost when one lot is stopped out, fees included."""
    return order_size * (1 - (1 - fee_pct) ** 2 * (1 - stop_pct))


def economics(cfg: Any) -> dict[str, float]:
    """What one trade can make and lose with these settings. Printed by
    `cody karate doctor` so the arithmetic is on screen before any order."""
    order = cfg.order_size
    lo, hi = cfg.step_floor, cfg.max_step_pct
    trip_lo = round_trip_profit(order, lo, cfg.fee_pct)
    trip_hi = round_trip_profit(order, hi, cfg.fee_pct)
    stop = stop_loss_cost(order, cfg.stop_loss_pct, cfg.fee_pct)
    return {
        "order_size": order,
        "step_lo": lo,
        "step_hi": hi,
        "trip_lo": trip_lo,
        "trip_hi": trip_hi,
        "stop_cost": stop,
        "trips_per_stop_lo": stop / trip_hi if trip_hi > 0 else math.inf,
        "trips_per_stop_hi": stop / trip_lo if trip_lo > 0 else math.inf,
        "max_lots": min(cfg.buy_levels,
                        int(cfg.max_position_pct / cfg.order_pct + 1e-9)),
        "trips_for_10x": 9 * cfg.capital / trip_hi if trip_hi > 0 else math.inf,
    }
