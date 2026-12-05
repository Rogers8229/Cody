"""Crypto fair value: price Kalshi's "BTC above $K at time T" ladders from spot.

Kalshi's crypto markets settle on CF Benchmarks' real-time index (the average
of the 60 seconds before T). Spot is read from Binance's public market-data
mirror. A contract's fair YES probability is the driftless lognormal

    P(S_T > K) = N( (ln(S/K) - s^2/2) / s ),   s = sigma * sqrt(tau)

with sigma from an exponentially weighted average of recent 1-minute returns.
Spot is scaled by the median spot/settlement basis of *earlier* settlements
only, so the model never sees a price it could not have seen.

A trade happens when Kalshi's executable price is cheaper than fair value by
more than a margin; the margin is chosen on the TRAIN period and scored on TEST.
"""
from __future__ import annotations

import bisect
import json
import math
import sqlite3
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from .client import KalshiClient
from .collect import parse_candle, parse_ts, market_row, refresh_series
from .fees import fee_per_contract
from .store import Candle, MarketRow, Store

SERIES_SPOT = {
    "KXBTCD": "BTCUSDT", "KXBTC": "BTCUSDT",
    "KXETHD": "ETHUSDT", "KXETH": "ETHUSDT",
    "KXSOLD": "SOLUSDT", "KXSOLE": "SOLUSDT",
    "KXXRPD": "XRPUSDT", "KXDOGED": "DOGEUSDT",
}
BINANCE = "https://data-api.binance.vision/api/v3/klines"
MINUTE = 60

EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS strikes (
    ticker TEXT PRIMARY KEY, floor REAL, cap REAL, settle_value REAL
);
CREATE TABLE IF NOT EXISTS spot (
    symbol TEXT NOT NULL, ts INTEGER NOT NULL, close REAL NOT NULL,
    PRIMARY KEY (symbol, ts)
);
"""


def norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def prob_yes(spot: float, floor: float | None, cap: float | None, strike_type: str,
             sigma_per_min: float, minutes: float) -> float:
    """Driftless lognormal probability that the settlement lands in the YES region."""
    s = max(sigma_per_min, 1e-9) * math.sqrt(max(minutes, 1e-6))

    def above(k: float) -> float:
        return norm_cdf((math.log(spot / k) - 0.5 * s * s) / s)

    if strike_type == "greater":
        return above(floor)
    if strike_type == "less":
        return 1.0 - above(cap)
    if strike_type == "between":
        return max(0.0, above(floor) - above(cap))
    raise ValueError(f"unknown strike type {strike_type!r}")


# --- collection ----------------------------------------------------------------

class CryptoStore(Store):
    def __init__(self, path):
        super().__init__(path)
        self.db.executescript(EXTRA_SCHEMA)

    def put_strikes(self, rows):
        self.db.executemany("INSERT OR REPLACE INTO strikes VALUES (?,?,?,?)", rows)
        self.db.commit()

    def strikes(self) -> dict[str, tuple[float | None, float | None, float | None]]:
        return {t: (f, c, v) for t, f, c, v in self.db.execute("SELECT * FROM strikes")}

    def put_spot(self, symbol: str, rows: list[tuple[int, float]]):
        self.db.executemany("INSERT OR REPLACE INTO spot VALUES (?,?,?)",
                            [(symbol, t, p) for t, p in rows])
        self.db.commit()

    def spot(self, symbol: str) -> tuple[np.ndarray, np.ndarray]:
        rows = self.db.execute("SELECT ts, close FROM spot WHERE symbol=? ORDER BY ts",
                               (symbol,)).fetchall()
        a = np.array(rows, dtype=float).reshape(-1, 2)
        return a[:, 0].astype(np.int64), a[:, 1]


def fetch_binance(symbol: str, start_ts: int, end_ts: int) -> list[tuple[int, float]]:
    """1-minute closes, keyed by the minute's *close* time (when the price is known)."""
    out: list[tuple[int, float]] = []
    t = start_ts * 1000
    while t < end_ts * 1000:
        url = f"{BINANCE}?symbol={symbol}&interval=1m&limit=1000&startTime={t}"
        for attempt in range(6):
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    rows = json.loads(r.read())
                break
            except Exception:
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError(f"binance unavailable for {symbol}")
        if not rows:
            break
        for k in rows:
            out.append(((int(k[6]) + 1) // 1000, float(k[4])))
        t = int(rows[-1][0]) + 60_000
    return out


def collect(db: str, series: list[str], days: int, min_volume: float,
            lookback_min: int = 120, log=print) -> None:
    client = KalshiClient()
    st = CryptoStore(db)
    if not st.series_map():
        refresh_series(client, st)
    smap = st.series_map()
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    for s in series:
        key = f"crypto:{s}:{start:%Y%m%d}:{end:%Y%m%d}:{min_volume:g}"
        if st.is_done(key):
            continue
        rows, strikes = [], []
        for m in client.markets(series_ticker=s, status="settled",
                                min_close_ts=int(start.timestamp()),
                                max_close_ts=int(end.timestamp())):
            r = market_row(m, smap)
            if r is None or r.volume < min_volume:
                continue
            rows.append(r)
            ev = m.get("expiration_value")
            strikes.append((r.ticker, m.get("floor_strike"), m.get("cap_strike"),
                            float(ev) if ev not in (None, "") else None))
        st.put_markets(rows)
        st.put_strikes(strikes)
        st.mark_done(key)
        log(f"  {s}: {len(rows)} markets")
    # minute candles over the last `lookback_min` minutes of each market
    todo = st.markets_without_candles()
    log(f"  minute candles for {len(todo)} markets")
    by_close: dict[tuple[int, int], list[str]] = {}
    for r in todo:
        lo = max(r.open_ts, r.close_ts - lookback_min * MINUTE)
        by_close.setdefault((lo, r.close_ts), []).append(r.ticker)
    n = 0
    for (lo, hi), tickers in sorted(by_close.items()):
        per = max(1, 9_500 // ((hi - lo) // MINUTE + 2))
        for i in range(0, len(tickers), min(per, 100)):
            chunk = tickers[i:i + min(per, 100)]
            got = client.candlesticks(chunk, lo, hi + MINUTE, 1)
            st.put_candles({t: [parse_candle(c) for c in got.get(t, [])] for t in chunk})
            n += len(chunk)
        if n and n % 2000 < len(tickers):
            log(f"    {n}/{len(todo)}")
    # spot history for every underlying we need
    lo = st.db.execute("SELECT MIN(open_ts), MAX(close_ts) FROM markets").fetchone()
    if lo[0]:
        for sym in sorted({SERIES_SPOT[s] for s in series if s in SERIES_SPOT}):
            key = f"spot:{sym}:{lo[0]}:{lo[1]}"
            if st.is_done(key):
                continue
            rows = fetch_binance(sym, lo[0] - 2 * 86400, lo[1] + 3600)
            st.put_spot(sym, rows)
            st.mark_done(key)
            log(f"  spot {sym}: {len(rows)} minutes")
    st.close()


# --- the fair-value study ----------------------------------------------------------

@dataclass
class FVConfig:
    ewma_halflife_min: float = 120.0   # volatility memory
    checkpoints_min: tuple[int, ...] = (50, 40, 30, 20, 15, 10, 5)  # minutes before T
    max_spread: float = 0.10
    min_pre_volume: float = 100.0
    basis_lookback: int = 24           # earlier settlements used for the basis
    fee_order_size: int = 100


class SpotModel:
    """Spot and EWMA volatility at any minute, from data known at that minute."""

    def __init__(self, ts: np.ndarray, px: np.ndarray, halflife_min: float):
        self.ts, self.px = ts, px
        r = np.diff(np.log(px), prepend=np.log(px[0]))
        lam = 0.5 ** (1.0 / halflife_min)
        var = np.empty_like(r)
        v = float(np.var(r[1:1441])) if len(r) > 1441 else float(np.var(r[1:]) or 1e-8)
        for i, x in enumerate(r):
            v = lam * v + (1 - lam) * x * x
            var[i] = v
        self.sigma = np.sqrt(var)

    def at(self, t: int) -> tuple[float, float] | None:
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0 or t - self.ts[i] > 5 * MINUTE:
            return None
        return float(self.px[i]), float(self.sigma[i])

    def last_close(self, t: int) -> float | None:
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0 or t - self.ts[i] > 2 * MINUTE:
            return None
        return float(self.px[i])


FV_DTYPE = np.dtype([
    ("event", "i8"), ("market", "i8"), ("series", "i1"), ("minutes", "i2"),
    ("entry_ts", "i8"), ("settle_ts", "i8"), ("side", "i1"),
    ("price", "f8"), ("fair", "f8"), ("fee_pc", "f8"), ("payoff", "i1"),
    ("mid", "f8"), ("model_p", "f8"), ("yes", "i1"),
])


def fv_candidates(db: str, cfg: FVConfig) -> np.ndarray:
    """Every checkpoint of every market: the market's quotes next to the model's."""
    from .study import h64
    st = CryptoStore(db)
    strikes = st.strikes()
    models: dict[str, SpotModel] = {}
    series_ids = sorted(SERIES_SPOT)
    rows = []
    # basis: settlement / binance at T, from earlier settlements of the same underlying
    basis_hist: dict[str, list[tuple[int, float]]] = {}   # (settlement time, ratio)
    seen_event: set[str] = set()
    for m, cs in st.iter_with_candles():
        sym = SERIES_SPOT.get(m.series_ticker)
        if not sym or m.ticker not in strikes or not cs:
            continue
        if sym not in models:
            ts, px = st.spot(sym)
            if len(ts) < 100:
                continue
            models[sym] = SpotModel(ts, px, cfg.ewma_halflife_min)
        model = models[sym]
        floor, cap, settle_value = strikes[m.ticker]
        T = m.exp_ts - 5 * MINUTE if m.exp_ts else m.close_ts
        hist = basis_hist.setdefault(sym, [])
        first_entry = T - max(cfg.checkpoints_min) * MINUTE
        known = [r for t_, r in hist if t_ < first_entry][-cfg.basis_lookback:]
        basis = float(np.median(known)) if known else 1.0
        cum_vol = 0.0
        done_cp: set[int] = set()
        for c in cs:
            cum_vol += c.volume
            minutes = (T - c.ts) / MINUTE
            cp = next((k for k in cfg.checkpoints_min if abs(minutes - k) < 0.5), None)
            if cp is None or cp in done_cp or c.ts >= m.close_ts:
                continue
            done_cp.add(cp)
            if c.bid is None or c.ask is None or c.ask - c.bid > cfg.max_spread:
                continue
            if cum_vol < cfg.min_pre_volume:
                continue
            sp = model.at(c.ts)
            if sp is None:
                continue
            spot, sigma = sp
            try:
                p = prob_yes(spot * basis, floor, cap, m.strike_type, sigma, minutes)
            except (ValueError, TypeError):
                continue
            yes = int(m.result == "yes")
            mid = 0.5 * (c.bid + c.ask)
            for side, price, fair in ((1, c.ask, p), (0, 1.0 - c.bid, 1.0 - p)):
                if not 0.01 <= price <= 0.99:
                    continue
                fee = fee_per_contract(price, m.fee_mult, contracts=cfg.fee_order_size)
                rows.append((h64(m.event_ticker), h64(m.ticker),
                             series_ids.index(m.series_ticker), cp, c.ts, m.close_ts, side,
                             price, fair, fee, yes if side == 1 else 1 - yes, mid, p, yes))
        # record this event's settlement; it is only used for entries after T
        if settle_value and m.event_ticker not in seen_event:
            b = model.last_close(T)
            if b:
                hist.append((T, settle_value / b))
                hist.sort()
            seen_event.add(m.event_ticker)
    st.close()
    out = np.array(rows, dtype=FV_DTYPE)
    out.sort(order="entry_ts")
    return out


def brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2)) if len(p) else float("nan")


def _first_per_market(t: np.ndarray) -> np.ndarray:
    """Keep each market's earliest qualifying trade only (a bot enters once)."""
    if len(t) == 0:
        return t
    t = np.sort(t, order="entry_ts")
    _, idx = np.unique(t["market"], return_index=True)
    return t[np.sort(idx)]


def fv_rule(t: np.ndarray, margin: float, min_minutes: int, max_minutes: int,
            price_lo: float = 0.03, price_hi: float = 0.97) -> np.ndarray:
    edge = t["fair"] - t["price"] - t["fee_pc"]
    m = ((edge > margin) & (t["minutes"] >= min_minutes) & (t["minutes"] <= max_minutes)
         & (t["price"] >= price_lo) & (t["price"] <= price_hi))
    return _first_per_market(t[m])


def run_fv_study(db: str, split_frac: float = 0.6, cfg: FVConfig | None = None,
                 log=print) -> dict:
    from .study import cell_stats, simulate_portfolio, PortfolioConfig, TRADE_DTYPE
    cfg = cfg or FVConfig()
    t = fv_candidates(db, cfg)
    if len(t) == 0:
        log("no candidates: collect crypto data first")
        return {}
    split_ts = int(np.sort(t["settle_ts"])[int(len(t) * split_frac)])
    train, test = t[t["settle_ts"] < split_ts], t[t["entry_ts"] >= split_ts]
    day = lambda x: datetime.fromtimestamp(int(x), timezone.utc).strftime("%Y-%m-%d")
    log(f"checkpoints: {len(t) // 2:,} quotes from {len(np.unique(t['market'])):,} markets; "
        f"TRAIN to {day(split_ts)}, TEST after")

    log("\n== Who forecasts better? Brier score, lower is better (YES side rows) ==")
    for name, part in (("TRAIN", train), ("TEST", test)):
        y = part[part["side"] == 1]
        log(f"  {name}: market mid {brier(y['mid'], y['yes']):.5f}   model "
            f"{brier(y['model_p'], y['yes']):.5f}   blend "
            f"{brier(0.5 * (y['mid'] + y['model_p']), y['yes']):.5f}   (n={len(y):,})")
    for cp in cfg.checkpoints_min:
        y = test[(test["side"] == 1) & (test["minutes"] == cp)]
        if len(y):
            log(f"    TEST {cp:>2} min before: mid {brier(y['mid'], y['yes']):.5f} "
                f"model {brier(y['model_p'], y['yes']):.5f}  n={len(y):,}")

    windows = ((5, 15), (15, 30), (30, 50), (5, 50))
    margins = (0.0, 0.01, 0.02, 0.03, 0.05, 0.08, 0.12)
    log("\n== Rule grid on TRAIN: buy when fair value - price - fee > margin ==")
    results = []
    for lo, hi in windows:
        for mg in margins:
            s = cell_stats(_as_trades(fv_rule(train, mg, lo, hi)))
            if s and s.events >= 30:
                results.append(((lo, hi, mg), s))
                log(f"  {lo:>2}-{hi:<2} min  margin {mg:.2f}  n={s.n:6d} ev={s.events:5d} "
                    f"roi={s.roi * 100:+6.2f}% [{s.lo95 * 100:+6.2f}, {s.hi95 * 100:+6.2f}]")
    passing = sorted([r for r in results if r[1].lo95 > 0], key=lambda r: -r[1].lo95)
    out = {"split_ts": split_ts, "grid": [(k, s.__dict__) for k, s in results]}
    if not passing:
        log("\n  no rule clears a 95% lower bound above zero on TRAIN")
        return out
    (lo, hi, mg), s = passing[0]
    tt = fv_rule(test, mg, lo, hi)
    ts_ = cell_stats(_as_trades(tt))
    log(f"\n== Best TRAIN rule {lo}-{hi} min, margin {mg:.2f}, scored on TEST ==")
    log(f"  TRAIN roi {s.roi * 100:+.2f}% [{s.lo95 * 100:+.2f}, {s.hi95 * 100:+.2f}]")
    if ts_:
        log(f"  TEST  n={ts_.n} ev={ts_.events} roi {ts_.roi * 100:+.2f}% "
            f"[{ts_.lo95 * 100:+.2f}, {ts_.hi95 * 100:+.2f}]  win {ts_.win_rate:.3f} "
            f"avg px {ts_.avg_price:.3f}")
        res = simulate_portfolio(_as_trades(tt), PortfolioConfig())
        log(f"  $1,000 replay: -> ${res.end_equity:,.2f} ({res.total_return * 100:+.2f}%) "
            f"over {res.days:.1f} days, {res.trades} trades, max DD {res.max_drawdown * 100:.1f}%")
        out["test"] = {"rule": (lo, hi, mg), "stats": ts_.__dict__,
                       "portfolio": {k: v for k, v in res.__dict__.items() if k != "curve"}}
    return out


def _as_trades(fv: np.ndarray) -> np.ndarray:
    """FV rows -> the generic study trade layout (taker, unlimited book cap)."""
    from .study import TRADE_DTYPE
    t = np.zeros(len(fv), dtype=TRADE_DTYPE)
    t["mode"] = 0
    t["side"] = fv["side"]
    t["event"], t["market"] = fv["event"], fv["market"]
    t["entry_ts"], t["settle_ts"] = fv["entry_ts"], fv["settle_ts"]
    t["price"], t["fee_pc"], t["payoff"] = fv["price"], fv["fee_pc"], fv["payoff"]
    t["fee_mult"], t["cap"] = 1.0, 1e9
    return t
