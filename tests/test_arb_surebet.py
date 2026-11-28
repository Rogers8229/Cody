"""Sure-bet scanner. The core invariant: every opportunity it returns pays at
least the total stake back plus profit, whichever outcome wins."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cody.arb.config import ArbConfig
from cody.arb.feeds import load_events_file, snapshot_time
from cody.arb.models import Event, Quote
from cody.arb.surebet import (INCOMPLETE, ROUNDING, STALE, TOO_GOOD, TOO_SOON,
                              TOO_THIN, manual_arb, plan_stakes, scan_events)

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
SAMPLE = Path(__file__).resolve().parents[1] / "data" / "sample_odds.json"


def ev(quotes, sport="basketball_nba", starts_in_min=240):
    e = Event("e1", sport, NOW + timedelta(minutes=starts_in_min), "Home", "Away")
    for book, outcome, price, *rest in quotes:
        age = rest[0] if rest else 0
        market = rest[1] if len(rest) > 1 else "h2h"
        point = rest[2] if len(rest) > 2 else None
        e.quotes.append(Quote(book, market, outcome, price,
                              NOW - timedelta(seconds=age), point))
    return e


TWO_WAY_ARB = [("a", "Home", 2.12), ("a", "Away", 1.80),
               ("b", "Home", 1.95), ("b", "Away", 1.98)]


# ------------------------------------------------------------ stake planning
def test_unrounded_stakes_pay_the_same_on_every_outcome():
    plan = plan_stakes([2.12, 1.98], 1000.0)
    assert plan.payouts[0] == pytest.approx(plan.payouts[1])
    margin = 1 / 2.12 + 1 / 1.98
    assert plan.worst_profit == pytest.approx(1000 * (1 / margin - 1))


@pytest.mark.parametrize("odds", [[2.12, 1.98], [2.6, 3.6, 3.25], [2.02, 2.05]])
def test_rounded_stakes_keep_the_lock(odds):
    plan = plan_stakes(odds, 500.0, round_to=5.0)
    assert plan is not None and plan.worst_profit > 0
    assert plan.total <= 500.0
    for s in plan.stakes:
        assert s % 5.0 == pytest.approx(0.0, abs=1e-9)


def test_per_leg_cap_scales_the_whole_arb_down():
    plan = plan_stakes([2.12, 1.98], 10_000.0, round_to=1.0, max_per_leg=100.0)
    assert max(plan.stakes) <= 100.0
    assert plan.worst_profit > 0


def test_no_arb_means_a_guaranteed_loss():
    margin, _, plan = manual_arb([1.91, 1.91], None, 100.0)
    assert margin > 1 and plan.worst_profit < 0


# ------------------------------------------------------------------ gates
def test_finds_a_clean_two_way_arb():
    rep = scan_events([ev(TWO_WAY_ARB)], ArbConfig(), NOW)
    assert len(rep.opportunities) == 1
    o = rep.opportunities[0]
    assert {(l.outcome, l.book) for l in o.legs} == {("Home", "a"), ("Away", "b")}
    for leg in o.legs:
        assert leg.payout >= o.total_stake


def test_different_spread_lines_never_combine():
    # +4 @ 2.10 with -3.5 @ 2.05 "looks" like an arb but they are different bets
    e = ev([("a", "Away", 1.80, 0, "spreads", 3.5), ("a", "Home", 2.05, 0, "spreads", -3.5),
            ("b", "Away", 2.10, 0, "spreads", 4.0), ("b", "Home", 1.75, 0, "spreads", -4.0)])
    rep = scan_events([e], ArbConfig(), NOW)
    assert rep.candidates == 0 and not rep.opportunities


def test_missing_draw_is_not_an_arb():
    e = ev([("a", "Home", 1.55), ("a", "Away", 6.0), ("a", "Draw", 4.2),
            ("b", "Home", 1.60), ("b", "Away", 5.5)], sport="soccer_epl")
    rep = scan_events([e], ArbConfig(), NOW)
    assert not rep.opportunities and rep.rejections[INCOMPLETE] == 1


def test_football_without_any_draw_price_is_incomplete():
    e = ev([("a", "Home", 2.6), ("a", "Away", 2.4),
            ("b", "Home", 2.5), ("b", "Away", 2.7)], sport="soccer_epl")
    rep = scan_events([e], ArbConfig(), NOW)
    assert rep.rejections[INCOMPLETE] == 1


def test_arb_built_on_a_stale_price_is_rejected():
    stale = [("a", "Home", 2.12, 1800), ("a", "Away", 1.80, 1800),
             ("b", "Home", 1.95), ("b", "Away", 1.98)]
    rep = scan_events([ev(stale)], ArbConfig(), NOW)
    assert not rep.opportunities and rep.rejections[STALE] == 1


def test_stale_price_is_skipped_when_a_fresh_one_still_arbs():
    quotes = TWO_WAY_ARB + [("c", "Home", 2.40, 1800), ("c", "Away", 1.50, 1800)]
    rep = scan_events([ev(quotes)], ArbConfig(), NOW)
    (o,) = rep.opportunities
    assert all(l.book != "c" for l in o.legs)


@pytest.mark.parametrize("minutes", [5, 0, -30])
def test_no_time_to_place_every_leg(minutes):
    rep = scan_events([ev(TWO_WAY_ARB, starts_in_min=minutes)], ArbConfig(), NOW)
    assert rep.rejections[TOO_SOON] == 1


def test_too_good_to_be_true_is_a_palpable_error():
    e = ev([("a", "Home", 1.60), ("a", "Away", 2.40), ("b", "Home", 1.65), ("b", "Away", 4.50)])
    rep = scan_events([e], ArbConfig(), NOW)
    assert rep.rejections[TOO_GOOD] == 1


def test_thin_edge_is_not_worth_the_account():
    e = ev([("a", "Home", 1.92), ("a", "Away", 1.95), ("b", "Home", 1.87), ("b", "Away", 2.10)])
    rep = scan_events([e], ArbConfig(), NOW)
    assert rep.rejections[TOO_THIN] == 1


def test_coarse_rounding_that_kills_the_edge_is_rejected():
    cfg = ArbConfig()
    cfg.scan.bankroll_per_arb_usd = 30.0
    cfg.scan.stake_round_to = 10.0
    rep = scan_events([ev(TWO_WAY_ARB)], cfg, NOW)
    assert rep.rejections[ROUNDING] == 1


def test_excluded_book_removes_the_arb():
    cfg = ArbConfig()
    cfg.scan.exclude_books = ["b"]
    rep = scan_events([ev(TWO_WAY_ARB)], cfg, NOW)
    assert not rep.opportunities and rep.candidates == 0


def test_exchange_commission_can_erase_an_arb():
    # 1/2.06 + 1/1.98 = 0.990 looks like an arb, but 1.98 nets to 1.931 after 5%
    quotes = [("a", "Home", 2.06), ("a", "Away", 1.80),
              ("betfair_ex_uk", "Home", 1.95), ("betfair_ex_uk", "Away", 1.98)]
    rep = scan_events([ev(quotes)], ArbConfig(), NOW)
    assert rep.candidates == 0
    cfg = ArbConfig()
    cfg.exchanges = {}
    assert scan_events([ev(quotes)], cfg, NOW).candidates == 1


def test_lay_prices_are_never_backed():
    e = ev([("a", "Home", 2.0), ("a", "Away", 1.9),
            ("betfair_ex_uk", "Home", 3.0, 0, "h2h_lay"),
            ("betfair_ex_uk", "Away", 3.0, 0, "h2h_lay")])
    cfg = ArbConfig()
    cfg.scan.markets = ["h2h", "h2h_lay"]
    rep = scan_events([e], cfg, NOW)
    assert rep.candidates == 0


# --------------------------------------------------------- sample snapshot
def test_sample_snapshot_end_to_end():
    events = load_events_file(SAMPLE)
    now = snapshot_time(events)
    rep = scan_events(events, ArbConfig(), now)
    found = {(o.event_id, o.market) for o in rep.opportunities}
    assert found == {("evt-nba-1", "h2h"), ("evt-epl-1", "h2h"), ("evt-nfl-1", "totals")}
    assert dict(rep.rejections) == {INCOMPLETE: 1, TOO_GOOD: 1, STALE: 1,
                                    TOO_SOON: 1, TOO_THIN: 1}
    for o in rep.opportunities:
        assert o.worst_profit > 0
        for leg in o.legs:
            assert leg.payout >= o.total_stake + o.worst_profit - 1e-9


def test_offshore_books_are_excluded_by_default():
    quotes = [("a", "Home", 2.12), ("a", "Away", 1.80),
              ("bovada", "Home", 1.95), ("bovada", "Away", 1.98)]
    assert scan_events([ev(quotes)], ArbConfig(), NOW).candidates == 0
    cfg = ArbConfig()
    cfg.scan.allow_offshore_books = True
    assert len(scan_events([ev(quotes)], cfg, NOW).opportunities) == 1


def test_editing_exclude_books_cannot_readmit_offshore():
    cfg = ArbConfig.from_dict({"scan": {"exclude_books": ["a"]}})
    quotes = [("b", "Home", 2.12), ("b", "Away", 1.80),
              ("mybookieag", "Home", 1.95), ("mybookieag", "Away", 1.98)]
    assert scan_events([ev(quotes)], cfg, NOW).candidates == 0
