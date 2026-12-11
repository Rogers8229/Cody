"""Trenches desk: each test maps to a rule in docs/TRENCHES.md.

Synthetic data only, so the suite runs without the market-data download.
"""
from __future__ import annotations

import inspect
import json

import numpy as np
import pytest

from cody.trenches.bots import BOTS, BotSignals, EntryTable, build_signals
from cody.trenches.config import TrenchesConfig, TrenchesConfigError
from cody.trenches.context import Ctx
from cody.trenches.data import MEMECOINS, Panel, check_symbol
from cody.trenches.engine import run
from cody.trenches.indicators import resample
from cody.trenches.learn import Learner
from cody.trenches.risk import Book, Order, RiskLayer

H0 = 438_000  # an hour index on a UTC midnight (2019-12-20)


def make_panel(T: int = 3000, coins=("BTCUSDT", "ETHUSDT", "SOLUSDT", "ADAUSDT"),
               seed: int = 3) -> Panel:
    rng = np.random.default_rng(seed)
    N = len(coins)
    drift = np.linspace(-0.0004, 0.0004, N)
    r = rng.normal(drift, 0.01, size=(T, N))
    r[T // 3: T // 2] -= 0.002                   # a selloff so trends appear
    c = 100 * np.exp(np.cumsum(r, axis=0))
    o = np.vstack([c[:1], c[:-1]])
    wig = np.abs(rng.normal(0, 0.004, size=(T, N)))
    h = np.maximum(o, c) * (1 + wig)
    l = np.minimum(o, c) * (1 - wig)
    q = rng.uniform(5e7, 2e8, size=(T, N))
    fe = np.zeros((T, N), bool)
    fe[::8] = True
    f = np.where(fe, rng.normal(0.0001, 0.0003, size=(T, N)), 0.0)
    z = np.zeros((T, N))
    return Panel(symbols=list(coins), hours=np.arange(H0, H0 + T, dtype=np.int64),
                 open=o, high=h, low=l, close=c, volume=q / c, qvol=q, trades=z,
                 tbqv=q / 2, funding=f, has_funding=np.ones(N, bool),
                 funding_event=fe)


# -- the desk trades everything except memecoins -----------------------------

def test_memecoins_and_stablecoins_are_refused():
    for s in ("DOGEUSDT", "1000PEPEUSDT", "WIF/USDT"):
        with pytest.raises(ValueError, match="memecoin"):
            check_symbol(s)
    with pytest.raises(ValueError, match="stablecoin"):
        check_symbol("USDCUSDT")
    assert check_symbol("eth/usdt") == "ETHUSDT"
    assert "DOGEUSDT" in MEMECOINS


# -- bias check: no signal may read a future bar ------------------------------

def _slice_panel(p: Panel, t: int) -> Panel:
    return p.slice(0, t + 1)


def test_no_lookahead_in_any_bot():
    """Signals at or before t are identical whether or not the future exists."""
    full = make_panel(T=2600)
    cfg = TrenchesConfig.preset("trenches")
    for b in cfg.bots.values():
        b.enabled = True
    sig_full = build_signals(Ctx(full), cfg)
    for cut in (1500, 2100):
        sig_cut = build_signals(Ctx(_slice_panel(full, cut)), cfg)
        for name, s in sig_full.items():
            a, b = s.entries, sig_cut[name].entries
            m = a.t <= cut
            assert np.array_equal(a.t[m], b.t), name
            assert np.array_equal(a.j[m], b.j), name
            assert np.allclose(a.stop[m], b.stop, equal_nan=True), name
            for ex in ("exit_long", "exit_short"):
                xa, xb = getattr(s, ex), getattr(sig_cut[name], ex)
                if xa is not None:
                    assert np.array_equal(xa[:cut + 1], xb), (name, ex)


# -- the hard risk layer: each gate with a deliberately invalid request -------

def _order(**kw) -> Order:
    d = dict(t=100, j=1, bot="trend_rider", side=1, ref=100.0, stop=94.0, atr=3.0,
             strength=1.0, regime="trend_up", regime_mult=1.0, tier_mult=1.0,
             learn_mult=1.0, benched=False, clustered=False, slip=0.0005)
    d.update(kw)
    return Order(**d)


def test_sizing_is_right_to_the_cent():
    cfg = TrenchesConfig.preset("trenches")
    dec = RiskLayer(cfg).check(_order(), Book(equity=10_000.0))
    # risk 1% of $10,000 = $100; per unit = $6 stop + 100 * 2 * (0.05% + 0.05%)
    assert dec.ok
    assert dec.risk_usd == pytest.approx(100.00, abs=0.005)
    assert dec.qty == pytest.approx(100 / 6.2)
    assert dec.notional == pytest.approx(1612.90, abs=0.01)


@pytest.mark.parametrize("change, reason", [
    (dict(stop=101.0), "bad data"),
    (dict(regime_mult=0.0), "regime off"),
    (dict(benched=True), "cell benched"),
])
def test_gates_reject_bad_orders(change, reason):
    cfg = TrenchesConfig.preset("trenches")
    assert RiskLayer(cfg).check(_order(**change), Book(equity=10_000.0)).reason == reason


def test_breakers_and_book_gates():
    cfg = TrenchesConfig.preset("trenches")
    rl = RiskLayer(cfg)
    book = Book(equity=10_000.0)
    rl.daily_halt = True
    assert rl.check(_order(), book).reason == "daily loss limit"
    rl.daily_halt = False
    rl.on_crisis(99)
    assert rl.check(_order(), book).reason == "crisis pause"
    rl.crisis_until = -1
    rl.on_mark(100, 10_000.0)
    rl.on_mark(101, 7_900.0)            # -21% from the peak
    assert rl.kills and rl.check(_order(t=102), book).reason == "kill switch"
    rl = RiskLayer(cfg)
    assert rl.check(_order(), Book(equity=1e4, held={1})).reason == "coin already held"
    assert rl.check(_order(), Book(equity=1e4, per_bot={"trend_rider": 99})).reason == "bot full"
    assert rl.check(_order(), Book(equity=1e4, n_positions=99)).reason == "desk full"
    # $50 account: 1% risk is $0.50, an $8 position, under the $10 minimum
    assert rl.check(_order(), Book(equity=50.0)).reason == "too small"


def test_shorts_refused_on_spot():
    cfg = TrenchesConfig.preset("trenches", "spot")
    dec = RiskLayer(cfg).check(_order(side=-1, stop=106.0), Book(equity=1e4))
    assert dec.reason == "shorts not allowed"
    assert cfg.leverage_cap == 1.0


def test_caps_shrink_instead_of_rejecting():
    cfg = TrenchesConfig.preset("trenches")
    full = RiskLayer(cfg).check(_order(), Book(equity=1e4))
    tight = RiskLayer(cfg).check(_order(), Book(equity=1e4, heat=750.0))
    assert tight.ok and tight.shrunk_by == "heat cap full"
    assert tight.risk_usd == pytest.approx(50.0)
    assert tight.risk_usd < full.risk_usd


def test_no_trade_ever_risks_more_than_the_ceiling():
    cfg = TrenchesConfig.preset("trenches")
    dec = RiskLayer(cfg).check(_order(learn_mult=1.5, tier_mult=1.0), Book(equity=1e4))
    assert dec.risk_pct <= cfg.limits.max_risk_pct + 1e-12


def test_sizing_has_no_memory_of_the_last_trade():
    params = inspect.signature(RiskLayer.check).parameters
    assert set(params) == {"self", "o", "book"}


def test_config_rejects_typos_and_reckless_limits(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("limits:\n  max_risk_pctt: 0.01\n")
    with pytest.raises(TrenchesConfigError, match="unknown key"):
        TrenchesConfig.load(p)
    p.write_text("limits:\n  max_risk_pct: 0.05\n")
    with pytest.raises(TrenchesConfigError, match="max_risk_pct"):
        TrenchesConfig.load(p)
    p.write_text("limits:\n  max_leverage: 10\n")
    with pytest.raises(TrenchesConfigError, match="max_leverage"):
        TrenchesConfig.load(p)


# -- the learning loop ---------------------------------------------------------

def test_learning_shrinks_then_benches_then_forgets():
    cfg = TrenchesConfig.preset("trenches").learn
    lr = Learner(cfg)
    assert lr.mult("x", "range", 1) == 1.0          # no evidence: neutral
    benched = False
    for i in range(60):
        benched |= lr.record("x", "range", 1, -1.0 if i % 4 else 0.5, t=i)
    assert benched and lr.benched("x", "range", 1, t=61)
    assert cfg.floor <= lr.mult("x", "range", 1) <= cfg.cap
    later = 61 + 24 * cfg.bench_days
    assert not lr.benched("x", "range", 1, t=later)  # back from the graveyard
    again = Learner.from_json(cfg, json.loads(json.dumps(lr.to_json())))
    assert again.shrunk_mean("x", "range", 1) == pytest.approx(lr.shrunk_mean("x", "range", 1))


def test_post_mortem_labels():
    lr = Learner(TrenchesConfig.preset("trenches").learn)
    assert lr.label(0.4, 1.0, False, 0.0, 0, "trail") == "+"
    assert lr.label(-1.6, 1.0, False, 0.0, 0, "stop") == "B"
    assert lr.label(-1.0, 0.25, False, 0.0, 0, "stop") == "C"
    assert lr.label(-1.0, 1.0, True, 0.0, 50, "stop") == "D"
    assert lr.label(-1.0, 1.0, False, 0.0, 50, "stop") == "A"


# -- the engine ------------------------------------------------------------------

def _one_trade(panel, t, j, side, stop, target):
    tbl = EntryTable(t=np.array([t]), j=np.array([j]), side=np.array([side], np.int8),
                     stop=np.array([stop]), target=np.array([target]),
                     strength=np.array([1.0]), atr=np.array([5.0]))
    cfg = TrenchesConfig.preset("trenches")
    cfg.start, cfg.end = "2019-12-20", None
    for name, b in cfg.bots.items():
        b.enabled = name == "breakout_scout"
    b = cfg.bots["breakout_scout"]
    b.regime = {r: [1, 1] for r in b.regime}
    cfg.learn.enabled = False
    return run(Ctx(panel), cfg, {"breakout_scout": BotSignals("breakout_scout", tbl)})


def test_stop_first_when_a_bar_touches_both():
    p = make_panel(T=1000)
    t, j = 800, 1
    c = p.close[t, j]
    p.open[t + 1, j] = c
    p.high[t + 1, j] = c * 1.10        # the target is touched...
    p.low[t + 1, j] = c * 0.90         # ...and so is the stop
    res = _one_trade(p, t, j, 1, c * 0.95, c * 1.05)
    tr = res.trades[0]
    assert tr["exit_reason"] == "stop"
    assert tr["r"] < -1.0              # stop slippage and fees make it worse than -1R


def test_gap_through_the_stop_fills_at_the_open():
    p = make_panel(T=1000)
    t, j = 800, 1
    c = p.close[t, j]
    p.open[t + 1, j], p.high[t + 1, j], p.low[t + 1, j] = c, c * 1.001, c * 0.999
    p.close[t + 1, j] = c
    p.open[t + 2, j], p.high[t + 2, j], p.low[t + 2, j] = c * 0.80, c * 0.81, c * 0.79
    res = _one_trade(p, t, j, 1, c * 0.95, np.nan)
    tr = res.trades[0]
    assert tr["exit_reason"] == "stop" and tr["exit"] < c * 0.80
    assert tr["r"] < -3.5              # a gap costs far more than 1R: label B
    assert tr["label"] == "B"


def test_entry_skipped_when_price_ran_past_the_chase_limit():
    p = make_panel(T=1000)
    t, j = 800, 1
    p.open[t + 1, j] = p.close[t, j] + 10 * 5.0       # 10 ATRs above the signal
    p.high[t + 1, j] = p.open[t + 1, j] * 1.01
    res = _one_trade(p, t, j, 1, p.close[t, j] * 0.95, np.nan)
    assert not res.trades and res.skipped_fills.get("chased") == 1


def test_a_full_backtest_runs_and_accounts_for_every_dollar():
    p = make_panel(T=3000)
    cfg = TrenchesConfig.preset("trenches")
    cfg.start, cfg.end = "2019-12-20", None
    res = run(Ctx(p), cfg)
    pnl = sum(t["pnl"] for t in res.trades)
    assert res.final_equity == pytest.approx(cfg.start_equity + pnl, rel=1e-9)
    for t in res.trades:
        assert t["risk_usd"] <= res.equity[res.t0] * cfg.limits.max_risk_pct * 1.6 + 1e-6


# -- paper trading pieces ------------------------------------------------------

def test_warmup_candles_resample_back_exactly():
    from cody.trenches.paper import _pseudo
    a = np.array([[H0, 10, 15, 8, 12, 500.0], [H0 + 24, 12, 13, 9, 9.5, 300.0]])
    b = _pseudo(a, 24)
    _, O, H, L, C, V = resample(b[:, 0].astype(int), *(b[:, k] for k in range(1, 6)), 24)
    assert np.allclose(np.c_[O, H, L, C, V], a[:, 1:])


def test_paper_code_cannot_place_orders():
    import cody.trenches.paper as paper
    src = inspect.getsource(paper)
    for word in ("AddOrder", "private/", "API-Sign", "api_key", "secret"):
        assert word not in src


# -- the overnight question ------------------------------------------------------

def test_moonshot_liquidates_before_the_goal_when_both_touch():
    from cody.trenches.moonshot import _nights
    T = 60
    o = np.full(T, 100.0)
    c = np.full(T, 100.0)
    h = np.full(T, 100.0)
    l = np.full(T, 100.0)
    h[30], l[30] = 150.0, 99.0        # the goal and liquidation in one bar
    out = _nights(o, h, l, c, np.array([25]), 1, 100, 21.0, 0.0005, 0.005)
    assert out[0] == 0.0
