from datetime import datetime, timedelta, timezone

import pytest

from cody.arb.config import ArbConfig
from cody.arb.matched import free_bet, qualifying_bet, scan_matched
from cody.arb.models import Event, Quote

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


def test_qualifying_bet_is_hedged_both_ways():
    b = qualifying_bet(25, 2.0, 2.06, 0.02)
    assert b.if_back_wins == pytest.approx(b.if_lay_wins)
    assert -1.5 < b.locked_profit < 0          # a small, known cost


def test_free_bet_snr_known_value():
    b = free_bet(25, 5.0, 5.2, 0.02)
    assert b.lay_stake == pytest.approx(25 * 4 / 5.18)
    assert b.if_back_wins == pytest.approx(b.if_lay_wins)
    assert b.locked_profit == pytest.approx(18.92, abs=0.01)


def test_stake_returned_is_worth_more_than_not_returned():
    assert free_bet(25, 4, 4.1, 0.02, stake_returned=True).locked_profit > \
        free_bet(25, 4, 4.1, 0.02).locked_profit


def test_perfect_market_no_commission():
    assert qualifying_bet(50, 3.0, 3.0, 0.0).locked_profit == pytest.approx(0.0)
    assert free_bet(50, 3.0, 3.0, 0.0).retention == pytest.approx(2 / 3)


@pytest.mark.parametrize("args", [(0, 2, 2, 0.02), (10, 1.0, 2, 0.02), (10, 2, 2, 1.0)])
def test_bad_inputs_refused(args):
    with pytest.raises(ValueError):
        free_bet(*args)


def _event():
    e = Event("m1", "soccer_epl", NOW + timedelta(hours=10), "Home", "Away")
    for book, market, outcome, price in [
            ("bookie", "h2h", "Home", 2.50), ("bookie", "h2h", "Away", 3.00),
            ("other", "h2h", "Home", 2.60), ("other", "h2h", "Away", 1.30),
            ("betfair_ex_uk", "h2h", "Home", 2.55),
            ("betfair_ex_uk", "h2h_lay", "Home", 2.58),
            ("betfair_ex_uk", "h2h_lay", "Away", 3.10)]:
        e.quotes.append(Quote(book, market, outcome, price, NOW))
    return e


def test_scan_never_backs_at_the_exchange_and_respects_min_odds():
    rep = scan_matched([_event()], ArbConfig(), NOW, 20.0)
    backs = {o.back_book for o in rep.options}
    assert "betfair_ex_uk" not in backs
    assert all(o.bet.back_odds >= 1.5 for o in rep.options)
    assert rep.rejections["back_odds_out_of_range"] == 1
    profits = [o.bet.locked_profit for o in rep.options]
    assert profits == sorted(profits, reverse=True)


def test_scan_limited_to_the_promoting_bookmaker():
    rep = scan_matched([_event()], ArbConfig(), NOW, 20.0, back_books=["bookie"])
    assert {o.back_book for o in rep.options} == {"bookie"}


# ------------------------------------------------------------------ hedging
from cody.arb.matched import hedge_bet, scan_hedges


def test_two_way_free_bet_hedge_known_value():
    # $50 bonus bet on +300 (4.0), hedge the other side at -250 (1.4)
    b = hedge_bet("free_snr", 50, "Dog", 4.0, [("Fav", "other", 1.4, 1.4)])
    assert b.hedges[0].stake == pytest.approx(150 / 1.4)
    profits = [p for _, p in b.profit_if]
    assert max(profits) - min(profits) == pytest.approx(0, abs=1e-9)
    assert b.locked_profit == pytest.approx(150 * (1 - 1 / 1.4))


def test_three_way_hedge_pays_the_same_on_every_result():
    b = hedge_bet("free_snr", 25, "Home", 3.0,
                  [("Away", "x", 2.8, 2.8), ("Draw", "y", 3.4, 3.4)])
    profits = [p for _, p in b.profit_if]
    assert len(profits) == 3
    assert max(profits) - min(profits) == pytest.approx(0, abs=1e-9)
    assert b.locked_profit == pytest.approx(50 * (1 - 1 / 2.8 - 1 / 3.4))


def test_qualifying_hedge_cost_is_the_market_vig():
    b = hedge_bet("qualifying", 100, "A", 1.91, [("B", "x", 1.91, 1.91)])
    assert b.locked_profit == pytest.approx(100 * (1.91 * (1 - 1 / 1.91) - 1))
    assert b.locked_profit < 0


def test_hedge_scan_uses_another_book_and_skips_incomplete_markets():
    e = Event("h1", "basketball_nba", NOW + timedelta(hours=5), "Home", "Away")
    for book, outcome, price in [("bookie", "Home", 3.0), ("bookie", "Away", 1.40),
                                 ("other", "Home", 2.8), ("other", "Away", 1.45)]:
        e.quotes.append(Quote(book, "h2h", outcome, price, NOW))
    rep = scan_hedges([e], ArbConfig(), NOW, 50.0, back_books=["bookie"])
    (best, *_) = rep.options
    assert best.back_book == "bookie" and best.bet.back_outcome == "Home"
    assert best.bet.hedges[0].book == "other"
    assert best.bet.locked_profit == pytest.approx(100 * (1 - 1 / 1.45))


def test_mispriced_line_is_not_a_conversion_target():
    e = Event("h2", "icehockey_nhl", NOW + timedelta(hours=5), "Home", "Away")
    for book, outcome, price in [("a", "Home", 1.60), ("a", "Away", 2.40),
                                 ("b", "Home", 1.65), ("b", "Away", 4.50),
                                 ("betfair_ex_uk", "Away", 2.30)]:
        e.quotes.append(Quote(book, "h2h_lay" if book.startswith("betfair") else "h2h",
                              outcome, price, NOW))
    hedges = scan_hedges([e], ArbConfig(), NOW, 50.0)
    # backing the bad line, and hedging a fair line with it, are both refused
    assert hedges.rejections["too_good_to_be_true"] == 2
    assert all(o.bet.back_odds != 4.50 and all(h.price != 4.50 for h in o.bet.hedges)
               for o in hedges.options)
    lays = scan_matched([e], ArbConfig(), NOW, 50.0)
    assert all(o.bet.back_odds != 4.50 for o in lays.options)


def test_no_scanner_backs_or_hedges_at_an_offshore_book():
    e = Event("o1", "basketball_nba", NOW + timedelta(hours=5), "Home", "Away")
    for book, market, outcome, price in [
            ("bookie", "h2h", "Home", 2.50), ("bookie", "h2h", "Away", 1.55),
            ("bovada", "h2h", "Home", 2.70), ("bovada", "h2h", "Away", 1.70),
            ("other", "h2h", "Home", 2.40), ("other", "h2h", "Away", 1.60),
            ("betfair_ex_uk", "h2h_lay", "Home", 2.56)]:
        e.quotes.append(Quote(book, market, outcome, price, NOW))
    hedges = scan_hedges([e], ArbConfig(), NOW, 25.0)
    lays = scan_matched([e], ArbConfig(), NOW, 25.0)
    assert hedges.options and lays.options
    assert all(o.back_book != "bovada" and all(h.book != "bovada" for h in o.bet.hedges)
               for o in hedges.options)
    assert all(o.back_book != "bovada" for o in lays.options)
