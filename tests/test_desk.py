"""The five-agent desk: one test per rule line of prompts/five-agent-desk.md."""
import inspect
from dataclasses import replace

import pytest

from cody.desk import Desk, DeskRules, PairMarket, RuleBook, RuleError
from cody.desk.agents import (
    OpenPosition, auditor, closer, finder, judge, judge_score, stager,
)
from cody.desk.market import PairView
from cody.desk.rules import parse_amend

R = DeskRules()


def view(**kw) -> PairView:
    d = dict(mint="M", symbol="$M", ts=0.0, age_s=600.0, price=1.0,
             liquidity_usd=50_000.0, top10_pct=0.15, dev_pct=0.01,
             mint_renounced=True, lp_locked=True, holders=2_000,
             buy_pressure=0.75, vol_liq_ratio=3.0, change_15m=0.0,
             dev_sent_to_exchange=False)
    d.update(kw)
    return PairView(**d)


def pos(entry=1.0, qty=100.0) -> OpenPosition:
    return OpenPosition(mint="M", symbol="$M", entry_ts=0.0, entry_price=entry,
                        qty0=qty, qty=qty, stop_price=entry * 0.75, peak=entry,
                        cost_usd=entry * qty, score=90, why="")


@pytest.fixture(scope="module")
def run():
    return Desk(PairMarket(seed=7).generate()).run()


# --- Finder: rules 1-2 -----------------------------------------------------
def test_rule1_liquidity_under_20k_skipped():
    assert finder(R, view(liquidity_usd=19_999)).rule == "1"
    assert finder(R, view(liquidity_usd=20_000)) is None


def test_rule2_older_than_6h_skipped():
    assert finder(R, view(age_s=6 * 3600 + 1)).rule == "2"
    assert finder(R, view(age_s=6 * 3600)) is None


# --- Auditor: rules 3-4 ----------------------------------------------------
def test_rule3_top10_above_35_killed():
    assert auditor(R, view(top10_pct=0.36)).rule == "3"
    assert auditor(R, view(top10_pct=0.35)) is None


def test_rule4_dev_above_5_or_mint_not_renounced_killed():
    assert auditor(R, view(dev_pct=0.051)).rule == "4"
    assert auditor(R, view(mint_renounced=False)).rule == "4"
    assert auditor(R, view()) is None


def test_every_rule_beats_the_judge():
    bad = view(top10_pct=0.60)          # would score high on everything else
    assert judge_score(view())[0] >= 80
    assert auditor(R, bad) is not None  # killed before the Judge ever runs


# --- Judge -----------------------------------------------------------------
def test_judge_passes_only_80_plus_and_writes_why():
    kill, score, why = judge(R, view())
    assert kill is None and score >= 80 and why
    kill, score, _ = judge(R, view(holders=100, buy_pressure=0.4, vol_liq_ratio=0.1))
    assert kill is not None and score < 80


# --- Stager: rules 5-6 -----------------------------------------------------
def test_rule5_size_is_4pct_of_current_book_only():
    _, t = stager(R, 1_000.0, view())
    assert t.notional_usd == pytest.approx(40.0)
    params = set(inspect.signature(stager).parameters)
    assert params == {"r", "book_equity", "v"}  # no last trade, no score


def test_rule6_stop_set_before_entry_at_minus_25():
    _, t = stager(R, 100.0, view())
    assert t.stop_frac == pytest.approx(0.75)


def test_slippage_over_3pct_refused():
    kill, t = stager(R, 100_000.0, view(liquidity_usd=50_000))
    assert t is None and kill.rule == "limit"


def test_rule6_stop_never_moved_down():
    p = pos()
    p.raise_stop(0.9)
    with pytest.raises(ValueError):
        p.raise_stop(0.8)


# --- Closer: rule 7 and exits ---------------------------------------------
def test_rule7_dev_to_exchange_sells_everything_even_in_profit():
    p = pos()
    out = closer(R, p, view(price=1.8, dev_sent_to_exchange=True))
    assert [(o.qty, o.cause) for o in out] == [(100.0, "rule 7")]


def test_stop_exit():
    out = closer(R, pos(), view(price=0.74))
    assert out[0].cause == "rule 6 stop" and out[0].qty == 100.0


def test_exit_ladder_50_at_100_25_at_200_trail_rest():
    p = pos()
    a = closer(R, p, view(price=2.0))
    assert [(o.cause, o.qty) for o in a] == [("tp1", 50.0)]
    p.qty -= 50
    b = closer(R, p, view(price=3.0))
    assert [(o.cause, o.qty) for o in b] == [("tp2", 25.0)]
    p.qty -= 25
    assert closer(R, p, view(price=4.0)) == []           # new peak
    c = closer(R, p, view(price=4.0 * 0.70))             # 30% below peak
    assert [(o.cause, o.qty) for o in c] == [("trail", 25.0)]


def test_time_stop_off_by_default_and_optional():
    p = pos()
    assert closer(R, p, view(ts=10 * 86_400, price=1.0)) == []
    r = replace(R, max_hold_s=3600.0)
    assert closer(r, pos(), view(ts=3600, price=1.0))[0].cause == "time stop"


# --- Rulebook: only the operator changes rules, one per day ---------------
def test_one_rule_change_per_day_and_logged():
    b = RuleBook()
    ch = b.amend("trail_pct", 0.25, day="day 9")
    assert (ch.old, ch.new) == (0.30, 0.25) and b.rules.trail_pct == 0.25
    with pytest.raises(RuleError):
        b.amend("stop_pct", 0.20, day="day 9")
    with pytest.raises(RuleError):
        DeskRules.from_dict({"stop_pct": 0.2, "yolo": True})


def test_rules_are_frozen():
    with pytest.raises(Exception):
        R.stop_pct = 0.5  # type: ignore[misc]


def test_yaml_matches_the_prompt():
    assert DeskRules.load("config/desk.yaml") == DeskRules()


def test_parse_amend():
    assert parse_amend("trail_pct=0.25") == ("trail_pct", 0.25)
    assert parse_amend("max_open=4") == ("max_open", 4)
    assert parse_amend("max_hold_s=86400") == ("max_hold_s", 86400.0)


# --- Desk: limits, daily stop, logs, reports ------------------------------
def test_capital_cap_and_no_rule_breaks(run):
    assert run.start_equity == 100.0
    assert run.rule_breaks == 0


def test_limits_hold(run):
    assert run.max_open_seen <= 6
    ts = run.entry_times
    for i, t in enumerate(ts):
        assert sum(1 for x in ts[i:] if x < t + 3600) <= 3


def test_never_reenters_a_coin(run):
    mints = [t.mint for t in run.trades]
    assert len(mints) == len(set(mints))


def test_kill_and_trade_lines_have_required_fields(run):
    for line in run.log:
        if "  KILL  " in line:
            assert ("rule " in line or "judge" in line)
        if "  TRADE  " in line:
            assert "entry" in line and "stop" in line and "size $" in line
            assert "reason:" in line


def test_reports_at_0800_and_2000(run):
    times = [r.split("  REPORT")[0][-5:] for r in run.reports]
    assert set(times) == {"08:00", "20:00"} and len(times) == 18
    assert all("HONESTY:" in r for r in run.reports)


def test_deterministic():
    a = Desk(PairMarket(seed=3, days=2).generate()).run()
    b = Desk(PairMarket(seed=3, days=2).generate()).run()
    assert a.end_equity == b.end_equity and a.log == b.log


def test_daily_stop_halts_new_entries():
    tape = PairMarket(seed=7, days=9).generate()
    tight = RuleBook(replace(DeskRules(), daily_stop_pct=0.001))
    res = Desk(tape, book=tight).run()
    assert any("HALT" in l for l in res.log)
    halted_day = {int(l.split()[0][1:]) for l in res.log if "HALT" in l}
    for l in res.log:
        if "  TRADE  " in l:
            d = int(l.split()[0][1:])
            hhmm = l.split()[1]
            halt_times = [x.split()[1] for x in res.log
                          if "HALT" in x and int(x.split()[0][1:]) == d]
            if halt_times:
                assert hhmm <= halt_times[0]
    assert halted_day


def test_amendment_applied_at_midnight_and_logged():
    tape = PairMarket(seed=7, days=3).generate()
    d = Desk(tape, amendments={3: ("trail_pct", 0.25)})
    res = d.run()
    assert d.book.rules.trail_pct == 0.25
    assert any("RULE CHANGE  trail_pct: 0.3 -> 0.25" in l for l in res.log)
