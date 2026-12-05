"""Kalshi's trading fee.

Kalshi charges, per order, ``ceil_to_cent(rate x multiplier x C x P x (1 - P))``
where C is the number of contracts and P the price in dollars. The taker rate
is 0.07. Resting (maker) orders are free except on series whose fee type is
``quadratic_with_maker_fees``, which charge 0.0175. The fee peaks at 50 cents
and shrinks toward the edges, which is why it matters so much to where an edge
can live.
"""
from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175


def ceil_cent(x: float) -> float:
    # tolerate float noise: 0.07 * 100 * 0.5 * 0.5 must be exactly $1.75
    return math.ceil(round(x * 100, 6)) / 100.0


def order_fee(contracts: float, price: float, multiplier: float = 1.0,
              maker: bool = False, maker_fees: bool = False) -> float:
    if contracts <= 0:
        return 0.0
    if not 0.0 < price < 1.0:
        raise ValueError(f"price must be strictly between 0 and 1, got {price}")
    if maker and not maker_fees:
        return 0.0
    rate = MAKER_RATE if maker else TAKER_RATE
    return ceil_cent(rate * multiplier * contracts * price * (1.0 - price))


def fee_per_contract(price: float, multiplier: float = 1.0, maker: bool = False,
                     maker_fees: bool = False, contracts: int = 100) -> float:
    """Average fee per contract for an order of ``contracts`` contracts."""
    return order_fee(contracts, price, multiplier, maker, maker_fees) / contracts
