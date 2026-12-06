"""Download BTC-USD hourly candles from Coinbase and combine them into 4-hour candles.

Usage:  python btc_range/fetch_prices.py [days]      (default 730 days)
Writes: btc_range/btc_usd_4h.csv  (time,open,high,low,close,volume; UTC)
"""
import csv
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).with_name("btc_usd_4h.csv")
URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=3600&start={}&end={}"


def fetch_hourly(days):
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end -= timedelta(hours=end.hour % 4)  # stop at the last finished 4-hour boundary
    start = end - timedelta(days=days)
    rows, cursor = {}, start
    while cursor < end:
        chunk_end = min(cursor + timedelta(hours=300), end)
        req = urllib.request.Request(URL.format(cursor.isoformat(), chunk_end.isoformat()),
                                     headers={"User-Agent": "price-fetch"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.load(r)
                break
            except Exception:
                time.sleep(2 ** attempt)
        else:
            raise SystemExit(f"failed to fetch {cursor}")
        for t, low, high, op, close, vol in data:  # Coinbase order: time, low, high, open, close, volume
            if start.timestamp() <= t < end.timestamp():
                rows[t] = (op, high, low, close, vol)
        cursor = chunk_end
        time.sleep(0.35)
    return rows


def to_4h(hourly):
    bars = {}
    for t in sorted(hourly):
        op, high, low, close, vol = hourly[t]
        key = t - t % 14400
        if key not in bars:
            bars[key] = [op, high, low, close, vol, 1]
        else:
            b = bars[key]
            b[1], b[2], b[3], b[4], b[5] = max(b[1], high), min(b[2], low), close, b[4] + vol, b[5] + 1
    return {k: v for k, v in bars.items() if v[5] >= 3}  # drop bars with big data gaps


if __name__ == "__main__":
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 730
    bars = to_4h(fetch_hourly(days))
    with OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "open", "high", "low", "close", "volume"])
        for k in sorted(bars):
            op, high, low, close, vol, _ = bars[k]
            w.writerow([datetime.fromtimestamp(k, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                        op, high, low, close, round(vol, 4)])
    print(f"wrote {len(bars)} four-hour candles to {OUT}")
