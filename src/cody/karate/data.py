"""Candles for Karate bot backtests. Standard library only.

* Binance's public market-data mirror (data-api.binance.vision): real 1-minute
  candles, no account or API key, reachable from more places than the
  trading API;
* a CSV file: timestamp, open, high, low, close, volume;
* a deterministic synthetic market, for tests and offline runs.
"""
from __future__ import annotations

import csv
import json
import math
import random
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode
from urllib.request import urlopen

from .grid import timeframe_seconds

BINANCE_DATA_URL = "https://data-api.binance.vision/api/v3/klines"
Candles = list[list[float]]


def binance_symbol(symbol: str) -> str:
    """SOL/USDT -> SOLUSDT. A USD quote maps to USDT, its closest Binance twin."""
    base, quote = symbol.split("/")
    return base + ("USDT" if quote in ("USD", "USDT") else quote)


def fetch_binance_klines(symbol: str, interval: str = "1m", *, start_ms: int,
                         end_ms: int, url: str = BINANCE_DATA_URL,
                         pause_s: float = 0.2,
                         progress: Callable[[int], None] | None = None) -> Candles:
    """Closed candles with open time in [start_ms, end_ms), 1000 per request."""
    step_ms = timeframe_seconds(interval) * 1000
    rows: Candles = []
    cursor = start_ms
    while cursor < end_ms:
        query = urlencode({"symbol": symbol, "interval": interval,
                           "startTime": cursor, "endTime": end_ms - 1,
                           "limit": 1000})
        with urlopen(f"{url}?{query}", timeout=30) as resp:
            batch = json.load(resp)
        if not batch:
            break
        rows.extend([int(k[0]), float(k[1]), float(k[2]), float(k[3]),
                     float(k[4]), float(k[5])] for k in batch)
        cursor = int(batch[-1][0]) + step_ms
        if progress:
            progress(len(rows))
        if pause_s:
            time.sleep(pause_s)
    return rows


def recent_binance_klines(symbol: str, days: float, interval: str = "1m",
                          **kw) -> Candles:
    """The last `days` of closed candles, up to the current minute."""
    step_ms = timeframe_seconds(interval) * 1000
    end_ms = int(time.time() * 1000) // step_ms * step_ms
    start_ms = end_ms - int(days * 86_400_000)
    return fetch_binance_klines(binance_symbol(symbol), interval,
                                start_ms=start_ms, end_ms=end_ms, **kw)


def save_csv(path: str | Path, rows: Candles) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        w.writerows(rows)
    return p


def load_csv(path: str | Path) -> Candles:
    """timestamp (ms or s), open, high, low, close[, volume]. A header row is
    skipped. Rows are sorted by time."""
    rows: Candles = []
    with Path(path).open(newline="") as fh:
        for rec in csv.reader(fh):
            if not rec or not rec[0].strip():
                continue
            try:
                ts = float(rec[0])
            except ValueError:
                continue  # header
            if ts < 1e12:
                ts *= 1000  # seconds -> ms
            vol = float(rec[5]) if len(rec) > 5 and rec[5] else 0.0
            rows.append([int(ts), float(rec[1]), float(rec[2]), float(rec[3]),
                         float(rec[4]), vol])
    rows.sort(key=lambda r: r[0])
    return rows


def synthetic_candles(minutes: int, *, seed: int = 7, start_price: float = 60.0,
                      vol: float = 0.0011, substeps: int = 6,
                      start_ms: int = 1_767_225_600_000) -> Candles:
    """A deterministic, SOL-like 1-minute market: chop that mean-reverts,
    trends both ways, wild stretches and the odd shock. A test bed for the
    machinery, not a forecast: a real market decides the real result."""
    rng = random.Random(seed)
    p = start_price
    regime, left, anchor = "chop", 0, p
    drift = {"chop": 0.0, "up": 0.00025, "down": -0.00025, "wild": 0.0}
    rows: Candles = []
    for m in range(minutes):
        if left <= 0:
            regime = rng.choices(["chop", "up", "down", "wild"],
                                 weights=[0.55, 0.18, 0.18, 0.09])[0]
            left, anchor = rng.randint(60, 240), p
        left -= 1
        sigma = vol * (2.2 if regime == "wild" else 1.0)
        o = h = l = p
        for _ in range(substeps):
            pull = -0.02 * math.log(p / anchor) if regime == "chop" else 0.0
            r = (drift[regime] + pull) / substeps + rng.gauss(0, sigma / math.sqrt(substeps))
            if rng.random() < 0.0004:
                r += rng.choice((-1, 1)) * rng.uniform(0.01, 0.03)
            p *= math.exp(r)
            h, l = max(h, p), min(l, p)
        rows.append([start_ms + m * 60_000, round(o, 4), round(h, 4),
                     round(l, 4), round(p, 4), 1000.0])
        p = rows[-1][4]
    return rows
