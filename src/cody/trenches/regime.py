"""The regime switchboard: read the market's mood from BTC's daily chart.

Each UTC day, using only closed daily candles, BTC is labelled:

    trend_up     price above a rising 50-day average
    trend_down   price below a falling 50-day average
    range        anything else, or the price crossed its average >= 4 times
                 in 20 days (chop)
    high_vol     the day's high-low range is more than 2x its 30-day norm
                 (overrides the others for that day)

Separately, every hour: a crisis flag when BTC falls 6% in 4 hours or 10% in
24 hours. A crisis pauses new entries for a while; it never closes positions
(their stops do that).

Each bot has one multiplier per regime and side (see bots.py). The regime
changes which bots are on; open trades keep their stops and exits.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .indicators import crosses, pct_change, resample, shift, sma, to_hourly

TREND_UP, RANGE, TREND_DOWN, HIGH_VOL = 0, 1, 2, 3
NAMES = ("trend_up", "range", "trend_down", "high_vol")


@dataclass
class Regime:
    code: np.ndarray            # [T] int8, regime for a decision at each hour's close
    crisis: np.ndarray          # [T] bool, BTC crash bar
    btc_above_100d: np.ndarray  # [T] bool, rotator filter
    daily_code: np.ndarray      # [days] int8
    daily_end: np.ndarray       # [days] row index of the hour completing each day

    def name(self, t: int) -> str:
        return NAMES[int(self.code[t])]


def classify_daily(C: np.ndarray, H: np.ndarray, L: np.ndarray,
                   ma_days: int = 50, slope_days: int = 5,
                   cross_days: int = 20, max_crosses: int = 4,
                   vol_mult: float = 2.0, vol_days: int = 30) -> np.ndarray:
    ma = sma(C, ma_days)
    with np.errstate(divide="ignore", invalid="ignore"):
        slope = ma / shift(ma, slope_days) - 1.0
        rng = (H - L) / C
    norm = shift(sma(rng, vol_days), 1)
    n_cross = crosses(C, ma, cross_days)
    code = np.full(len(C), RANGE, dtype=np.int8)
    with np.errstate(invalid="ignore"):
        code[(C > ma) & (slope > 0)] = TREND_UP
        code[(C < ma) & (slope < 0)] = TREND_DOWN
        code[n_cross >= max_crosses] = RANGE
        code[rng > vol_mult * norm] = HIGH_VOL
    code[np.isnan(ma)] = RANGE
    return code


def compute_regime(hours: np.ndarray, o: np.ndarray, h: np.ndarray,
                   l: np.ndarray, c: np.ndarray, v: np.ndarray,
                   crisis_4h: float = -0.06, crisis_24h: float = -0.10,
                   **daily_kw) -> Regime:
    """o/h/l/c/v are BTC's 1h series (1-D)."""
    T = len(hours)
    end, O, H, L, C, V = resample(hours, o, h, l, c, v, 24)
    daily = classify_daily(C, H, L, **daily_kw)
    hourly = to_hourly(daily.astype(float), end, T, ffill=True)
    code = np.where(np.isnan(hourly), RANGE, hourly).astype(np.int8)
    with np.errstate(invalid="ignore"):
        crisis = (pct_change(c, 4) <= crisis_4h) | (pct_change(c, 24) <= crisis_24h)
        above = (C > sma(C, 100)).astype(float)
    above[np.isnan(sma(C, 100))] = np.nan
    a_h = to_hourly(above, end, T, ffill=True)
    return Regime(code=code, crisis=np.nan_to_num(crisis, nan=0).astype(bool),
                  btc_above_100d=a_h == 1.0, daily_code=daily, daily_end=end)
