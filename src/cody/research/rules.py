"""Trading rules and a single honest engine to test them.

Every rule sees closes (and highs/lows) up to and including bar t and returns
the position it wants: 1 (long) or 0 (flat). The engine fills that decision at
bar t+1's OPEN, with fees and slippage. No rule can see the bar it trades on.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ..desk.data import Bar

Signal = Callable[[list[Bar], int, int], int]   # (bars, t, current_pos) -> target


# ---------------------------------------------------------------- helpers
def _sma(xs: list[float], end: int, n: int) -> float | None:
    if end + 1 < n:
        return None
    return sum(xs[end + 1 - n: end + 1]) / n


def _rsi(closes: list[float], end: int, n: int) -> float | None:
    if end < n:
        return None
    gains = losses = 0.0
    for i in range(end - n + 1, end + 1):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100 - 100 / (1 + rs)


# ---------------------------------------------------------------- rules
@dataclass(frozen=True)
class Rule:
    family: str
    params: tuple
    describe: str
    make: Callable[[list[Bar]], Signal] = field(compare=False, repr=False)

    @property
    def name(self) -> str:
        return f"{self.family}{self.params}"


def sma_cross(fast: int, slow: int) -> Rule:
    def make(bars):
        c = [b.close for b in bars]

        def sig(_, t, pos):
            f, s = _sma(c, t, fast), _sma(c, t, slow)
            return 0 if s is None else int(f > s)
        return sig
    return Rule("sma_cross", (fast, slow),
                f"long while {fast}-day average > {slow}-day average", make)


def donchian(entry: int, exit_: int) -> Rule:
    def make(bars):
        hi = [b.high for b in bars]
        lo = [b.low for b in bars]
        c = [b.close for b in bars]

        def sig(_, t, pos):
            if t < entry:
                return 0
            if pos == 0:
                return int(c[t] > max(hi[t - entry:t]))
            return int(not c[t] < min(lo[t - exit_:t]))
        return sig
    return Rule("breakout", (entry, exit_),
                f"buy a close above the {entry}-day high, sell a close below "
                f"the {exit_}-day low", make)


def tsmom(lookback: int) -> Rule:
    def make(bars):
        c = [b.close for b in bars]

        def sig(_, t, pos):
            return 0 if t < lookback else int(c[t] > c[t - lookback])
        return sig
    return Rule("momentum", (lookback,),
                f"long while price is above its level {lookback} days ago", make)


def rsi_revert(n: int, buy: float, sell: float) -> Rule:
    def make(bars):
        c = [b.close for b in bars]

        def sig(_, t, pos):
            r = _rsi(c, t, n)
            if r is None:
                return 0
            if pos == 0:
                return int(r < buy)
            return int(r < sell)
        return sig
    return Rule("rsi_dip", (n, buy, sell),
                f"buy when {n}-day RSI < {buy}, sell when it rises above {sell}",
                make)


def bollinger_revert(n: int, k: float) -> Rule:
    def make(bars):
        c = [b.close for b in bars]

        def sig(_, t, pos):
            m = _sma(c, t, n)
            if m is None:
                return 0
            sd = math.sqrt(sum((x - m) ** 2 for x in c[t + 1 - n:t + 1]) / n)
            if pos == 0:
                return int(c[t] < m - k * sd)
            return int(c[t] < m)
        return sig
    return Rule("band_dip", (n, k),
                f"buy below the {n}-day band ({k} std), sell back at the average",
                make)


def trend_with_vol_filter(slow: int, vol_n: int) -> Rule:
    """Trend, but stand aside when short-term volatility is above its 1y median."""
    def make(bars):
        c = [b.close for b in bars]
        rets = [0.0] + [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
        vols: list[float] = []
        for t in range(len(c)):
            w = rets[max(1, t - vol_n + 1):t + 1]
            m = sum(w) / len(w) if w else 0.0
            vols.append(math.sqrt(sum((x - m) ** 2 for x in w) / len(w)) if w else 0.0)

        def sig(_, t, pos):
            s = _sma(c, t, slow)
            if s is None or t < 365:
                return 0
            med = sorted(vols[t - 365:t])[182]
            return int(c[t] > s and vols[t] <= med)
        return sig
    return Rule("calm_trend", (slow, vol_n),
                f"long above the {slow}-day average, only while {vol_n}-day "
                "volatility is below its 1-year median", make)


def buy_and_hold() -> Rule:
    return Rule("hold", (), "buy on day one and hold",
                lambda bars: (lambda _, t, pos: 1))


def rule_grid() -> list[Rule]:
    """A small, fixed menu. Every family gets a few settings, no more."""
    return [
        *(sma_cross(f, s) for f, s in ((10, 30), (20, 50), (50, 100), (50, 200))),
        *(donchian(e, x) for e, x in ((20, 10), (55, 20), (100, 50))),
        *(tsmom(n) for n in (30, 90, 180)),
        *(rsi_revert(n, b, s) for n, b, s in ((14, 30, 55), (14, 25, 50), (2, 10, 70))),
        *(bollinger_revert(n, k) for n, k in ((20, 2.0), (20, 2.5))),
        *(trend_with_vol_filter(s, v) for s, v in ((50, 20), (100, 30))),
    ]


# ---------------------------------------------------------------- engine
@dataclass
class Result:
    rule: str
    family: str
    symbol: str
    start: str
    end: str
    total_return: float
    cagr: float
    max_drawdown: float
    sharpe: float
    trades: int
    exposure: float
    win_rate: float

    def row(self) -> dict:
        return {k: (round(v, 4) if isinstance(v, float) else v)
                for k, v in self.__dict__.items()}


def run_rule(rule: Rule, bars: list[Bar], symbol: str, start_idx: int,
             end_idx: int, fee_bps: float = 10, slippage_bps: float = 5) -> Result:
    """Trade bars[start_idx..end_idx]. Earlier bars are only warm-up history."""
    fee, slip = fee_bps / 1e4, slippage_bps / 1e4
    sig = rule.make(bars)
    cash, qty, pos, pending = 1.0, 0.0, 0, None
    curve, daily, trades, wins, held = [1.0], [], 0, 0, 0
    entry_cost = 0.0
    prev_eq = 1.0
    for t in range(start_idx, end_idx + 1):
        b = bars[t]
        if pending is not None and pending != pos:
            if pending == 1:
                px = b.open * (1 + slip)
                entry_cost = cash
                qty, cash = cash * (1 - fee) / px, 0.0
                trades += 1
            else:
                px = b.open * (1 - slip)
                cash, qty = qty * px * (1 - fee), 0.0
                wins += cash > entry_cost
            pos = pending
        pending = None
        eq = cash + qty * b.close
        daily.append(eq / prev_eq - 1)
        prev_eq = eq
        curve.append(eq)
        held += pos
        if t < end_idx:
            pending = sig(bars, t, pos)
    if pos == 1:                       # mark an open trade as a win/loss too
        wins += curve[-1] > entry_cost
    years = max((end_idx - start_idx + 1) / 365, 1e-9)
    total = curve[-1] - 1
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = max(mdd, 1 - v / peak)
    mean = sum(daily) / len(daily)
    sd = math.sqrt(sum((x - mean) ** 2 for x in daily) / max(1, len(daily) - 1))
    return Result(rule.name, rule.family, symbol,
                  bars[start_idx].ts.date().isoformat(),
                  bars[end_idx].ts.date().isoformat(), total,
                  (1 + total) ** (1 / years) - 1 if total > -1 else -1.0, mdd,
                  mean / sd * math.sqrt(365) if sd else 0.0, trades,
                  held / (end_idx - start_idx + 1),
                  wins / trades if trades else 0.0)
