"""SQLite cache of settled Kalshi markets and their hourly quote history."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    series_ticker TEXT NOT NULL,
    category TEXT,
    title TEXT,
    subtitle TEXT,
    strike_type TEXT,
    open_ts INTEGER NOT NULL,
    close_ts INTEGER NOT NULL,
    exp_ts INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL,
    volume REAL NOT NULL,
    fee_mult REAL NOT NULL DEFAULT 1.0,
    maker_fees INTEGER NOT NULL DEFAULT 0,
    mutually_exclusive INTEGER
);
CREATE INDEX IF NOT EXISTS idx_markets_close ON markets(close_ts);
CREATE INDEX IF NOT EXISTS idx_markets_event ON markets(event_ticker);
CREATE TABLE IF NOT EXISTS candles (
    ticker TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS series (
    ticker TEXT PRIMARY KEY,
    category TEXT,
    fee_type TEXT,
    fee_mult REAL
);
CREATE TABLE IF NOT EXISTS done (
    key TEXT PRIMARY KEY
);
"""


@dataclass
class Candle:
    """One hourly bar. Prices are YES prices in dollars; None means no quote."""
    ts: int            # end of the period, unix seconds
    bid: float | None  # best YES bid at the close of the period
    ask: float | None  # best YES ask at the close of the period
    volume: float      # contracts traded in the period
    last: float | None # last trade price at the close of the period
    ask_low: float | None = None    # lowest YES ask seen in the period
    bid_high: float | None = None   # highest YES bid seen in the period
    trade_low: float | None = None  # lowest trade price in the period
    trade_high: float | None = None # highest trade price in the period


@dataclass
class MarketRow:
    ticker: str
    event_ticker: str
    series_ticker: str
    category: str
    title: str
    subtitle: str
    strike_type: str
    open_ts: int
    close_ts: int       # when trading actually stopped (can be early: leaks timing)
    exp_ts: int         # scheduled expected expiration, known in advance
    result: str
    volume: float
    fee_mult: float
    maker_fees: bool

    @property
    def anchor_ts(self) -> int:
        """The time 'hours to expiry' is measured from: fixed when the market opens."""
        return self.exp_ts or self.close_ts


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # -- bookkeeping ----------------------------------------------------------

    def is_done(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM done WHERE key=?", (key,)).fetchone() is not None

    def mark_done(self, key: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO done(key) VALUES (?)", (key,))
        self.db.commit()

    # -- series ---------------------------------------------------------------

    def put_series(self, rows: list[tuple[str, str, str, float]]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO series(ticker, category, fee_type, fee_mult) "
            "VALUES (?,?,?,?)", rows)
        self.db.commit()

    def series_map(self) -> dict[str, tuple[str, str, float]]:
        return {t: (c, f, m) for t, c, f, m in
                self.db.execute("SELECT ticker, category, fee_type, fee_mult FROM series")}

    # -- markets --------------------------------------------------------------

    def put_markets(self, rows: list[MarketRow]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO markets(ticker, event_ticker, series_ticker, "
            "category, title, subtitle, strike_type, open_ts, close_ts, exp_ts, result, "
            "volume, fee_mult, maker_fees) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(r.ticker, r.event_ticker, r.series_ticker, r.category, r.title,
              r.subtitle, r.strike_type, r.open_ts, r.close_ts, r.exp_ts, r.result,
              r.volume, r.fee_mult, int(r.maker_fees)) for r in rows])
        self.db.commit()

    def markets(self, where: str = "1=1", params: tuple = ()) -> list[MarketRow]:
        cur = self.db.execute(
            "SELECT ticker, event_ticker, series_ticker, category, title, subtitle, "
            "strike_type, open_ts, close_ts, exp_ts, result, volume, fee_mult, maker_fees "
            f"FROM markets WHERE {where} ORDER BY close_ts", params)
        return [MarketRow(*row[:13], bool(row[13])) for row in cur]

    def markets_without_candles(self) -> list[MarketRow]:
        return self.markets("ticker NOT IN (SELECT ticker FROM candles)")

    def count(self, table: str) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    # -- candles --------------------------------------------------------------

    def put_candles(self, items: dict[str, list[Candle]]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO candles(ticker, data) VALUES (?,?)",
            [(t, json.dumps([[c.ts, c.bid, c.ask, c.volume, c.last, c.ask_low,
                              c.bid_high, c.trade_low, c.trade_high] for c in cs],
                            separators=(",", ":")))
             for t, cs in items.items()])
        self.db.commit()

    def candles(self, ticker: str) -> list[Candle]:
        row = self.db.execute("SELECT data FROM candles WHERE ticker=?", (ticker,)).fetchone()
        return decode_candles(row[0]) if row else []

    def iter_with_candles(self, where: str = "1=1", params: tuple = ()):
        """Yield (MarketRow, [Candle]) for every market that has candles."""
        cur = self.db.execute(
            "SELECT m.ticker, m.event_ticker, m.series_ticker, m.category, m.title, "
            "m.subtitle, m.strike_type, m.open_ts, m.close_ts, m.exp_ts, m.result, "
            "m.volume, m.fee_mult, m.maker_fees, c.data FROM markets m JOIN candles c "
            f"ON c.ticker = m.ticker WHERE {where} ORDER BY m.close_ts", params)
        for row in cur:
            yield MarketRow(*row[:13], bool(row[13])), decode_candles(row[14])


def decode_candles(data: str) -> list[Candle]:
    out = []
    for row in json.loads(data):
        t, b, a, v, l, *rest = row
        out.append(Candle(int(t), b, a, float(v or 0.0), l, *rest))
    return out
