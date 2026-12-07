"""Replay candles through the real engine and a pretend exchange.

Each candle becomes four price points (open, nearer extreme, other extreme,
close), and the bot takes a turn at every point, so stops see the lows and
take-profits see the highs. It never sees a candle's future.

`run_sessions` cuts history into back-to-back sessions (12 hours by default),
each a fresh run with the full budget, the way the bot is meant to be run.
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass, field
from typing import Any, Sequence

from ..backtest.metrics import max_drawdown
from .config import KarateConfig
from .engine import STOP_LOSS, TAKE_PROFIT, KarateBot, RoundTrip, iso
from .grid import timeframe_seconds
from .paper import PaperExchange, ReplayFeed, make_market


def backtest_market(cfg: KarateConfig) -> dict[str, Any]:
    """Binance SOL/USDT's order rules ($0.01 tick, 0.001 lot, $5 minimum)."""
    return make_market(cfg.symbol, fee_pct=cfg.fee_pct)


@dataclass
class BacktestResult:
    start: str
    end: str
    hours: float
    start_price: float
    end_price: float
    buy_hold_pct: float
    end_equity: float
    return_pct: float
    max_drawdown_pct: float
    round_trips: int
    take_profits: int
    stop_losses: int
    wins: int
    fees: float
    time_in_market_pct: float
    halted_by_risk: bool
    halt_reason: str
    trips: list[RoundTrip] = field(default_factory=list, repr=False)

    def as_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k != "trips"}
        return {k: round(v, 6) if isinstance(v, float) else v for k, v in d.items()}


def run_backtest(cfg: KarateConfig, candles: Sequence[Sequence[float]], *,
                 warmup: int | None = None, quiet: bool = True) -> BacktestResult:
    """Trade `candles[warmup:]`; the warmup candles only seed the volatility
    estimate."""
    warmup = cfg.atr_period + 2 if warmup is None else warmup
    feed = ReplayFeed(candles, timeframe_s=timeframe_seconds(cfg.timeframe),
                      spread_pct=cfg.paper_spread_pct, start=warmup)
    ex = PaperExchange(feed, symbol=cfg.symbol, market=backtest_market(cfg),
                       balances={cfg.quote: cfg.capital}, fee_pct=cfg.fee_pct,
                       slippage_pct=cfg.paper_slippage_pct)
    bot = KarateBot(cfg, ex, clock=feed.now)
    logger = logging.getLogger("cody.karate")
    level = logger.level
    if quiet:
        logger.setLevel(logging.WARNING)
    try:
        bot.start()
        while True:
            bot.tick()
            if bot.halted or not feed.advance():
                break
        risk_halt = bot.halted
        bot.shutdown("end of data")
    finally:
        logger.setLevel(level)
    traded = candles[warmup:]
    first, last = float(traded[0][1]), float(traded[-1][4])
    trips = bot.trips
    equity = bot.equity()
    tf = timeframe_seconds(cfg.timeframe)
    return BacktestResult(
        start=iso(traded[0][0] / 1000), end=iso(traded[-1][0] / 1000 + tf),
        hours=len(traded) * tf / 3600, start_price=first, end_price=last,
        buy_hold_pct=(last / first - 1) * 100, end_equity=equity,
        return_pct=(equity / cfg.capital - 1) * 100,
        max_drawdown_pct=max_drawdown([cfg.capital] + [v for _, v in bot.curve]) * 100,
        round_trips=len(trips),
        take_profits=sum(1 for t in trips if t.reason == TAKE_PROFIT),
        stop_losses=sum(1 for t in trips if t.reason == STOP_LOSS),
        wins=sum(1 for t in trips if t.pnl > 0), fees=bot.fees_paid,
        time_in_market_pct=100 * bot.ticks_in_market / bot.ticks if bot.ticks else 0.0,
        halted_by_risk=risk_halt, halt_reason=bot.halt_reason if risk_halt else "",
        trips=trips)


def run_sessions(cfg: KarateConfig, candles: Sequence[Sequence[float]],
                 hours: float | None = None) -> list[BacktestResult]:
    """Back-to-back sessions of `hours`, each starting fresh with the full
    budget. The candles before each session warm up its volatility estimate."""
    hours = cfg.duration_h if hours is None else hours
    warm = cfg.atr_period + 2
    n = int(round(hours * 3600 / timeframe_seconds(cfg.timeframe)))
    if n < 1:
        raise ValueError("session is shorter than one candle")
    results = []
    start = warm
    while start + n <= len(candles):
        results.append(run_backtest(cfg, candles[start - warm: start + n],
                                    warmup=warm))
        start += n
    return results


def summarize(results: Sequence[BacktestResult]) -> dict[str, Any]:
    if not results:
        return {"sessions": 0}
    rets = [r.return_pct for r in results]
    return {
        "sessions": len(results),
        "profitable": sum(1 for r in rets if r > 0),
        "median_return_pct": round(statistics.median(rets), 4),
        "mean_return_pct": round(statistics.fmean(rets), 4),
        "best_return_pct": round(max(rets), 4),
        "worst_return_pct": round(min(rets), 4),
        "mean_buy_hold_pct": round(statistics.fmean(r.buy_hold_pct for r in results), 4),
        "round_trips": sum(r.round_trips for r in results),
        "stop_losses": sum(r.stop_losses for r in results),
        "risk_halts": sum(1 for r in results if r.halted_by_risk),
        "fees": round(sum(r.fees for r in results), 4),
        "worst_drawdown_pct": round(max(r.max_drawdown_pct for r in results), 4),
    }
