"""Gambler features from plain exchange candles.

On-chain, Cody reads buy pressure and 5-minute volume straight from the pool.
A centralised exchange (where freqtrade trades) only gives OHLCV candles, so
each feature gets a candle-based stand-in with the same meaning and scale:

* ``buy_pressure`` — where each candle closed inside its range, averaged over
  the last 5 minutes: 1.0 = closed on the high every time (buyers in
  control), 0.0 = closed on the low, 0.5 = balanced.
* ``volume_surge`` — quote volume of the last 5 minutes over the average
  5-minute quote volume of the last 24 hours. Same formula as
  ``TokenSnapshot.volume_surge``.
* ``change_5m`` — price change over the last 5 minutes.
* ``liquidity_usd`` — 24h quote volume. A CEX order book has no pool size;
  daily volume is the closest public measure of how much size it can absorb.

There is no launch age, mint authority, LP lock or honeypot on an exchange
listing, so the contract gate does not apply there: pick liquid pairs instead.
"""
from __future__ import annotations

from . import require

FIVE_MIN_S = 300
DAY_S = 86_400

_TF_SECONDS = {"m": 60, "h": 3600, "d": 86_400}


def timeframe_seconds(timeframe: str) -> int:
    n, unit = int(timeframe[:-1]), timeframe[-1]
    if unit not in _TF_SECONDS:
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    return n * _TF_SECONDS[unit]


def add_gambler_features(df, timeframe: str = "5m"):
    """Add buy_pressure, volume_surge, change_5m and liquidity_usd columns.

    ``df`` needs open/high/low/close/volume columns (freqtrade's lower-case
    names). Returns the same frame.
    """
    np = require("numpy")
    tf = timeframe_seconds(timeframe)
    if tf > FIVE_MIN_S:
        raise ValueError("the Gambler needs candles of 5 minutes or shorter")
    per_5m = max(1, FIVE_MIN_S // tf)
    per_day = DAY_S // tf

    rng = (df["high"] - df["low"]).replace(0, np.nan)
    clv = ((df["close"] - df["low"]) / rng).fillna(0.5)
    df["buy_pressure"] = clv.rolling(per_5m, min_periods=1).mean()

    quote = df["volume"] * df["close"]
    vol_5m = quote.rolling(per_5m, min_periods=1).sum()
    vol_24h = quote.rolling(per_day, min_periods=per_day // 2).sum()
    baseline_5m = vol_24h / (DAY_S / FIVE_MIN_S)
    df["volume_surge"] = (vol_5m / baseline_5m.replace(0, np.nan)).fillna(0.0)

    df["change_5m"] = df["close"].pct_change(per_5m).fillna(0.0)
    df["liquidity_usd"] = vol_24h.fillna(0.0)
    return df
