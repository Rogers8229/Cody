"""Rule engine: fills at the next open, no look-ahead, costs applied."""
from datetime import datetime, timedelta, timezone

import pytest

from cody.desk.data import Bar, synthetic_bars
from cody.research.rules import (Rule, buy_and_hold, rule_grid, run_rule,
                                 sma_cross)


def flat_bars(n=50, price=100.0):
    t0 = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return [Bar(t0 + timedelta(days=i), price, price, price, price, 1.0)
            for i in range(n)]


def test_hold_matches_price_change_minus_costs():
    bars = synthetic_bars("X/USDT", 400, seed=1)
    r = run_rule(buy_and_hold(), bars, "X", 100, 399, fee_bps=0, slippage_bps=0)
    # bought at bar 101's open, marked at bar 399's close
    assert r.total_return == pytest.approx(bars[399].close / bars[101].open - 1)


def test_costs_lose_money_on_flat_prices():
    r = run_rule(buy_and_hold(), flat_bars(), "X", 0, 49, fee_bps=10, slippage_bps=5)
    assert -0.003 < r.total_return < 0


def test_a_rule_cannot_profit_from_the_bar_it_trades_on():
    # A cheating rule that "knows" tomorrow's close still only fills at
    # tomorrow's open, so a jump that happens overnight is not captured.
    bars = flat_bars(10)
    t0 = bars[0].ts
    bars[5] = Bar(t0 + timedelta(days=5), 200.0, 200.0, 200.0, 200.0, 1.0)
    bars[6:] = [Bar(t0 + timedelta(days=i), 200.0, 200.0, 200.0, 200.0, 1.0)
                for i in range(6, 10)]
    peek = Rule("peek", (), "cheat", lambda b: (
        lambda _, t, pos: int(t + 1 < len(b) and b[t + 1].close > b[t].close)))
    r = run_rule(peek, bars, "X", 0, 9, fee_bps=0, slippage_bps=0)
    assert r.total_return == pytest.approx(0.0)


def test_grid_is_small_and_named():
    grid = rule_grid()
    assert 10 <= len(grid) <= 25
    assert len({r.name for r in grid}) == len(grid)
    assert sma_cross(20, 50).name == "sma_cross(20, 50)"
