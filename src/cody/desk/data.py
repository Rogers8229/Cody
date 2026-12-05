"""Market data for the desk: ccxt when available, otherwise labelled synthetic bars."""
from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class MarketData:
    symbol: str
    exchange: str
    timeframe: str
    bars: list[Bar]
    source: str            # "ccxt" or "synthetic"
    fetched_at: datetime
    market_info: dict

    @property
    def start(self) -> datetime:
        return self.bars[0].ts

    @property
    def end(self) -> datetime:
        return self.bars[-1].ts

    def summary(self) -> dict:
        return {"symbol": self.symbol, "exchange": self.exchange,
                "timeframe": self.timeframe, "bars": len(self.bars),
                "start": self.start.isoformat(), "end": self.end.isoformat(),
                "last_close": self.bars[-1].close, "source": self.source,
                "fetched_at": self.fetched_at.isoformat(),
                "market_info": self.market_info}


def synthetic_bars(symbol: str, days: int, seed: int,
                   end: datetime | None = None) -> list[Bar]:
    """Deterministic daily bars (GBM with mild drift and regime changes)."""
    end = (end or datetime.now(timezone.utc)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    sym_seed = int(hashlib.sha256(symbol.encode()).hexdigest()[:8], 16)
    rng = random.Random(seed * 1_000_003 + sym_seed)
    price = 100.0 + (sym_seed % 900)
    bars: list[Bar] = []
    drift = 0.0006
    for i in range(days):
        if i % 60 == 0:
            drift = rng.choice((-0.0015, 0.0004, 0.0012, 0.002))
        ret = drift + rng.gauss(0, 0.025)
        open_ = price * (1 + rng.gauss(0, 0.004))
        close = open_ * math.exp(ret)
        high = max(open_, close) * (1 + abs(rng.gauss(0, 0.01)))
        low = min(open_, close) * (1 - abs(rng.gauss(0, 0.01)))
        ts = end - timedelta(days=days - 1 - i)
        bars.append(Bar(ts, open_, high, low, close, rng.uniform(1e3, 5e3)))
        price = close
    return bars


def fetch_ccxt(exchange: str, symbol: str, timeframe: str,
               limit: int, public_api_url: str = "",
               since: str = "") -> MarketData:
    """Public OHLCV + market metadata through ccxt. No keys, no orders.

    ccxt ignores HTTPS_PROXY, so it is passed explicitly when set.
    ``public_api_url`` swaps the exchange's public REST base for a mirror
    (e.g. https://data-api.binance.vision/api/v3 for Binance market data).
    """
    import os

    import ccxt  # imported lazily: only when the repo is installed

    if not hasattr(ccxt, exchange):
        raise ValueError(f"ccxt has no exchange '{exchange}'")
    opts: dict = {"enableRateLimit": True, "timeout": 30000}
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        opts["httpsProxy"] = proxy
    if exchange.startswith("binance"):
        opts["options"] = {"fetchMarkets": {"types": ["spot"]}}
    ex = getattr(ccxt, exchange)(opts)
    if public_api_url:
        ex.urls["api"]["public"] = public_api_url
    markets = ex.load_markets()
    if symbol not in markets:
        raise ValueError(f"{exchange} does not list {symbol}")
    m = markets[symbol]
    if since:
        raw, cursor = [], ex.parse8601(since + "T00:00:00Z")
        while True:
            page = ex.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor,
                                  limit=1000)
            page = [r for r in page if not raw or r[0] > raw[-1][0]]
            if not page:
                break
            raw += page
            cursor = page[-1][0] + 1
            if len(raw) > 20000:
                break
    else:
        raw = ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    if raw and len(raw) > 1:
        # drop the still-forming candle: it is not a completed bar yet
        tf_ms = ex.parse_timeframe(timeframe) * 1000
        if raw[-1][0] + tf_ms > ex.milliseconds():
            raw = raw[:-1]
    bars = [Bar(datetime.fromtimestamp(r[0] / 1000, tz=timezone.utc),
                float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                float(r[5] or 0.0)) for r in raw]
    info = {"api_base": ex.urls["api"]["public"]}
    info |= {k: m.get(k) for k in ("id", "base", "quote", "type", "spot",
                                  "active", "precision", "limits")}
    return MarketData(symbol, exchange, timeframe, bars, "ccxt",
                      datetime.now(timezone.utc), info)


def synthetic_market(exchange: str, symbol: str, days: int,
                     seed: int) -> MarketData:
    base, _, quote = symbol.partition("/")
    return MarketData(symbol, exchange, "1d",
                      synthetic_bars(symbol, days, seed), "synthetic",
                      datetime.now(timezone.utc),
                      {"base": base, "quote": quote, "note":
                       "synthetic bars; not exchange data"})
