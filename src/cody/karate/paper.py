"""A pretend exchange for paper trading and backtests.

Prices come from a feed: live prices from a real exchange (paper trading), or
replayed candles (backtests). Orders, balances and fees are simulated here.
Only the ccxt calls the Karate bot uses are implemented.

The fill model leans cautious, so paper results flatter the bot less:

* a resting limit buy fills at its own price only when the price trades
  *through* it (strictly below); a resting sell only when it trades above;
* a limit that would cross the spread fills at once as a taker, or is
  rejected if it was sent post-only;
* market orders fill at the bid or ask plus slippage;
* fees are charged the Binance way: in the coin on buys, in the quote
  currency on sells.
"""
from __future__ import annotations

import copy
import time
from collections import defaultdict
from typing import Any, Protocol, Sequence

from .errors import InsufficientFunds, InvalidOrder, OrderNotFound
from .grid import TICK_SIZE, floor_to, tick_size


class Feed(Protocol):
    def now(self) -> float: ...
    def quote(self) -> tuple[float, float, float]: ...  # last, bid, ask
    def candles(self, limit: int | None) -> list[list[float]]: ...


def make_market(symbol: str, *, price_tick: float = 0.01,
                amount_step: float = 0.001, min_amount: float = 0.001,
                min_cost: float = 5.0, fee_pct: float = 0.001) -> dict[str, Any]:
    """A ccxt-style market. Defaults are Binance's SOL/USDT rules."""
    base, quote = symbol.split("/")
    return {
        "symbol": symbol, "base": base, "quote": quote, "spot": True,
        "active": True, "maker": fee_pct, "taker": fee_pct,
        "precision": {"price": price_tick, "amount": amount_step},
        "limits": {"amount": {"min": min_amount, "max": None},
                   "cost": {"min": min_cost, "max": None},
                   "price": {"min": None, "max": None}},
    }


class PaperExchange:
    id = "paper"

    def __init__(self, feed: Feed, *, symbol: str, market: dict[str, Any],
                 balances: dict[str, float], fee_pct: float,
                 slippage_pct: float = 0.0, precision_mode: int = TICK_SIZE,
                 report_fees: bool = True) -> None:
        self.feed = feed
        self.symbol = symbol
        self.base, self.quote = symbol.split("/")
        self.markets = {symbol: market}
        self.precisionMode = precision_mode
        self.fee_pct = fee_pct
        self.slippage_pct = slippage_pct
        self.report_fees = report_fees
        self.total: dict[str, float] = defaultdict(float, balances)
        self.used: dict[str, float] = defaultdict(float)
        self.orders: dict[str, dict[str, Any]] = {}
        self._fee: dict[str, float] = defaultdict(float)
        self._locked: dict[str, bool] = {}
        self._seq = 0
        self._quote: tuple[float, float, float] | None = None
        self._last_matched: float | None = None

    # --- ccxt surface ------------------------------------------------------
    def load_markets(self, reload: bool = False) -> dict[str, Any]:
        return self.markets

    def market(self, symbol: str) -> dict[str, Any]:
        return self.markets[symbol]

    def set_sandbox_mode(self, enabled: bool) -> None:
        pass  # already pretend money

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        last, bid, ask = self.feed.quote()
        self._quote = (last, bid, ask)
        self._match(last)
        return {"symbol": symbol, "last": last, "close": last, "bid": bid,
                "ask": ask, "timestamp": int(self.feed.now() * 1000)}

    def fetch_ohlcv(self, symbol: str, timeframe: str = "1m",
                    since: int | None = None, limit: int | None = None,
                    params: dict | None = None) -> list[list[float]]:
        return self.feed.candles(limit)

    def fetch_balance(self, params: dict | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"free": {}, "used": {}, "total": {}}
        for asset in set(self.total) | set(self.used):
            total, used = self.total[asset], self.used[asset]
            out[asset] = {"free": total - used, "used": used, "total": total}
            out["free"][asset] = total - used
            out["used"][asset] = used
            out["total"][asset] = total
        return out

    def create_order(self, symbol: str, type: str, side: str, amount: float,
                     price: float | None = None,
                     params: dict | None = None) -> dict[str, Any]:
        params = dict(params or {})
        amount = float(amount)
        if symbol != self.symbol:
            raise InvalidOrder(f"paper exchange trades {self.symbol} only")
        if side not in ("buy", "sell") or type not in ("limit", "market"):
            raise InvalidOrder(f"unsupported order {type} {side}")
        if type == "limit" and (price is None or price <= 0):
            raise InvalidOrder("limit order needs a price")
        last, bid, ask = self._current_quote()
        limits = self.markets[symbol]["limits"]
        min_amount = float(limits["amount"]["min"] or 0.0)
        min_cost = float(limits["cost"]["min"] or 0.0)
        ref = float(price) if type == "limit" else (ask if side == "buy" else bid)
        if amount <= 0 or amount < min_amount - 1e-12:
            raise InvalidOrder(f"amount {amount} under the minimum {min_amount}")
        if amount * ref < min_cost - 1e-9:
            raise InvalidOrder(f"order value {amount * ref:.4f} under the "
                               f"minimum {min_cost}")
        self._seq += 1
        order = {
            "id": f"P{self._seq}", "clientOrderId": params.get("clientOrderId"),
            "symbol": symbol, "type": type, "side": side,
            "price": float(price) if price is not None else None,
            "amount": amount, "filled": 0.0, "remaining": amount,
            "average": None, "cost": 0.0, "status": "open",
            "timestamp": int(self.feed.now() * 1000), "fee": None, "fees": [],
            "postOnly": bool(params.get("postOnly")),
        }
        if type == "market":
            px = ask * (1 + self.slippage_pct) if side == "buy" else bid * (1 - self.slippage_pct)
            self._require_funds(side, amount, px)
            self.orders[order["id"]] = order
            self._fill(order, amount, px)
            return copy.deepcopy(order)
        crosses = price >= ask if side == "buy" else price <= bid
        if crosses:
            if order["postOnly"]:
                raise InvalidOrder("post-only order would take liquidity")
            px = ask if side == "buy" else bid
            self._require_funds(side, amount, px)
            self.orders[order["id"]] = order
            self._fill(order, amount, px)
            return copy.deepcopy(order)
        self._require_funds(side, amount, float(price))
        if side == "buy":
            self.used[self.quote] += amount * float(price)
        else:
            self.used[self.base] += amount
        self._locked[order["id"]] = True
        self.orders[order["id"]] = order
        return copy.deepcopy(order)

    def cancel_order(self, id: str, symbol: str | None = None,
                     params: dict | None = None) -> dict[str, Any]:
        order = self.orders.get(id)
        if order is None or order["status"] != "open":
            raise OrderNotFound(f"order {id} is not open")
        self._unlock(order, order["remaining"])
        order["status"] = "canceled"
        return copy.deepcopy(order)

    def fetch_order(self, id: str, symbol: str | None = None,
                    params: dict | None = None) -> dict[str, Any]:
        if id not in self.orders:
            raise OrderNotFound(f"unknown order {id}")
        return copy.deepcopy(self.orders[id])

    def fetch_open_orders(self, symbol: str | None = None, since: int | None = None,
                          limit: int | None = None,
                          params: dict | None = None) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for o in self.orders.values()
                if o["status"] == "open"
                and (symbol is None or o["symbol"] == symbol)]

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        step = tick_size(self.markets[symbol]["precision"]["amount"],
                         self.precisionMode, amount)
        return repr(floor_to(float(amount), step))

    def price_to_precision(self, symbol: str, price: float) -> str:
        tick = tick_size(self.markets[symbol]["precision"]["price"],
                         self.precisionMode, price)
        return repr(floor_to(float(price) + tick / 2, tick))  # nearest tick

    # --- simulation --------------------------------------------------------
    def partial_fill(self, order_id: str, amount: float) -> None:
        """Test helper: fill part of a resting order at its limit price."""
        order = self.orders[order_id]
        self._fill(order, min(amount, order["remaining"]), order["price"])

    def _current_quote(self) -> tuple[float, float, float]:
        if self._quote is None:
            self._quote = self.feed.quote()
            self._last_matched = self._quote[0]
        return self._quote

    def _match(self, last: float) -> None:
        """Fill resting limits that the move from the previous price to
        `last` traded through."""
        prev = self._last_matched if self._last_matched is not None else last
        low, high = min(prev, last), max(prev, last)
        for order in list(self.orders.values()):
            if order["status"] != "open" or order["type"] != "limit":
                continue
            if order["side"] == "buy" and low < order["price"]:
                self._fill(order, order["remaining"], order["price"])
            elif order["side"] == "sell" and high > order["price"]:
                self._fill(order, order["remaining"], order["price"])
        self._last_matched = last

    def _require_funds(self, side: str, amount: float, price: float) -> None:
        if side == "buy":
            free = self.total[self.quote] - self.used[self.quote]
            if amount * price > free + 1e-9:
                raise InsufficientFunds(f"need {amount * price:.4f} {self.quote}, "
                                        f"have {free:.4f}")
        else:
            free = self.total[self.base] - self.used[self.base]
            if amount > free + 1e-12:
                raise InsufficientFunds(f"need {amount} {self.base}, have {free}")

    def _unlock(self, order: dict[str, Any], qty: float) -> None:
        if not self._locked.get(order["id"]):
            return
        if order["side"] == "buy":
            self.used[self.quote] = max(0.0, self.used[self.quote] - qty * order["price"])
        else:
            self.used[self.base] = max(0.0, self.used[self.base] - qty)

    def _fill(self, order: dict[str, Any], qty: float, px: float) -> None:
        if qty <= 0:
            return
        self._unlock(order, qty)
        if order["side"] == "buy":
            fee, fee_currency = qty * self.fee_pct, self.base
            self.total[self.quote] -= qty * px
            self.total[self.base] += qty - fee
        else:
            fee, fee_currency = qty * px * self.fee_pct, self.quote
            self.total[self.base] -= qty
            self.total[self.quote] += qty * px - fee
        order["filled"] += qty
        order["remaining"] = max(0.0, order["amount"] - order["filled"])
        order["cost"] += qty * px
        order["average"] = order["cost"] / order["filled"]
        self._fee[order["id"]] += fee
        if self.report_fees:
            order["fee"] = {"cost": self._fee[order["id"]], "currency": fee_currency}
            order["fees"] = [dict(order["fee"])]
        if order["remaining"] <= 1e-12:
            order["remaining"] = 0.0
            order["status"] = "closed"


class ReplayFeed:
    """Replays candles as a price path: open, the nearer extreme, the other
    extreme, close (a rising candle dips first, a falling one pops first).
    The bot takes a turn at each point and never sees ahead of it."""

    def __init__(self, candles: Sequence[Sequence[float]], *, timeframe_s: int = 60,
                 spread_pct: float = 0.0002, start: int = 0) -> None:
        if start >= len(candles):
            raise ValueError("not enough candles to replay")
        self.rows = [list(map(float, c)) for c in candles]
        self.tf = timeframe_s
        self.spread = spread_pct
        self.i = start
        self.j = 0
        self._path = self._path_of(self.rows[self.i])

    @staticmethod
    def _path_of(c: Sequence[float]) -> list[float]:
        o, h, l, cl = c[1], c[2], c[3], c[4]
        return [o, l, h, cl] if cl >= o else [o, h, l, cl]

    def now(self) -> float:
        return self.rows[self.i][0] / 1000.0 + self.tf * self.j / len(self._path)

    def quote(self) -> tuple[float, float, float]:
        last = self._path[self.j]
        half = self.spread / 2
        return last, last * (1 - half), last * (1 + half)

    def candles(self, limit: int | None) -> list[list[float]]:
        seen = self._path[: self.j + 1]
        cur = self.rows[self.i]
        partial = [cur[0], seen[0], max(seen), min(seen), seen[-1], 0.0]
        rows = self.rows[: self.i] + [partial]
        return rows[-limit:] if limit else rows

    def advance(self) -> bool:
        self.j += 1
        if self.j >= len(self._path):
            self.i += 1
            self.j = 0
            if self.i >= len(self.rows):
                self.i -= 1
                self.j = len(self._path) - 1
                return False
            self._path = self._path_of(self.rows[self.i])
        return True


class LiveFeed:
    """Real prices from a real exchange's public endpoints. No API keys."""

    def __init__(self, exchange: Any, symbol: str, timeframe: str) -> None:
        self.ex = exchange
        self.symbol = symbol
        self.timeframe = timeframe

    def now(self) -> float:
        return time.time()

    def quote(self) -> tuple[float, float, float]:
        t = self.ex.fetch_ticker(self.symbol)
        last = float(t.get("last") or t.get("close"))
        return last, float(t.get("bid") or last), float(t.get("ask") or last)

    def candles(self, limit: int | None) -> list[list[float]]:
        return self.ex.fetch_ohlcv(self.symbol, self.timeframe, limit=limit)
