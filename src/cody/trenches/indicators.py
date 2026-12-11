"""Indicators on [time, coins] arrays.

Every function is causal: the value at row t uses rows <= t only. A test
(tests/test_trenches_lookahead.py) recomputes each one on data cut off at t and
checks that nothing changes, so a signal can never peek at a future bar.

Missing data stays missing: a window that contains a gap produces NaN, and a
NaN never becomes a trade.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _df(x: np.ndarray):
    """pandas view that keeps the input's shape: 1-D in, 1-D out."""
    a = np.asarray(x, dtype=np.float64)
    return pd.Series(a) if a.ndim == 1 else pd.DataFrame(a)


def sma(x: np.ndarray, n: int) -> np.ndarray:
    return _df(x).rolling(n, min_periods=n).mean().to_numpy()


def ema(x: np.ndarray, n: int) -> np.ndarray:
    return _df(x).ewm(span=n, adjust=False, min_periods=n).mean().to_numpy()


def rma(x: np.ndarray, n: int) -> np.ndarray:
    """Wilder's moving average (used by ATR and RSI)."""
    return _df(x).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean().to_numpy()


def rolling_max(x: np.ndarray, n: int, shift: int = 0) -> np.ndarray:
    out = _df(x).rolling(n, min_periods=n).max()
    return (out.shift(shift) if shift else out).to_numpy()


def rolling_min(x: np.ndarray, n: int, shift: int = 0) -> np.ndarray:
    out = _df(x).rolling(n, min_periods=n).min()
    return (out.shift(shift) if shift else out).to_numpy()


def rolling_median(x: np.ndarray, n: int, shift: int = 0) -> np.ndarray:
    out = _df(x).rolling(n, min_periods=n).median()
    return (out.shift(shift) if shift else out).to_numpy()


def rolling_sum(x: np.ndarray, n: int, min_periods: int | None = None) -> np.ndarray:
    return _df(x).rolling(n, min_periods=min_periods or n).sum().to_numpy()


def rolling_std(x: np.ndarray, n: int) -> np.ndarray:
    return _df(x).rolling(n, min_periods=n).std().to_numpy()


def rolling_pct_rank(x: np.ndarray, n: int) -> np.ndarray:
    """Where the current value sits among the last n values, 0..1."""
    return _df(x).rolling(n, min_periods=n).rank(pct=True).to_numpy()


def shift(x: np.ndarray, k: int = 1) -> np.ndarray:
    out = np.full_like(np.asarray(x, dtype=np.float64), np.nan)
    if k == 0:
        return np.asarray(x, dtype=np.float64).copy()
    if k > 0:
        out[k:] = x[:-k]
    else:
        out[:k] = x[-k:]
    return out


def true_range(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> np.ndarray:
    pc = shift(c, 1)
    with np.errstate(invalid="ignore"):
        tr = np.fmax(h - l, np.fmax(np.abs(h - pc), np.abs(l - pc)))
    tr[np.isnan(h) | np.isnan(l)] = np.nan
    return tr


def atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    return rma(true_range(h, l, c), n)


def rsi(c: np.ndarray, n: int = 14) -> np.ndarray:
    d = np.diff(c, axis=0, prepend=np.nan)
    up = np.where(d > 0, d, 0.0)
    dn = np.where(d < 0, -d, 0.0)
    up[np.isnan(d)] = np.nan
    dn[np.isnan(d)] = np.nan
    au, ad = rma(up, n), rma(dn, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = au / ad
        out = 100.0 - 100.0 / (1.0 + rs)
    out[(ad == 0) & (au > 0)] = 100.0
    out[(ad == 0) & (au == 0)] = 50.0
    return out


def bollinger(c: np.ndarray, n: int = 20, k: float = 2.0):
    mid = sma(c, n)
    sd = _df(c).rolling(n, min_periods=n).std(ddof=0).to_numpy()
    upper, lower = mid + k * sd, mid - k * sd
    with np.errstate(divide="ignore", invalid="ignore"):
        width = (upper - lower) / mid
    return mid, upper, lower, width


def pct_change(c: np.ndarray, k: int) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        return c / shift(c, k) - 1.0


# --------------------------------------------------------------------------
# higher timeframes, built from 1h bars on the UTC clock
# --------------------------------------------------------------------------

def resample(hours: np.ndarray, o, h, l, c, v, k: int):
    """Aggregate 1h bars into k-hour bars aligned to UTC (k divides 24).

    Returns (end_idx, O, H, L, C, V): end_idx[i] is the 1h row whose close
    completes k-hour bar i. A k-hour bar with any missing hour is NaN: an
    incomplete candle is never traded on.
    """
    T = len(hours)
    first = int(np.argmax((hours % k) == 0)) if T else 0
    m = (T - first) // k
    if m <= 0:
        e = np.empty(0, dtype=np.int64)
        z = np.empty((0,) + np.shape(c)[1:])
        return e, z, z, z, z, z
    sl = slice(first, first + m * k)
    shp = (m, k) + np.shape(c)[1:]
    O = o[sl].reshape(shp)[:, 0]
    H = h[sl].reshape(shp).max(axis=1)
    L = l[sl].reshape(shp).min(axis=1)
    C = c[sl].reshape(shp)[:, -1]
    V = v[sl].reshape(shp).sum(axis=1)
    complete = ~np.isnan(c[sl].reshape(shp)).any(axis=1)
    for a in (O, H, L, C, V):
        a[~complete] = np.nan
    end_idx = first + np.arange(m) * k + (k - 1)
    return end_idx, O, H, L, C, V


def to_hourly(values: np.ndarray, end_idx: np.ndarray, T: int,
              ffill: bool = True) -> np.ndarray:
    """Place k-hour bar values on the 1h grid at the hour that completes them.

    With ffill=True the value persists until the next k-hour bar completes
    (use for filters such as "above the 4h 200-bar average"). With
    ffill=False the value exists only on the completing hour (use for events
    such as "the 4h bar closed above its 20-bar high").
    """
    out = np.full((T,) + values.shape[1:], np.nan)
    out[end_idx] = values
    if ffill:
        out = _df(out).ffill().to_numpy()
    return out


def crosses(x: np.ndarray, level: np.ndarray, n: int) -> np.ndarray:
    """How many times x crossed level in the last n bars."""
    s = np.sign(x - level)
    flips = (s * shift(s, 1) < 0).astype(float)
    flips[np.isnan(s) | np.isnan(shift(s, 1))] = 0.0
    return rolling_sum(flips, n)
