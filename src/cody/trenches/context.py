"""Shared, precomputed market state for all bots: one pass over the panel.

Everything here is causal (row t uses rows <= t) and computed once, so seven
bots reading the same ATR or the same liquidity ranking cannot disagree.
"""
from __future__ import annotations

from functools import cached_property

import numpy as np
import pandas as pd

from .data import Panel
from .indicators import atr, resample, rolling_sum, to_hourly
from .regime import Regime, compute_regime


class Ctx:
    def __init__(self, panel: Panel):
        self.p = panel
        self.T, self.N = panel.T, panel.N
        self.o, self.h, self.l, self.c = panel.open, panel.high, panel.low, panel.close
        self.qv = panel.qvol
        self._bars: dict[int, tuple] = {}

    # ------------------------------------------------------------------
    @cached_property
    def atr(self) -> np.ndarray:
        """1h ATR(14)."""
        return atr(self.h, self.l, self.c, 14)

    def bars(self, k: int):
        """k-hour candles (end_idx, O, H, L, C, quote-volume), cached."""
        if k not in self._bars:
            self._bars[k] = resample(self.p.hours, self.o, self.h, self.l,
                                     self.c, self.qv, k)
        return self._bars[k]

    def hourly(self, values: np.ndarray, k: int, ffill: bool = True) -> np.ndarray:
        end = self.bars(k)[0]
        return to_hourly(values, end, self.T, ffill=ffill)

    # ------------------------------------------------------------------
    @cached_property
    def regime(self) -> Regime:
        j = self.p.col("BTCUSDT")
        return compute_regime(self.p.hours, self.o[:, j], self.h[:, j],
                              self.l[:, j], self.c[:, j], self.qv[:, j])

    @cached_property
    def vol30d(self) -> np.ndarray:
        """Trailing 30-day quote volume (USDT); needs 24 of the 30 days."""
        return rolling_sum(self.qv, 720, min_periods=576)

    @cached_property
    def vol24h(self) -> np.ndarray:
        return rolling_sum(self.qv, 24, min_periods=20)

    @cached_property
    def rank(self) -> np.ndarray:
        """Liquidity rank by trailing 30-day volume: 1 = most traded coin at
        that hour. inf where a coin is not tradeable (too new, gap, delisted)."""
        live = ~np.isnan(self.c)
        r = pd.DataFrame(np.where(live, self.vol30d, np.nan)).rank(
            axis=1, ascending=False, method="first").to_numpy()
        return np.where(np.isnan(r), np.inf, r)

    @cached_property
    def last_valid(self) -> np.ndarray:
        """Last row with data for each coin (delisting = data ends)."""
        ok = ~np.isnan(self.c)
        idx = np.where(ok.any(axis=0), self.T - 1 - np.argmax(ok[::-1], axis=0), -1)
        return idx

    @cached_property
    def btc_corr(self) -> np.ndarray:
        """30-day correlation of daily returns with BTC, on the hourly grid."""
        end, O, H, L, C, V = self.bars(24)
        ret = pd.DataFrame(C).pct_change(fill_method=None)
        j = self.p.col("BTCUSDT")
        corr = ret.rolling(30, min_periods=20).corr(ret[j]).to_numpy().copy()
        corr[:, j] = 1.0
        return to_hourly(corr, end, self.T, ffill=True)

    # ------------------------------------------------------------------
    @cached_property
    def funding_rate(self) -> np.ndarray:
        """Most recent settled funding rate, held until the next settlement."""
        f = np.where(self.p.funding_event, self.p.funding, np.nan)
        return pd.DataFrame(f).ffill().to_numpy()

    def funding_pctile(self, events: int = 270) -> np.ndarray:
        """Where the latest funding rate sits in its last `events` settlements
        (270 x 8h = 90 days), 0..1, held until the next settlement."""
        key = f"_fpct_{events}"
        if key not in self.__dict__:
            out = np.full((self.T, self.N), np.nan)
            for j in range(self.N):
                idx = np.flatnonzero(self.p.funding_event[:, j])
                if len(idx) < events // 3:
                    continue
                r = pd.Series(self.p.funding[idx, j]).rolling(
                    events, min_periods=events // 3).rank(pct=True).to_numpy()
                out[idx, j] = r
            self.__dict__[key] = pd.DataFrame(out).ffill().to_numpy()
        return self.__dict__[key]

    # ------------------------------------------------------------------
    @cached_property
    def coin_daily_trend(self) -> np.ndarray:
        """+1 when a coin's daily close is above its 50-day average, -1 below."""
        from .indicators import sma
        end, O, H, L, C, V = self.bars(24)
        ma = sma(C, 50)
        with np.errstate(invalid="ignore"):
            s = np.where(np.isnan(ma), 0.0, np.sign(C - ma))
        return to_hourly(s, end, self.T, ffill=True)

    @cached_property
    def rel_btc_30d(self) -> np.ndarray:
        """Coin's 30-day return minus BTC's: below 0 = losing to BTC."""
        from .indicators import pct_change
        r = pct_change(self.c, 720)
        return r - r[:, [self.p.col("BTCUSDT")]]

    @cached_property
    def weekday(self) -> np.ndarray:
        """Weekday (Monday = 0) of the hour each bar *closes* at."""
        return (((self.p.hours + 1) // 24) + 3) % 7
