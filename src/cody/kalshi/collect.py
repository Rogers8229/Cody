"""Download settled Kalshi markets and their hourly quote history.

Resumable: each UTC day of market listings and each candle batch is recorded
as done, so an interrupted run picks up where it stopped.

Selection uses only facts that are safe to filter on: binary markets that
settled YES or NO, no multi-leg parlays, and a total volume floor so the cache
holds markets the bot could actually trade. The study applies a stricter
liquidity gate using only the volume traded *before* entry.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from .client import KalshiClient
from .store import Candle, MarketRow, Store

MAX_BATCH_CANDLES = 9_500  # Kalshi caps one batch at 10,000


def parse_ts(s: str | None) -> int:
    if not s:
        return 0
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _dollars(d: dict | None, key: str = "close") -> float | None:
    if not d:
        return None
    v = d.get(f"{key}_dollars")
    if v is not None:
        return float(v)
    v = d.get(key)
    return None if v is None else float(v) / 100.0


def parse_candle(c: dict) -> Candle:
    bid = _dollars(c.get("yes_bid"))
    ask = _dollars(c.get("yes_ask"))
    # Kalshi reports an empty side as bid 0 / ask 1: that is "no quote".
    if bid is not None and bid <= 0.0:
        bid = None
    if ask is not None and ask >= 1.0:
        ask = None
    ask_low = _dollars(c.get("yes_ask"), "low")
    if ask_low is not None and ask_low >= 1.0:
        ask_low = None
    bid_high = _dollars(c.get("yes_bid"), "high")
    if bid_high is not None and bid_high <= 0.0:
        bid_high = None
    vol = float(c.get("volume_fp", c.get("volume", 0)) or 0)
    price = c.get("price") or {}
    traded = vol > 0
    return Candle(ts=int(c["end_period_ts"]), bid=bid, ask=ask, volume=vol,
                  last=_dollars(price), ask_low=ask_low, bid_high=bid_high,
                  trade_low=_dollars(price, "low") if traded else None,
                  trade_high=_dollars(price, "high") if traded else None)


def series_of(event_ticker: str) -> str:
    return event_ticker.split("-", 1)[0]


def market_row(m: dict, series: dict[str, tuple[str, str, float]]) -> MarketRow | None:
    if m.get("market_type", "binary") != "binary" or m.get("mve_collection_ticker"):
        return None
    result = (m.get("result") or "").lower()
    if result not in ("yes", "no"):
        return None
    st = series_of(m["event_ticker"])
    category, fee_type, fee_mult = series.get(st, ("", "quadratic", 1.0))
    return MarketRow(
        ticker=m["ticker"], event_ticker=m["event_ticker"], series_ticker=st,
        category=category or "", title=m.get("title") or "",
        subtitle=m.get("yes_sub_title") or m.get("subtitle") or "",
        strike_type=m.get("strike_type") or "",
        open_ts=parse_ts(m.get("open_time")), close_ts=parse_ts(m.get("close_time")),
        exp_ts=parse_ts(m.get("expected_expiration_time")),
        result=result, volume=float(m.get("volume_fp", m.get("volume", 0)) or 0),
        fee_mult=float(fee_mult if fee_mult is not None else 1.0),
        maker_fees=(fee_type or "").startswith("quadratic_with_maker"),
    )


def refresh_series(client: KalshiClient, store: Store) -> int:
    rows = [(s["ticker"], s.get("category") or "", s.get("fee_type") or "quadratic",
             float(s.get("fee_multiplier") if s.get("fee_multiplier") is not None else 1.0))
            for s in client.series()]
    store.put_series(rows)
    return len(rows)


def collect_markets(client: KalshiClient, store: Store, start: datetime, end: datetime,
                    min_volume: float, log: Callable[[str], None] = print,
                    stride: int = 1, offset: int = 0) -> int:
    series = store.series_map()
    total = 0
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    i = -1
    while day < end:
        i += 1
        key = f"markets:{day:%Y-%m-%d}:{min_volume:g}"
        nxt = day + timedelta(days=1)
        if i % stride == offset and not store.is_done(key):
            kept: list[MarketRow] = []
            seen = 0
            for m in client.markets(status="settled", mve_filter="exclude",
                                    min_close_ts=int(day.timestamp()),
                                    max_close_ts=int(nxt.timestamp()) - 1):
                seen += 1
                row = market_row(m, series)
                if row and row.volume >= min_volume:
                    kept.append(row)
            store.put_markets(kept)
            store.mark_done(key)
            total += len(kept)
            log(f"  {day:%Y-%m-%d}: {seen:6d} settled, kept {len(kept):5d}")
        day = nxt
    return total


def plan_batches(rows: Iterable[MarketRow], lookback_s: int,
                 max_candles: int = MAX_BATCH_CANDLES) -> list[tuple[int, int, list[str]]]:
    """Group markets so that n_markets x hours(union window) stays under the cap."""
    items = sorted(((max(r.open_ts, r.close_ts - lookback_s), r.close_ts, r.ticker)
                    for r in rows), key=lambda x: (x[1], x[0]))
    batches: list[tuple[int, int, list[str]]] = []
    cur: list[str] = []
    lo = hi = 0
    for s, e, t in items:
        nlo, nhi = (min(lo, s), max(hi, e)) if cur else (s, e)
        hours = (nhi - nlo) // 3600 + 2
        if cur and (len(cur) + 1) * hours > max_candles:
            batches.append((lo, hi, cur))
            cur, (nlo, nhi) = [], (s, e)
        cur.append(t)
        lo, hi = nlo, nhi
        if len(cur) >= 100:
            batches.append((lo, hi, cur))
            cur = []
    if cur:
        batches.append((lo, hi, cur))
    return batches


def collect_candles(client: KalshiClient, store: Store, lookback_days: float,
                    log: Callable[[str], None] = print) -> int:
    rows = store.markets_without_candles()
    batches = plan_batches(rows, int(lookback_days * 86400))
    log(f"  {len(rows)} markets need candles, {len(batches)} batches")
    done = 0
    t0 = time.time()
    for i, (lo, hi, tickers) in enumerate(batches):
        got = client.candlesticks(tickers, lo, hi + 3600, 60)
        parsed = {t: [parse_candle(c) for c in got.get(t, [])] for t in tickers}
        store.put_candles(parsed)
        done += len(tickers)
        if i % 50 == 0 or i == len(batches) - 1:
            rate = done / max(time.time() - t0, 1e-9)
            log(f"  candles {done}/{len(rows)}  ({rate:.0f} markets/s)")
    return done


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="collect settled Kalshi markets")
    ap.add_argument("--db", default="data/kalshi.sqlite")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--end", default=None, help="YYYY-MM-DD, default today (UTC)")
    ap.add_argument("--min-volume", type=float, default=2000)
    ap.add_argument("--lookback-days", type=float, default=7)
    ap.add_argument("--skip-candles", action="store_true")
    ap.add_argument("--stride", type=int, default=1,
                    help="collect every Nth day (for sampling or parallel workers)")
    ap.add_argument("--offset", type=int, default=0)
    a = ap.parse_args(argv)
    end = (datetime.strptime(a.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
           if a.end else datetime.now(timezone.utc).replace(
               hour=0, minute=0, second=0, microsecond=0))
    start = end - timedelta(days=a.days)
    client = KalshiClient()
    store = Store(a.db)

    def log(msg: str) -> None:
        print(msg, flush=True)

    log(f"series: {refresh_series(client, store)}")
    collect_markets(client, store, start, end, a.min_volume, log, a.stride, a.offset)
    log(f"markets cached: {store.count('markets')}")
    if not a.skip_candles:
        collect_candles(client, store, a.lookback_days, log)
    log(f"done: {store.count('markets')} markets, {store.count('candles')} with candles, "
        f"{client.calls} API calls")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
