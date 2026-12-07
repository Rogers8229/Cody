"""The Executor, the stop guard, take profit and the logger."""
from datetime import datetime, timezone

import pytest

from cody.config import NightConfig
from cody.night.book import PaperBook, fmt_price, trade_line
from cody.night.models import BearVerdict, BullCase, JudgeDecision, MarketView

NOW = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc).timestamp()
CFG = NightConfig()


def mv(price=1.0, liquidity=50_000.0, mint="M1", **kw) -> MarketView:
    base = dict(mint=mint, symbol="OMEGA", name="", dex="pumpswap",
                pair_address="P", price_usd=price, liquidity_usd=liquidity,
                market_cap_usd=46_000.0, volume_m5=1.0, volume_h1=1.0,
                buys_m5=1, sells_m5=1, buys_h1=1, sells_h1=1, change_m5=0.0,
                change_h1=0.0, pair_created_ts=NOW - 3600, ts=NOW)
    base.update(kw)
    return MarketView(**base)


def decision(usd=25.0, mint="M1", action="BUY") -> JudgeDecision:
    bull = BullCase(mint, "OMEGA", True, 0.5, ["1m volume 3.0x average"])
    return JudgeDecision(NOW, mint, "OMEGA", action, 0.5, usd,
                         "BUY OMEGA: clean contract", False, bull, BearVerdict([]))


def bought(price=1.0, liquidity=50_000.0, cfg=CFG) -> PaperBook:
    book = PaperBook(cfg, 50.0)
    book.buy(decision(), mv(price, liquidity), NOW)
    return book


def test_executor_only_buys_on_a_judge_buy():
    book = PaperBook(CFG, 50.0)
    with pytest.raises(ValueError):
        book.buy(decision(action="SKIP"), mv(), NOW)
    with pytest.raises(ValueError):
        book.buy("buy it", mv(), NOW)
    with pytest.raises(ValueError):
        book.buy(decision(mint="OTHER"), mv(), NOW)


def test_buy_pays_fee_network_fee_and_slippage():
    book = bought(price=1.0, liquidity=50_000.0)
    pos = book.positions["M1"]
    assert book.cash == pytest.approx(50.0 - 25.0 - 0.02)
    slip = 0.01 + 1.0 * 25.0 / 50_000.0
    assert pos.entry_price == pytest.approx(1.0 + slip)
    assert pos.qty == pytest.approx((25.0 - 0.25) / (1.0 + slip))


def test_a_round_trip_at_the_same_price_loses_the_costs():
    """$25 in and out at an unchanged price costs about 4% of the trade:
    1% fee each way, $0.02 network fee each way, ~1.05% slippage each way."""
    book = bought()
    book.close_all({"M1": mv(1.0)}, NOW + 60, "test")
    qty = 24.75 / 1.0105
    sell_fill = 1.0 - (0.01 + qty / 50_000.0)
    net_back = qty * sell_fill * 0.99 - 0.02
    assert book.cash == pytest.approx(50.0 - 25.02 + net_back)
    assert 50.0 - book.cash == pytest.approx(1.05, abs=0.01)


def test_stop_guard_sells_at_minus_twelve_percent():
    book = bought()
    entry = book.positions["M1"].entry_price
    assert book.exits({"M1": mv(entry * 0.90)}, NOW + 60) == []
    out = book.exits({"M1": mv(entry * 0.87)}, NOW + 120)
    assert len(out) == 1 and out[0].closes_position
    assert out[0].why.startswith("stop guard: -13%")
    assert "M1" not in book.positions


def test_stop_guard_fills_at_the_price_it_sees_even_through_a_gap():
    book = bought()
    entry = book.positions["M1"].entry_price
    out = book.exits({"M1": mv(entry * 0.40)}, NOW + 60)
    assert out[0].pnl_pct < -0.55  # a rug gaps straight through a -12% stop


def test_take_profit_sells_half_into_the_pump_then_trails():
    book = bought()
    entry = book.positions["M1"].entry_price
    qty0 = book.positions["M1"].qty
    tp = book.exits({"M1": mv(entry * 2.05)}, NOW + 600)
    assert len(tp) == 1 and not tp[0].closes_position
    assert "take profit: 2.0x, selling 50% into the pump" in tp[0].why
    assert book.positions["M1"].qty == pytest.approx(qty0 / 2)
    assert book.exits({"M1": mv(entry * 3.0)}, NOW + 900) == []  # rides it
    trail = book.exits({"M1": mv(entry * 2.2)}, NOW + 1200)  # -27% from peak
    assert trail[0].closes_position
    assert trail[0].why.startswith("trailing stop: -27%")
    assert sum(t.pnl_usd for t in book.trades if t.side == "SELL") > 0


def test_rug_guard_sells_when_the_pool_drains():
    book = bought(liquidity=50_000.0)
    entry = book.positions["M1"].entry_price
    out = book.exits({"M1": mv(entry * 0.95, liquidity=20_000.0)}, NOW + 60)
    assert out[0].why.startswith("rug guard: pool liquidity -60%")


def test_time_stop():
    book = bought()
    entry = book.positions["M1"].entry_price
    out = book.exits({"M1": mv(entry * 1.1)}, NOW + CFG.max_hold_min * 60 + 1)
    assert out[0].why.startswith("time stop")


def test_close_all_uses_the_last_known_price_when_the_feed_is_down():
    book = bought()
    book.exits({"M1": mv(1.3)}, NOW + 60)
    out = book.close_all({}, NOW + 120, "wake-up time: sold")
    assert out[0].why == "wake-up time: sold (last known price)"
    assert not book.positions


def test_sizes_never_depend_on_the_last_result():
    """No martingale: the Judge sizes from cash and the Bull's score only."""
    import inspect
    from cody.night.desk import judge
    params = set(inspect.signature(judge).parameters)
    assert not params & {"last_pnl", "last_trade", "streak", "trades"}


def test_book_survives_a_restart():
    book = bought()
    book.exits({"M1": mv(2.5)}, NOW + 60)
    again = PaperBook.from_dict(CFG, book.to_dict())
    assert again.cash == pytest.approx(book.cash)
    assert again.positions["M1"].took_profit
    assert len(again.trades) == len(book.trades)


def test_one_line_per_trade_says_why():
    book = bought()
    line = trade_line(book.trades[0])
    assert "BUY" in line and "OMEGA" in line
    assert line.endswith("| BUY OMEGA: clean contract")
    assert "\n" not in line


def test_price_format_for_tiny_coins():
    assert fmt_price(0.0000461) == "$0.00004610"
    assert fmt_price(2.5) == "$2.5000"
