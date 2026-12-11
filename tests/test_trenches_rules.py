"""Trenches: one test per hard risk rule and learning-loop rule.

Each test is written so it fails if its rule stops holding. The engine tests
check the risk layer's "final say": no position exists that it did not
approve, at no more than the size it approved.
"""
from __future__ import annotations

import json

import numpy as np
import pytest

from cody.trenches import risk as risk_mod
from cody.trenches.config import TrenchesConfig
from cody.trenches.context import Ctx
from cody.trenches.engine import run
from cody.trenches.learn import Learner
from cody.trenches.risk import NEVER, REASONS, Book, Decision, RiskLayer
from tests.test_trenches import _order, make_panel

EQ = 10_000.0


def cfg(mode: str = "trenches", venue: str = "perps") -> TrenchesConfig:
    return TrenchesConfig.preset(mode, venue)


# -- gate order: the first failing safety gate is the reason -------------------

def test_first_failing_gate_wins():
    rl = RiskLayer(cfg())
    rl.daily_halt = True
    rl.on_crisis(99)
    bad = _order(regime_mult=0.0, benched=True)
    book = Book(equity=EQ, held={1}, n_positions=99)
    assert rl.check(bad, book).reason == "daily loss limit"
    rl.daily_halt = False
    assert rl.check(bad, book).reason == "crisis pause"
    rl.crisis_until = -1
    assert rl.check(bad, book).reason == "regime off"


def test_bad_data_is_rejected_in_every_form():
    rl = RiskLayer(cfg())
    book = Book(equity=EQ)
    for change in (dict(ref=0.0), dict(ref=float("nan")), dict(stop=0.0),
                   dict(atr=0.0), dict(atr=float("nan")), dict(stop=100.0),
                   dict(side=-1)):                 # short with the stop below
        assert rl.check(_order(**change), book).reason == "bad data", change
    assert rl.check(_order(), Book(equity=0.0)).reason == "bad data"


# -- daily loss limit ------------------------------------------------------------

def test_daily_loss_limit_trips_at_the_limit_and_clears_next_day():
    c = cfg()
    rl = RiskLayer(c)
    rl.on_new_day(EQ)
    rl.on_mark(100, EQ * (1 - c.limits.daily_loss_pct) + 1.0)   # just above
    assert rl.check(_order(), Book(equity=EQ)).ok
    rl.on_mark(101, EQ * (1 - c.limits.daily_loss_pct))          # at the limit
    assert rl.check(_order(t=102), Book(equity=EQ)).reason == "daily loss limit"
    assert rl.daily_halts == 1
    rl.on_new_day(EQ * 0.96)
    assert rl.check(_order(t=125), Book(equity=EQ)).ok


# -- kill switch -------------------------------------------------------------------

def _trip_kill(rl: RiskLayer, t: int = 101) -> None:
    rl.on_mark(t - 1, EQ)
    rl.on_mark(t, EQ * (1 - rl.L.kill_switch_pct))
    rl.on_new_day(EQ * (1 - rl.L.kill_switch_pct))   # isolate from the daily limit


def test_kill_switch_backtest_pauses_then_returns_at_reduced_size():
    c = cfg()
    rl = RiskLayer(c)
    _trip_kill(rl)
    until = 101 + 24 * c.limits.kill_resume_days
    assert rl.check(_order(t=until - 1), Book(equity=8_000.0)).reason == "kill switch"
    back = rl.check(_order(t=until), Book(equity=8_000.0))
    full = RiskLayer(c).check(_order(t=until), Book(equity=8_000.0))
    assert back.ok
    assert back.risk_usd == pytest.approx(full.risk_usd * c.limits.kill_resume_risk)
    rl.on_mark(until + 1, EQ + 1)                     # a new high: full size again
    assert rl.check(_order(t=until + 2), Book(equity=8_000.0)).risk_usd == \
        pytest.approx(full.risk_usd)


def test_kill_switch_in_paper_waits_for_a_human():
    rl = RiskLayer(cfg(), manual_resumes=[])
    _trip_kill(rl)
    assert rl.kill_until == NEVER
    assert rl.check(_order(t=10**7), Book(equity=8_000.0)).reason == "kill switch"


def test_kill_switch_in_paper_resumes_only_after_the_human_does():
    rl = RiskLayer(cfg(), manual_resumes=[50, 900])   # 50 is before the kill
    _trip_kill(rl, t=101)
    assert rl.check(_order(t=899), Book(equity=8_000.0)).reason == "kill switch"
    assert rl.check(_order(t=900), Book(equity=8_000.0)).ok


def test_kill_switch_trips_once_per_drawdown_not_every_hour():
    rl = RiskLayer(cfg())
    _trip_kill(rl)
    for t in range(102, 130):
        rl.on_mark(t, EQ * 0.78)
    assert len(rl.kills) == 1


# -- caps shrink to what fits; when nothing fits the cap is the reason ----------

def test_position_cap_shrinks_a_tight_stop():
    c = cfg()
    dec = RiskLayer(c).check(_order(stop=99.9), Book(equity=EQ))
    assert dec.ok and dec.shrunk_by == "position cap"
    assert dec.notional == pytest.approx(c.limits.max_position_pct * EQ)


def test_leverage_cap_perps_and_spot():
    c = cfg()
    dec = RiskLayer(c).check(_order(), Book(equity=EQ, gross=2 * EQ - 1_000.0))
    assert dec.ok and dec.shrunk_by == "leverage cap full"
    assert dec.notional == pytest.approx(1_000.0)
    full = RiskLayer(c).check(_order(), Book(equity=EQ, gross=2 * EQ))
    assert not full.ok and full.reason == "leverage cap full"
    spot = cfg(venue="spot")
    dec = RiskLayer(spot).check(_order(), Book(equity=EQ, gross=EQ - 500.0))
    assert dec.ok and dec.notional == pytest.approx(500.0)


def test_heat_cap_rejects_when_full():
    c = cfg()
    dec = RiskLayer(c).check(_order(), Book(equity=EQ, heat=c.limits.max_heat_pct * EQ))
    assert not dec.ok and dec.reason == "heat cap full"


def test_cluster_cap_applies_only_to_btc_correlated_same_side_risk():
    c = cfg()
    room = c.limits.max_cluster_heat_pct * EQ - 450.0
    book = Book(equity=EQ, cluster_long=450.0)
    dec = RiskLayer(c).check(_order(clustered=True), book)
    assert dec.ok and dec.shrunk_by == "cluster cap full"
    assert dec.risk_usd == pytest.approx(room)
    assert RiskLayer(c).check(_order(clustered=False), book).shrunk_by == ""
    short = RiskLayer(c).check(_order(clustered=True, side=-1, stop=106.0), book)
    assert short.ok and short.shrunk_by == ""
    full = RiskLayer(c).check(_order(clustered=True),
                              Book(equity=EQ, cluster_long=c.limits.max_cluster_heat_pct * EQ))
    assert full.reason == "cluster cap full"


def test_minimum_order_size():
    c = cfg()
    ok = RiskLayer(c).check(_order(), Book(equity=70.0))     # $11.29 position
    assert ok.ok and ok.notional >= c.limits.min_notional_usd
    assert RiskLayer(c).check(_order(), Book(equity=60.0)).reason == "too small"


@pytest.mark.parametrize("mode", ["cautious", "balanced", "trenches"])
def test_no_multiplier_can_push_risk_past_the_ceiling(mode):
    c = cfg(mode)
    c.limits.risk_scale = 2.0
    dec = RiskLayer(c).check(_order(learn_mult=3.0, tier_mult=1.0, regime_mult=1.0),
                             Book(equity=EQ))
    assert dec.ok and dec.risk_pct <= c.limits.max_risk_pct + 1e-12


def test_every_reason_the_layer_returns_is_registered():
    # the engine stores reasons as REASON_ID; an unregistered one would crash it
    for name in ("leverage cap full", "heat cap full", "cluster cap full",
                 "too small", "kill switch", "daily loss limit", "crisis pause"):
        assert name in REASONS


# -- the risk layer has the final say inside the engine --------------------------

def _desk_cfg() -> TrenchesConfig:
    c = cfg()
    c.start, c.end = "2019-12-20", None
    return c


def test_engine_opens_nothing_when_the_risk_layer_says_no(monkeypatch):
    p = make_panel(T=3000)
    baseline = run(Ctx(p), _desk_cfg())
    assert baseline.trades, "the synthetic market should produce trades"
    # a "no" that still carries a size must not be traded on
    no = Decision(False, "kill switch", qty=1e6, risk_usd=1e6, notional=1e6)
    monkeypatch.setattr(risk_mod.RiskLayer, "check", lambda self, o, book: no)
    res = run(Ctx(p), _desk_cfg())
    assert res.trades == [] and res.open_positions == []
    assert res.final_equity == pytest.approx(_desk_cfg().start_equity)


def test_every_trade_was_approved_and_never_bigger_than_approved(monkeypatch):
    approved: dict[tuple, Decision] = {}
    real = risk_mod.RiskLayer.check

    def spy(self, o, book):
        d = real(self, o, book)
        if d.ok:
            approved[(o.t, o.bot, o.j, o.side)] = d
        return d

    monkeypatch.setattr(risk_mod.RiskLayer, "check", spy)
    res = run(Ctx(make_panel(T=3000)), _desk_cfg())
    assert res.trades
    for tr in res.trades:
        side = 1 if tr["side"] == "long" else -1
        key = (tr["entry_t"] - 1, tr["bot"], res.symbols.index(tr["symbol"]), side)
        assert key in approved, tr
        assert tr["qty"] <= approved[key].qty * (1 + 1e-9)
        assert tr["risk_usd"] <= approved[key].risk_usd + 1e-6


def test_a_better_fill_never_buys_more_than_was_approved(monkeypatch):
    """The fill opens closer to the stop than the signal price, so the same
    dollar risk would buy more units. The approved quantity still caps it."""
    from tests.test_trenches import _one_trade
    approved = []
    real = risk_mod.RiskLayer.check
    monkeypatch.setattr(risk_mod.RiskLayer, "check",
                        lambda self, o, book: approved.append(real(self, o, book))
                        or approved[-1])
    p = make_panel(T=1000)
    t, j = 800, 1
    c = p.close[t, j]
    op = c - 2.5                                       # half an ATR better
    p.open[t + 1, j], p.high[t + 1, j], p.low[t + 1, j], p.close[t + 1, j] = \
        op, op * 1.001, op * 0.999, op
    res = _one_trade(p, t, j, 1, c - 4.0, np.nan)
    assert approved and approved[0].ok and res.trades
    assert res.trades[0]["qty"] <= approved[0].qty * (1 + 1e-12)


def test_engine_honours_a_kill_that_waits_for_a_human():
    p = make_panel(T=3000)
    c = _desk_cfg()
    c.limits.kill_switch_pct = 0.01          # trip early on the synthetic market
    res = run(Ctx(p), c, kill_resumes_utc=[])
    assert res.risk.kills
    kill_t = res.risk.kills[0][0]
    assert all(t["entry_t"] <= kill_t + 1 for t in res.trades)


# -- the learning loop -------------------------------------------------------------

def lc():
    return TrenchesConfig.preset("trenches").learn


def test_no_verdict_before_the_minimum_sample():
    c = lc()
    lr = Learner(c)
    for i in range(c.bench_min_trades - 1):
        assert not lr.record("x", "range", 1, -1.0, t=i)
    assert not lr.benched("x", "range", 1, t=c.bench_min_trades)
    assert lr.record("x", "range", 1, -1.0, t=c.bench_min_trades)


def test_size_follows_evidence_within_floor_and_cap():
    c = lc()
    win, lose = Learner(c), Learner(c)
    for i in range(200):
        win.record("x", "trend_up", 1, 1.0, t=i)
        lose.record("x", "trend_up", 1, -0.3 if i % 2 else 0.1, t=i)
    assert win.mult("x", "trend_up", 1) == pytest.approx(c.cap)
    assert lose.mult("x", "trend_up", 1) < 1.0
    assert lose.mult("x", "trend_up", 1) >= c.floor
    c.enabled = False
    assert win.mult("x", "trend_up", 1) == 1.0


def test_few_trades_barely_move_the_size():
    lr = Learner(lc())
    lr.record("x", "range", 1, 2.0, t=0)              # one lucky trade
    assert lr.mult("x", "range", 1) < 1.25


def test_old_evidence_fades():
    lr = Learner(lc())
    for i in range(200):
        lr.record("x", "range", 1, 1.0, t=i)
    before = lr.shrunk_mean("x", "range", 1)
    for i in range(600):
        lr.record("x", "range", 1, 0.0, t=200 + i)
    assert lr.shrunk_mean("x", "range", 1) < before * 0.1


def test_evidence_overrides_the_switchboard_only_when_enabled_and_proven():
    c = lc()
    c.override_switchboard = True
    lr = Learner(c)
    for i in range(c.override_min_trades - 1):
        lr.record("x", "range", -1, 0.5, t=i)
    assert lr.regime_mult("x", "range", -1, prior=0.25, probe=0.25) == 0.25
    lr.record("x", "range", -1, 0.5, t=99)
    assert lr.regime_mult("x", "range", -1, prior=0.25, probe=0.25) == 1.0
    for i in range(c.override_min_trades + 20):
        lr.record("y", "trend_up", 1, -0.5, t=i)
    assert lr.regime_mult("y", "trend_up", 1, prior=1.0, probe=0.25) == 0.25
    c.override_switchboard = False
    assert lr.regime_mult("x", "range", -1, prior=0.25, probe=0.25) == 0.25


def test_learner_round_trips_through_json_for_paper_trading():
    lr = Learner(lc())
    for i in range(50):
        lr.record("trend_rider", "trend_down", -1, 0.3 if i % 3 else -1.0, t=i)
    again = Learner.from_json(lc(), json.loads(json.dumps(lr.to_json())))
    assert again.mult("trend_rider", "trend_down", -1) == \
        pytest.approx(lr.mult("trend_rider", "trend_down", -1))
    assert again.p_win("trend_rider", "trend_down", -1) == \
        pytest.approx(lr.p_win("trend_rider", "trend_down", -1))


def test_shipped_learner_file_loads():
    from pathlib import Path
    p = Path(__file__).resolve().parents[1] / "config" / "trenches_learner.json"
    lr = Learner.from_json(lc(), json.loads(p.read_text()))
    assert lr.cells
    for (bot, regime, side) in lr.cells:
        assert lc().floor <= lr.mult(bot, regime, side) <= lc().cap


# -- paper account: human resume is recorded and used -------------------------------

def test_resume_is_recorded_in_the_paper_account(tmp_path):
    from cody.trenches.paper import resume
    assert "No paper account" in resume(str(tmp_path))
    (tmp_path / "state.json").write_text(json.dumps({"start": "2026-12-01 00:00"}))
    msg = resume(str(tmp_path))
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(state["kill_resumes"]) == 1 and state["kill_resumes"][0] in msg


def test_paper_desk_passes_resumes_to_the_engine(monkeypatch, tmp_path):
    import cody.trenches.engine as eng
    import cody.trenches.paper as paper
    seen = {}

    def fake_run(ctx, cfg, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")

    monkeypatch.setattr(eng, "run", fake_run)
    monkeypatch.setattr(paper, "build_panel", lambda store, syms: make_panel(T=500))
    state = {"pairs": {}, "desk": "base", "venue": "perps",
             "start": "2019-12-25 00:00", "equity": 1000.0}
    with pytest.raises(RuntimeError):
        paper.run_desk(tmp_path, state, print)
    assert seen["kill_resumes_utc"] == [] and seen["close_at_end"] is False
