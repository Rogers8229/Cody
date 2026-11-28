import math

import pytest

from cody.arb.odds import (OddsError, american_to_decimal, decimal_to_american,
                           effective_odds, fractional_to_decimal, implied_prob,
                           parse_odds)


@pytest.mark.parametrize("american,decimal", [(100, 2.0), (150, 2.5), (-200, 1.5),
                                               (-110, 1.0 + 100 / 110)])
def test_american_round_trip(american, decimal):
    assert american_to_decimal(american) == pytest.approx(decimal)
    assert decimal_to_american(decimal) == pytest.approx(american)


def test_parse_every_format():
    assert parse_odds("2.10") == pytest.approx(2.10)
    assert parse_odds("+110") == pytest.approx(2.10)
    assert parse_odds("-150") == pytest.approx(1 + 100 / 150)
    assert parse_odds("11/10") == pytest.approx(2.10)
    assert fractional_to_decimal(1, 2) == pytest.approx(1.5)


@pytest.mark.parametrize("bad", ["1.0", "0.5", "+50", "-99", "0/1"])
def test_invalid_odds_are_refused(bad):
    with pytest.raises((OddsError, ValueError)):
        parse_odds(bad)


def test_exchange_commission_only_taxes_winnings():
    assert effective_odds(3.0, 0.0) == 3.0
    assert effective_odds(3.0, 0.05) == pytest.approx(1 + 2 * 0.95)
    with pytest.raises(OddsError):
        effective_odds(3.0, 1.0)


def test_fair_two_way_book_sums_to_one():
    assert implied_prob(2.0) + implied_prob(2.0) == pytest.approx(1.0)
    assert not math.isclose(implied_prob(1.91) * 2, 1.0)   # the vig
