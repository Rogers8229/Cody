"""Unit tests for research/backtest.py: the next-bar fill and the cost model."""
import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("scipy")

from research.backtest import backtest, deflated_sharpe  # noqa: E402

OPENS = [100.0, 110.0, 121.0, 100.0, 90.0, 99.0]


def bars(opens=OPENS):
    idx = pd.date_range("2024-01-01", periods=len(opens), freq="B")
    return pd.DataFrame({"open": opens, "close": opens}, index=idx)


def sig(values, b):
    return pd.Series(values, index=b.index, dtype=float)


# ---- next-bar fill -------------------------------------------------------

def test_signal_at_close_fills_at_next_open():
    b = bars()
    # Long decided at the close of bar 0: earns open 1 -> open 2, never bar 0's move.
    r = backtest(b, sig([1, 0, 0, 0, 0, 0], b), fee_bps=0, slip_bps=0)
    assert r.iloc[0] == 0.0
    assert r.iloc[1] == pytest.approx(121 / 110 - 1)
    assert r.iloc[2:].abs().sum() == 0.0


def test_signal_never_earns_the_bar_it_was_decided_on():
    b = bars()
    # Signal turns on at bar 2. The jump from open 1 to open 2 (+10%) must not count.
    r = backtest(b, sig([0, 0, 1, 1, 1, 1], b), fee_bps=0, slip_bps=0)
    assert r.iloc[:3].abs().sum() == 0.0
    assert r.iloc[3] == pytest.approx(90 / 100 - 1)
    assert r.iloc[4] == pytest.approx(99 / 90 - 1)


def test_short_earns_the_negative_of_the_next_bar():
    b = bars()
    r = backtest(b, sig([0, 0, -1, 0, 0, 0], b), fee_bps=0, slip_bps=0)
    assert r.iloc[3] == pytest.approx(-(90 / 100 - 1))


def test_last_bar_signal_is_never_filled():
    b = bars()
    r = backtest(b, sig([0, 0, 0, 0, 0, 1], b), fee_bps=0, slip_bps=0)
    assert len(r) == len(b) - 1  # the final bar has no next open
    assert r.abs().sum() == 0.0


def test_changing_the_future_does_not_change_the_past():
    b1, b2 = bars(), bars(OPENS[:-1] + [500.0])
    s = [1, 1, 1, 1, 0, 0]
    r1 = backtest(b1, sig(s, b1), fee_bps=0, slip_bps=0)
    r2 = backtest(b2, sig(s, b2), fee_bps=0, slip_bps=0)
    pd.testing.assert_series_equal(r1.iloc[:-1], r2.iloc[:-1])


# ---- cost model ----------------------------------------------------------

def flat_bars(n=6):
    return bars([100.0] * n)


def test_holding_costs_nothing_after_entry():
    b = flat_bars()
    r = backtest(b, sig([1, 1, 1, 1, 1, 1], b), fee_bps=5, slip_bps=5)
    assert r.iloc[1] == pytest.approx(-10 / 1e4)  # entry only
    assert r.iloc[2:].sum() == 0.0


def test_round_trip_costs_twice_the_one_way_cost():
    b = flat_bars()
    r = backtest(b, sig([1, 0, 0, 0, 0, 0], b), fee_bps=5, slip_bps=5)
    assert r.sum() == pytest.approx(-2 * 10 / 1e4)


def test_reversal_costs_two_units_of_turnover():
    b = flat_bars()
    r = backtest(b, sig([1, -1, -1, -1, -1, -1], b), fee_bps=5, slip_bps=5)
    assert r.iloc[1] == pytest.approx(-10 / 1e4)   # 0 -> +1
    assert r.iloc[2] == pytest.approx(-20 / 1e4)   # +1 -> -1


def test_exit_is_charged_not_refunded():
    b = flat_bars()
    r = backtest(b, sig([1, 0, 0, 0, 0, 0], b), fee_bps=5, slip_bps=5)
    assert (r <= 0).all()


def test_cost_scales_linearly_with_fees_and_slippage():
    b = flat_bars()
    s = sig([1, 0, -1, 0, 1, 0], b)
    one = backtest(b, s, fee_bps=5, slip_bps=5).sum()
    two = backtest(b, s, fee_bps=10, slip_bps=10).sum()
    assert two == pytest.approx(2 * one)
    assert backtest(b, s, fee_bps=7, slip_bps=0).sum() == pytest.approx(
        backtest(b, s, fee_bps=0, slip_bps=7).sum())


def test_no_trades_no_cost():
    b = flat_bars()
    assert backtest(b, sig([0] * 6, b)).abs().sum() == 0.0


# ---- deflated Sharpe -----------------------------------------------------

def test_deflated_sharpe_falls_as_trials_rise():
    rng = np.random.default_rng(0)
    daily = pd.Series(rng.normal(0.0005, 0.01, 2520))
    dsr = [deflated_sharpe(daily, n, 0.0005) for n in (2, 10, 100, 1000)]
    assert all(a > b for a, b in zip(dsr, dsr[1:]))


def test_deflated_sharpe_rejects_noise_after_many_trials():
    rng = np.random.default_rng(1)
    daily = pd.Series(rng.normal(0.0, 0.01, 2520))
    assert deflated_sharpe(daily, 1000, 0.001) < 0.95


def test_zero_variance_means_no_deflation():
    rng = np.random.default_rng(2)
    daily = pd.Series(rng.normal(0.001, 0.01, 2520))
    # With sr_var = 0, SR0 = 0 and DSR is the probabilistic Sharpe ratio against zero.
    assert deflated_sharpe(daily, 50, 0.0) == pytest.approx(deflated_sharpe(daily, 2, 0.0))
    assert deflated_sharpe(daily, 2, 0.0) > 0.95
