"""Odds arithmetic. Everything internal is decimal odds."""
from __future__ import annotations


class OddsError(ValueError):
    pass


def american_to_decimal(american: float) -> float:
    if -100 < american < 100:
        raise OddsError(f"american odds must be <= -100 or >= +100, got {american}")
    if american > 0:
        return 1.0 + american / 100.0
    return 1.0 + 100.0 / -american


def decimal_to_american(decimal: float) -> float:
    _check_decimal(decimal)
    if decimal >= 2.0:
        return (decimal - 1.0) * 100.0
    return -100.0 / (decimal - 1.0)


def fractional_to_decimal(num: float, den: float) -> float:
    if num <= 0 or den <= 0:
        raise OddsError("fractional odds need positive numerator and denominator")
    return 1.0 + num / den


def parse_odds(text: str) -> float:
    """Accept '2.10', '+110', '-150' or '11/10' and return decimal odds."""
    s = str(text).strip()
    if "/" in s:
        n, d = s.split("/", 1)
        return fractional_to_decimal(float(n), float(d))
    if s.startswith(("+", "-")):
        return american_to_decimal(float(s))
    value = float(s)
    _check_decimal(value)
    return value


def implied_prob(decimal: float) -> float:
    _check_decimal(decimal)
    return 1.0 / decimal


def effective_odds(decimal: float, commission: float = 0.0) -> float:
    """Decimal odds after commission on net winnings (betting exchanges)."""
    _check_decimal(decimal)
    if not 0.0 <= commission < 1.0:
        raise OddsError(f"commission must be in [0, 1), got {commission}")
    return 1.0 + (decimal - 1.0) * (1.0 - commission)


def _check_decimal(decimal: float) -> None:
    if not decimal > 1.0:
        raise OddsError(f"decimal odds must be > 1.0, got {decimal}")
