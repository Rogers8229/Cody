"""The Harvester's study: fees, quote parsing, fills, and no look-ahead."""
import numpy as np
import pytest

from cody.kalshi.collect import market_row, parse_candle, plan_batches
from cody.kalshi.fees import ceil_cent, fee_per_contract, order_fee
from cody.kalshi.store import Candle, MarketRow, Store
from cody.kalshi.study import (
    TRADE_DTYPE, PortfolioConfig, StudyConfig, bucket_index, cell_stats,
    market_trades, simulate_portfolio, window_index)

H = 3600


def mk(**kw) -> MarketRow:
    d = dict(ticker="T-1", event_ticker="EV-1", series_ticker="EV", category="Sports",
             title="t", subtitle="s", strike_type="", open_ts=0, close_ts=100 * H,
             exp_ts=100 * H, result="yes", volume=10_000.0, fee_mult=1.0, maker_fees=False)
    d.update(kw)
    return MarketRow(**d)


def bar(h_before_exp: float, bid, ask, vol=500.0, **kw) -> Candle:
    return Candle(ts=int(100 * H - h_before_exp * H), bid=bid, ask=ask, volume=vol,
                  last=None, **kw)


# --- fees -------------------------------------------------------------------------

def test_fee_rounds_up_to_the_cent_per_order():
    assert order_fee(100, 0.50) == 1.75            # 0.07 * 100 * .25, exact
    assert order_fee(1, 0.95) == 0.01              # 0.0033 rounds UP to a cent
    assert order_fee(100, 0.95) == 0.34            # 0.3325 -> 0.34


def test_fee_rounding_punishes_tiny_orders():
    # the reason the bot has a minimum order size
    assert fee_per_contract(0.95, contracts=1) > 2.5 * fee_per_contract(0.95, contracts=100)


def test_maker_is_free_unless_the_series_charges_makers():
    assert order_fee(100, 0.5, maker=True) == 0.0
    assert order_fee(100, 0.5, maker=True, maker_fees=True) == ceil_cent(0.0175 * 25)


def test_fee_multiplier_scales_the_fee():
    assert order_fee(100, 0.5, multiplier=0.5) == ceil_cent(0.875)


def test_fee_rejects_impossible_prices():
    with pytest.raises(ValueError):
        order_fee(10, 1.0)


# --- parsing ------------------------------------------------------------------------

def test_empty_book_sides_become_no_quote():
    c = parse_candle({"end_period_ts": 10, "volume_fp": "0",
                      "yes_bid": {"close_dollars": "0.0000", "high_dollars": "0.0000"},
                      "yes_ask": {"close_dollars": "1.0000", "low_dollars": "1.0000"},
                      "price": {}})
    assert c.bid is None and c.ask is None and c.ask_low is None and c.bid_high is None
    assert c.trade_low is None   # no volume, no trade range


def test_candle_parses_dollar_fields():
    c = parse_candle({"end_period_ts": 10, "volume_fp": "12.00",
                      "yes_bid": {"close_dollars": "0.4100", "high_dollars": "0.4300"},
                      "yes_ask": {"close_dollars": "0.4400", "low_dollars": "0.4200"},
                      "price": {"close_dollars": "0.4200", "low_dollars": "0.4000",
                                "high_dollars": "0.4500"}})
    assert (c.bid, c.ask, c.ask_low, c.bid_high) == (0.41, 0.44, 0.42, 0.43)
    assert (c.trade_low, c.trade_high, c.volume) == (0.40, 0.45, 12.0)


def test_parlays_and_unsettled_markets_are_not_collected():
    base = {"ticker": "A-1", "event_ticker": "A-1", "result": "yes", "market_type": "binary",
            "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-01-02T00:00:00Z",
            "expected_expiration_time": "2026-01-02T01:00:00Z", "volume_fp": "5"}
    assert market_row(base, {}) is not None
    assert market_row({**base, "mve_collection_ticker": "X"}, {}) is None
    assert market_row({**base, "result": "void"}, {}) is None
    assert market_row({**base, "market_type": "scalar"}, {}) is None


def test_batches_respect_the_candle_cap():
    rows = [mk(ticker=f"T{i}", open_ts=0, close_ts=200 * H) for i in range(500)]
    for lo, hi, tickers in plan_batches(rows, lookback_s=168 * H, max_candles=9_500):
        assert len(tickers) * ((hi - lo) // H + 2) <= 9_500
    assert sum(len(b[2]) for b in plan_batches(rows, 168 * H)) == 500


def test_store_round_trip(tmp_path):
    st = Store(tmp_path / "k.sqlite")
    st.put_markets([mk()])
    st.put_candles({"T-1": [bar(5, 0.4, 0.45, ask_low=0.41, bid_high=0.44,
                                trade_low=0.40, trade_high=0.46)]})
    (m, cs), = list(st.iter_with_candles())
    assert m.ticker == "T-1" and m.anchor_ts == 100 * H
    assert cs[0].ask_low == 0.41 and cs[0].trade_high == 0.46
    st.close()


# --- the study's entry logic ----------------------------------------------------------

def test_windows_and_buckets():
    assert window_index(2) == 0 and window_index(3) == 1 and window_index(200) == -1
    assert bucket_index(0.95) == 4 and bucket_index(0.99) == -1 and bucket_index(0.01) == -1


def test_taker_buys_at_the_ask_and_pays_taker_fee():
    t = market_trades(mk(), [bar(10, 0.40, 0.44, vol=1000)], StudyConfig())
    yes_taker = [r for r in t if r[2] == 0 and r[4] == 1]
    assert yes_taker and yes_taker[0][9] == 0.44
    assert yes_taker[0][10] == pytest.approx(order_fee(100, 0.44) / 100)
    no_taker = [r for r in t if r[2] == 0 and r[4] == 0]
    assert no_taker[0][9] == pytest.approx(0.60)       # NO ask = 1 - YES bid


def test_timing_uses_scheduled_expiry_not_actual_close():
    # The market closed early (something happened). A bar 2h before the
    # *actual* close is 50h before the scheduled expiry: it must fall in the
    # 48-168h window, not the 1-3h window.
    m = mk(close_ts=52 * H, exp_ts=100 * H)
    t = market_trades(m, [Candle(ts=50 * H, bid=0.40, ask=0.44, volume=1000, last=None)],
                      StudyConfig())
    assert t and all(r[0] == 3 for r in t)


def test_bars_after_the_market_closed_are_ignored():
    m = mk(close_ts=50 * H)
    assert market_trades(m, [Candle(ts=60 * H, bid=0.4, ask=0.44, volume=1000, last=None)],
                         StudyConfig()) == []


def test_liquidity_gate_uses_only_volume_traded_so_far():
    thin = [bar(10, 0.40, 0.44, vol=50)]
    assert market_trades(mk(volume=1e9), thin, StudyConfig(min_pre_volume=200)) == []


def test_wide_spread_is_rejected():
    assert market_trades(mk(), [bar(10, 0.30, 0.60, vol=1000)], StudyConfig()) == []


def test_maker_only_fills_when_the_market_trades_through_the_bid():
    cfg = StudyConfig(maker_rest_hours=2)
    # bid 0.40 for YES; next bar trades at exactly 0.40 (queue risk): no fill
    at = [bar(10, 0.40, 0.44, vol=1000), bar(9, 0.40, 0.44, trade_low=0.40, ask_low=0.41)]
    assert not [r for r in market_trades(mk(), at, cfg) if r[2] == 1 and r[4] == 1]
    # next bar trades at 0.39: someone sold through us, we are filled at 0.40
    through = [bar(10, 0.40, 0.44, vol=1000), bar(9, 0.38, 0.42, trade_low=0.39)]
    fills = [r for r in market_trades(mk(), through, cfg) if r[2] == 1 and r[4] == 1]
    assert fills and fills[0][9] == 0.40 and fills[0][10] == 0.0   # maker: no fee
    assert fills[0][7] == through[1].ts                               # entered at the fill


def test_maker_order_expires():
    cfg = StudyConfig(maker_rest_hours=1)
    late = [bar(10, 0.40, 0.44, vol=1000), bar(9, 0.40, 0.44), bar(8, 0.40, 0.44),
            bar(7, 0.38, 0.42, trade_low=0.30)]
    fills = [r for r in market_trades(mk(), late, cfg) if r[2] == 1 and r[4] == 1]
    # the first bid expired; a re-posted bid (at 0.40 from the 8h bar) is what fills
    assert fills and fills[0][7] == late[3].ts


def test_payoff_follows_the_side_bought():
    t = market_trades(mk(result="no"), [bar(10, 0.40, 0.44, vol=1000)], StudyConfig())
    assert all(r[13] == (1 if r[4] == 0 else 0) for r in t)


# --- statistics and the portfolio ------------------------------------------------------

def _trades(rows):
    return np.array(rows, dtype=TRADE_DTYPE)


def row(event=1, market=1, entry=0, settle=10, price=0.5, payoff=1, cap=1e9, mode=0, fee=0.0):
    return (0, 2, mode, 0, 1, event, market, entry, settle, price, fee, 1.0, 0, payoff, cap)


def test_roi_and_clustered_error():
    t = _trades([row(event=1, market=1, payoff=1), row(event=1, market=2, payoff=0),
                 row(event=2, market=3, payoff=1), row(event=3, market=4, payoff=0)])
    s = cell_stats(t)
    assert s.roi == pytest.approx(0.0) and s.events == 3 and s.se > 0


def test_portfolio_respects_cash_and_whole_contracts():
    t = _trades([row(market=i, event=i, entry=i, settle=1000, price=0.5) for i in range(100)])
    res = simulate_portfolio(t, PortfolioConfig(start_equity=100, stake_frac=0.5,
                                                max_order_usd=1e9, min_contracts=1))
    assert res.skipped_cash > 0            # it ran out of cash instead of borrowing
    assert res.end_equity >= 0


def test_portfolio_caps_trades_per_event():
    t = _trades([row(market=i, event=7, entry=i) for i in range(5)])
    res = simulate_portfolio(t, PortfolioConfig(max_per_event=2, min_contracts=1))
    assert res.trades == 2


def test_portfolio_skips_orders_too_small_for_the_book():
    t = _trades([row(cap=3)])
    res = simulate_portfolio(t, PortfolioConfig(min_contracts=10))
    assert res.trades == 0 and res.skipped_size == 1


def test_touch_mode_is_the_optimistic_bound():
    # a trade AT our bid fills the optimistic "touch" model but not the strict one
    at = [bar(10, 0.40, 0.44, vol=1000), bar(9, 0.40, 0.44, trade_low=0.40, ask_low=0.41)]
    t = market_trades(mk(), at, StudyConfig())
    assert [r for r in t if r[2] == 2 and r[4] == 1]        # touch: filled
    assert not [r for r in t if r[2] == 1 and r[4] == 1]    # strict: not filled


def test_touch_mode_is_never_selected_as_a_rule():
    from cody.kalshi.study import SELECTABLE_MODES
    assert 2 not in SELECTABLE_MODES
