"""The calibration study: does any simple, mechanical Kalshi rule make money
after fees, on real history, out of sample?

Method
------
For every settled market we replay its hourly quotes. A *rule* is a cell of

    window   hours before the scheduled expiry        1-3, 3-12, 12-48, 48-168
    bucket   price of the contract bought             2-10c, 10-30c, 30-70c, 70-90c, 90-98c
    mode     taker (buy at the ask, pay taker fee) or maker (rest a bid, fill
             only if the market later trades or offers strictly through it)
    category Sports, Crypto, Financials, Weather, ...

A rule enters a market at the first hourly bar inside its window where the
liquidity gates pass and the contract's price sits in its bucket, then holds to
settlement. Each market can be entered on the YES side or the NO side.

No look-ahead
-------------
- Hours-to-expiry is measured from ``expected_expiration_time``, which is fixed
  when the market is listed. ``close_time`` is not used for timing: markets that
  close early close *because* something happened, so timing entries from it
  would leak the outcome.
- Liquidity gates use only volume traded before the entry bar.
- Rules are chosen on the TRAIN period and scored on the later TEST period.

Statistics
----------
Return on stake is ``sum(pnl) / sum(cost)``. Its standard error is clustered
by event (markets in the same event, e.g. ten strikes of one temperature, are
not independent): ``SE = sqrt(sum_e (S_e - R C_e)^2) / sum_e C_e``.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from multiprocessing import Pool
from pathlib import Path

import numpy as np

from .fees import fee_per_contract, order_fee
from .store import Candle, MarketRow, Store

WINDOWS = ((1, 3), (3, 12), (12, 48), (48, 168))
BUCKETS = ((0.02, 0.10), (0.10, 0.30), (0.30, 0.70), (0.70, 0.90), (0.90, 0.98))
MODES = ("taker", "maker", "touch")
# "maker": a resting bid fills only if the market trades/offers THROUGH it (pessimistic:
#          you are only filled when the price is moving against you).
# "touch": fills if the market merely reaches the bid (optimistic: assumes you were
#          first in the queue). Reported as an upper bound, never selected as a rule.
SELECTABLE_MODES = (0, 1)
CATEGORIES = ("Sports", "Crypto", "Financials", "Commodities", "Weather",
              "Economics", "Entertainment", "Politics", "Mentions", "Other")
_CAT_MAP = {"Climate and Weather": "Weather", "Elections": "Politics"}

TRADE_DTYPE = np.dtype([
    ("window", "i1"), ("bucket", "i1"), ("mode", "i1"), ("cat", "i1"),
    ("side", "i1"),            # 1 = YES, 0 = NO
    ("event", "i8"), ("market", "i8"),
    ("entry_ts", "i8"), ("settle_ts", "i8"),
    ("price", "f8"), ("fee_pc", "f8"), ("fee_mult", "f4"), ("maker_fees", "i1"),
    ("payoff", "i1"), ("cap", "f8"),
])


@dataclass
class StudyConfig:
    max_spread: float = 0.10        # YES ask - YES bid at entry
    min_pre_volume: float = 200.0   # contracts traded before the entry bar
    maker_rest_hours: int = 2       # a resting bid lives this long, then is cancelled
    fee_order_size: int = 100       # contracts per order when costing fees
    liquidity_frac: float = 0.10    # max share of average hourly volume we take


def category_index(cat: str) -> int:
    c = _CAT_MAP.get(cat, cat)
    return CATEGORIES.index(c) if c in CATEGORIES else CATEGORIES.index("Other")


def bucket_index(p: float) -> int:
    for i, (lo, hi) in enumerate(BUCKETS):
        if lo <= p < hi:
            return i
    return -1


def window_index(hours: float) -> int:
    for i, (lo, hi) in enumerate(WINDOWS):
        if lo <= hours < hi:
            return i
    return -1


def h64(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "little", signed=True)


def _maker_fill(candles: list[Candle], start: int, end_ts: int, side: int,
                price: float, strict: bool = True) -> tuple[int, float] | None:
    """First bar after ``start`` (index) where a resting bid at ``price`` fills.

    Strict: someone must trade or offer *through* our price, so queue position
    cannot flatter the result. Returns (bar index, bar volume) or None.
    """
    for j in range(start + 1, len(candles)):
        c = candles[j]
        if c.ts > end_ts:
            return None
        e = 0.0 if strict else 1e-9
        if side == 1:   # bid for YES at price: fills if YES traded/offered below it
            if (c.ask_low is not None and c.ask_low < price + e) or \
               (c.trade_low is not None and c.trade_low < price + e):
                return j, c.volume
        else:           # bid for NO at price == offer YES at 1 - price
            yes = 1.0 - price
            if (c.bid_high is not None and c.bid_high > yes - e) or \
               (c.trade_high is not None and c.trade_high > yes - e):
                return j, c.volume
    return None


def market_trades(m: MarketRow, candles: list[Candle], cfg: StudyConfig) -> list[tuple]:
    """Every rule cell's first entry in this market, as TRADE_DTYPE tuples."""
    out: list[tuple] = []
    if not candles:
        return out
    cat = category_index(m.category)
    ev, mk = h64(m.event_ticker), h64(m.ticker)
    anchor = m.anchor_ts
    taken: set[tuple[int, int, int, int]] = set()
    cum_vol = 0.0
    first_ts = candles[0].ts - 3600
    for i, c in enumerate(candles):
        cum_vol += c.volume        # we act at this bar's close, so its volume is known
        hours = (anchor - c.ts) / 3600.0
        w = window_index(hours)
        if w < 0 or c.ts >= m.close_ts:
            continue
        if c.bid is None or c.ask is None or c.ask - c.bid > cfg.max_spread or c.ask <= c.bid:
            continue
        if cum_vol < cfg.min_pre_volume:
            continue
        avg_hourly = cum_vol / max((c.ts - first_ts) / 3600.0, 1.0)
        cap = cfg.liquidity_frac * avg_hourly
        for mode in (0, 1, 2):
            for side in (1, 0):
                if mode == 0:   # taker: buy at the ask of this side
                    price = c.ask if side == 1 else 1.0 - c.bid
                else:           # maker: join the bid of this side
                    price = c.bid if side == 1 else 1.0 - c.ask
                price = round(price, 4)
                b = bucket_index(price)
                if b < 0:
                    continue
                key = (w, b, mode, side)
                if key in taken:
                    continue
                entry_ts, size_cap = c.ts, cap
                if mode >= 1:
                    end_ts = min(c.ts + cfg.maker_rest_hours * 3600,
                                 anchor - WINDOWS[w][0] * 3600, m.close_ts)
                    fill = _maker_fill(candles, i, end_ts, side, price, strict=(mode == 1))
                    if fill is None:
                        continue   # the order rests and is cancelled: no trade, try later bars
                    j, vol = fill
                    entry_ts = candles[j].ts
                    size_cap = min(cap, 0.5 * vol) if vol > 0 else cap
                taken.add(key)
                fee = fee_per_contract(price, m.fee_mult, maker=(mode >= 1),
                                       maker_fees=m.maker_fees,
                                       contracts=cfg.fee_order_size)
                win = (m.result == "yes") == (side == 1)
                out.append((w, b, mode, cat, side, ev, mk, entry_ts, m.close_ts,
                            price, fee, m.fee_mult, int(m.maker_fees), int(win), size_cap))
    return out


def _trades_from_db(args: tuple[str, StudyConfig]) -> np.ndarray:
    path, cfg = args
    st = Store(path)
    rows: list[tuple] = []
    for m, cs in st.iter_with_candles():
        rows.extend(market_trades(m, cs, cfg))
    st.close()
    return np.array(rows, dtype=TRADE_DTYPE)


def build_trades(db_paths: list[str], cfg: StudyConfig, workers: int = 4) -> np.ndarray:
    if len(db_paths) == 1 or workers <= 1:
        parts = [_trades_from_db((p, cfg)) for p in db_paths]
    else:
        with Pool(min(workers, len(db_paths))) as pool:
            parts = pool.map(_trades_from_db, [(p, cfg) for p in db_paths])
    t = np.concatenate(parts) if parts else np.zeros(0, dtype=TRADE_DTYPE)
    t.sort(order="entry_ts")
    return t


# --- statistics ---------------------------------------------------------------

@dataclass
class CellStats:
    n: int
    events: int
    roi: float          # sum(pnl) / sum(cost)
    se: float           # event-clustered standard error of roi
    win_rate: float
    avg_price: float
    pnl_per_contract: float

    @property
    def lo95(self) -> float:
        return self.roi - 1.96 * self.se

    @property
    def hi95(self) -> float:
        return self.roi + 1.96 * self.se


def cell_stats(t: np.ndarray) -> CellStats | None:
    if len(t) == 0:
        return None
    cost = t["price"] + t["fee_pc"]
    pnl = t["payoff"] - cost
    ev, inv = np.unique(t["event"], return_inverse=True)
    S = np.bincount(inv, weights=pnl)
    C = np.bincount(inv, weights=cost)
    R = S.sum() / C.sum()
    se = math.sqrt(float(((S - R * C) ** 2).sum())) / C.sum()
    return CellStats(n=len(t), events=len(ev), roi=float(R), se=float(se),
                     win_rate=float(t["payoff"].mean()),
                     avg_price=float(t["price"].mean()),
                     pnl_per_contract=float(pnl.mean()))


def cell_key(w: int, b: int, mode: int, cat: int | None) -> str:
    lo, hi = WINDOWS[w]
    plo, phi = BUCKETS[b]
    c = "All" if cat is None else CATEGORIES[cat]
    return f"{MODES[mode]:5} {lo:>3}-{hi:<3}h {int(plo*100):>2}-{int(phi*100):<2}c {c}"


def select(t: np.ndarray, w: int, b: int, mode: int, cat: int | None) -> np.ndarray:
    mask = (t["window"] == w) & (t["bucket"] == b) & (t["mode"] == mode)
    if cat is not None:
        mask &= t["cat"] == cat
    return t[mask]


@dataclass
class Rule:
    window: int
    bucket: int
    mode: int
    cat: int | None
    train: CellStats
    test: CellStats | None = None

    @property
    def key(self) -> str:
        return cell_key(self.window, self.bucket, self.mode, self.cat)

    def mask(self, t: np.ndarray) -> np.ndarray:
        m = (t["window"] == self.window) & (t["bucket"] == self.bucket) & (t["mode"] == self.mode)
        if self.cat is not None:
            m &= t["cat"] == self.cat
        return m


def grid(t: np.ndarray, min_events: int = 1) -> list[Rule]:
    rules = []
    for w in range(len(WINDOWS)):
        for b in range(len(BUCKETS)):
            for mode in SELECTABLE_MODES:
                for cat in [None] + list(range(len(CATEGORIES))):
                    s = cell_stats(select(t, w, b, mode, cat))
                    if s and s.events >= min_events:
                        rules.append(Rule(w, b, mode, cat, s))
    return rules


# --- portfolio simulation -------------------------------------------------------

@dataclass
class PortfolioConfig:
    start_equity: float = 1000.0
    stake_frac: float = 0.05        # of current equity per trade
    max_order_usd: float = 250.0
    min_contracts: int = 10         # below this, fee rounding eats the edge
    max_per_event: int = 2          # correlated strikes of one event
    max_exposure_frac: float = 1.0  # cash is the hard limit anyway


@dataclass
class PortfolioResult:
    start_equity: float
    end_equity: float
    trades: int
    wins: int
    max_drawdown: float
    days: float
    fees: float
    avg_exposure_frac: float
    skipped_cash: int
    skipped_size: int
    curve: list[tuple[int, float]] = field(default_factory=list)

    @property
    def total_return(self) -> float:
        return self.end_equity / self.start_equity - 1.0


def simulate_portfolio(t: np.ndarray, cfg: PortfolioConfig) -> PortfolioResult:
    """Replay trades in time order with real cash limits and whole contracts.

    Positions are carried at cost until they settle, so drawdown is measured on
    realised equity: it understates swings inside a position's life.
    """
    import heapq

    t = np.sort(t, order="entry_ts")
    cash = cfg.start_equity
    locked = 0.0
    book: list[tuple[int, float, float]] = []      # heap of (settle_ts, payout, cost)
    per_event: dict[int, int] = {}
    seen_mkt: set[int] = set()
    peak = cfg.start_equity
    max_dd = 0.0
    trades = wins = skipped_cash = skipped_size = 0
    fees = exposure_sum = 0.0
    curve: list[tuple[int, float]] = []

    def settle_until(ts: int) -> None:
        nonlocal cash, locked, peak, max_dd
        while book and book[0][0] <= ts:
            s_ts, pay, cost = heapq.heappop(book)
            cash += pay
            locked -= cost
            eq = cash + locked
            peak = max(peak, eq)
            max_dd = max(max_dd, 1.0 - eq / peak)
            curve.append((s_ts, eq))

    for r in t:
        settle_until(int(r["entry_ts"]))
        mkt, ev = int(r["market"]), int(r["event"])
        if mkt in seen_mkt or per_event.get(ev, 0) >= cfg.max_per_event:
            continue
        equity = cash + locked
        price = float(r["price"])
        stake = min(cfg.stake_frac * equity, cfg.max_order_usd)
        contracts = int(min(stake / price, float(r["cap"])))
        if contracts < cfg.min_contracts:
            skipped_size += 1
            continue
        fee = order_fee(contracts, price, float(r["fee_mult"]),
                        maker=bool(r["mode"] >= 1), maker_fees=bool(r["maker_fees"]))
        cost = contracts * price + fee
        if cost > cash or locked + cost > cfg.max_exposure_frac * equity:
            skipped_cash += 1
            continue
        cash -= cost
        locked += cost
        fees += fee
        heapq.heappush(book, (int(r["settle_ts"]), contracts * float(r["payoff"]), cost))
        exposure_sum += locked / equity
        seen_mkt.add(mkt)
        per_event[ev] = per_event.get(ev, 0) + 1
        trades += 1
        wins += int(r["payoff"])
    settle_until(2**62)
    days = (int(t["settle_ts"].max()) - int(t["entry_ts"].min())) / 86400 if len(t) else 0.0
    return PortfolioResult(cfg.start_equity, cash, trades, wins, max_dd, days, fees,
                           exposure_sum / trades if trades else 0.0,
                           skipped_cash, skipped_size, curve)


def db_paths_from(arg: str) -> list[str]:
    p = Path(arg)
    if p.is_dir():
        return sorted(str(x) for x in p.glob("*.sqlite"))
    return [str(p)]


# --- the study, end to end ---------------------------------------------------------

def _fmt(s: CellStats | None) -> str:
    if s is None:
        return "      (no trades)"
    return (f"n={s.n:6d} ev={s.events:5d} px={s.avg_price:.3f} win={s.win_rate:.3f} "
            f"roi={s.roi * 100:+6.2f}% [{s.lo95 * 100:+6.2f}, {s.hi95 * 100:+6.2f}]")


def run_study(db_paths: list[str], split_frac: float = 0.6, cfg: StudyConfig | None = None,
              pcfg: PortfolioConfig | None = None, min_events: int = 40,
              log=print) -> dict:
    cfg = cfg or StudyConfig()
    pcfg = pcfg or PortfolioConfig()
    t = build_trades(db_paths, cfg)
    if len(t) == 0:
        log("no trades: collect data first")
        return {}
    ts = np.sort(t["settle_ts"])
    split_ts = int(ts[int(len(ts) * split_frac)])
    train = t[t["settle_ts"] < split_ts]
    test = t[t["entry_ts"] >= split_ts]   # nothing in TEST was entered before the split
    from datetime import datetime, timezone
    day = lambda x: datetime.fromtimestamp(int(x), timezone.utc).strftime("%Y-%m-%d")
    log(f"candidate entries: {len(t):,} from {len(np.unique(t['market'])):,} markets, "
        f"{len(np.unique(t['event'])):,} events")
    log(f"TRAIN settles {day(t['entry_ts'].min())} .. {day(split_ts)}  ({len(train):,})")
    log(f"TEST  enters  {day(split_ts)} .. {day(t['settle_ts'].max())}  ({len(test):,})")

    log("\n== Baseline: every market, every window, by price bucket (TRAIN+TEST) ==")
    for mode in range(len(MODES)):
        for b in range(len(BUCKETS)):
            sel = t[(t["mode"] == mode) & (t["bucket"] == b)]
            log(f"  {MODES[mode]:5} {int(BUCKETS[b][0]*100):>2}-{int(BUCKETS[b][1]*100):<2}c  "
                f"{_fmt(cell_stats(sel))}")

    log("\n== Baseline by category, maker vs taker (TRAIN+TEST) ==")
    for c in range(len(CATEGORIES)):
        for mode in range(len(MODES)):
            sel = t[(t["mode"] == mode) & (t["cat"] == c)]
            if len(sel):
                log(f"  {CATEGORIES[c]:13} {MODES[mode]:5} {_fmt(cell_stats(sel))}")

    rules = grid(train, min_events=min_events)
    n_cells = len(rules)
    chosen = [r for r in rules if r.train.lo95 > 0]
    # prefer the most specific cell when a category cell and its "All" parent both pass
    chosen.sort(key=lambda r: -r.train.lo95)
    log(f"\n== Rule selection on TRAIN: {n_cells} cells with >= {min_events} events, "
        f"{len(chosen)} pass (95% lower bound > 0) ==")
    log("   with this many cells, ~2.5% pass by luck alone: TEST decides")
    for r in chosen:
        r.test = cell_stats(test[r.mask(test)])
        log(f"  {r.key:36} TRAIN {_fmt(r.train)}")
        log(f"  {'':36} TEST  {_fmt(r.test)}")

    survivors = [r for r in chosen if r.test and r.test.events >= 15 and r.test.roi > 0]
    log(f"\n== {len(survivors)} of {len(chosen)} selected rules are still profitable in TEST ==")
    out = {"split_ts": split_ts, "cells": n_cells,
           "survivors": [{"window": r.window, "bucket": r.bucket, "mode": r.mode,
                          "cat": r.cat, "rule": r.key,
                          "test_lo95": r.test.lo95, "test_roi": r.test.roi}
                         for r in survivors],
           "chosen": [{"rule": r.key, "train": r.train.__dict__,
                       "test": r.test.__dict__ if r.test else None} for r in chosen]}
    if chosen:
        mask = np.zeros(len(test), dtype=bool)
        for r in chosen:
            mask |= r.mask(test)
        res = simulate_portfolio(test[mask], pcfg)
        log("\n== Portfolio replay of ALL train-selected rules on TEST (no peeking) ==")
        log(f"  start ${res.start_equity:,.2f} -> end ${res.end_equity:,.2f} "
            f"({res.total_return * 100:+.2f}%) over {res.days:.1f} days")
        log(f"  trades {res.trades}, win rate {res.wins / max(res.trades, 1) * 100:.1f}%, "
            f"fees ${res.fees:,.2f}, max drawdown {res.max_drawdown * 100:.2f}%")
        log(f"  skipped: {res.skipped_size} too small for the book, {res.skipped_cash} no cash")
        out["portfolio"] = {k: v for k, v in res.__dict__.items() if k != "curve"}
        out["portfolio"]["curve"] = res.curve
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Kalshi calibration study")
    ap.add_argument("--db", default="data/parts", help="sqlite file or folder of them")
    ap.add_argument("--split", type=float, default=0.6)
    ap.add_argument("--min-events", type=int, default=40)
    ap.add_argument("--equity", type=float, default=1000.0)
    ap.add_argument("--out", default="outputs/kalshi_study.json")
    ap.add_argument("--bot-config", default=None,
                    help="also write the surviving rules as a bot config")
    a = ap.parse_args(argv)
    out = run_study(db_paths_from(a.db), a.split, min_events=a.min_events,
                    pcfg=PortfolioConfig(start_equity=a.equity))
    if a.bot_config and out:
        from dataclasses import asdict
        from .bot import BotConfig, LiveRule
        rules = [LiveRule.from_cell(r["window"], r["bucket"], r["mode"], r["cat"])
                 for r in out.get("survivors", [])]
        cfg = asdict(BotConfig(rules=rules))
        Path(a.bot_config).write_text(json.dumps(cfg, indent=1))
        print(f"wrote {a.bot_config} with {len(rules)} rule(s) that held up out of sample")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=1, default=float))
    print(f"\nwrote {a.out}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
