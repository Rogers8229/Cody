"""The Karate bot's engine.

It talks to anything that answers ccxt's method names: a real exchange through
ccxt, or :class:`cody.karate.paper.PaperExchange` for paper trading and
backtests. One code path runs in all three modes.

The bot keeps its own books (cash, quote locked in its buy orders, coin it
bought) instead of reading the account balance. So it never spends money
outside its budget, and it never mistakes a resting order for a loss.
"""
from __future__ import annotations

import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from ..backtest.metrics import max_drawdown
from .config import KarateConfig
from .errors import (
    ExchangeError,
    InsufficientFunds,
    InvalidOrder,
    NetworkError,
    OrderNotFound,
    StartupError,
)
from .grid import (
    MarketRules,
    atr_pct,
    ceil_to,
    floor_to,
    grid_step,
    level_price,
    timeframe_seconds,
)

log = logging.getLogger("cody.karate")

GRID_BUY, TAKE_PROFIT, EXIT = "grid_buy", "take_profit", "exit"
STOP_LOSS = "stop_loss"


@dataclass
class Tracked:
    """An order this bot placed and has not settled yet."""
    id: str
    side: str
    kind: str                 # grid_buy | take_profit | exit
    amount: float
    price: float | None       # None for market orders
    reserve: float = 0.0      # quote locked for a buy, fee buffer included
    level: int = 0
    generation: int = 0
    step: float = 0.0         # grid step when placed
    lot_id: int = 0
    reason: str = ""


@dataclass
class Lot:
    """Coin bought by one grid buy, waiting for its own take-profit."""
    id: int
    level: int
    generation: int
    entry: float              # average fill price
    qty: float                # coin still held, on the exchange's lot step
    cost: float               # quote still at risk in this lot, fees included
    step: float               # take-profit sits entry * (1 + step)
    stop: float               # stop-loss price
    opened_ts: float
    sell_id: str | None = None
    exiting: bool = False     # a market exit is in flight
    sold_qty: float = 0.0
    sold_value: float = 0.0   # gross quote from sells so far
    proceeds: float = 0.0     # quote from sells so far, after fees
    sold_cost: float = 0.0    # cost basis of what has been sold


@dataclass
class RoundTrip:
    """A closed lot."""
    lot_id: int
    entry: float
    exit: float               # average exit price
    qty: float
    cost: float
    proceeds: float
    pnl: float
    reason: str
    opened_ts: float
    closed_ts: float

    @property
    def pnl_pct(self) -> float:
        return self.pnl / self.cost if self.cost else 0.0

    def as_row(self) -> dict[str, Any]:
        return {
            "lot": self.lot_id, "opened": iso(self.opened_ts),
            "closed": iso(self.closed_ts), "entry": self.entry,
            "exit": round(self.exit, 8), "qty": self.qty,
            "cost": round(self.cost, 6), "proceeds": round(self.proceeds, 6),
            "pnl": round(self.pnl, 6), "pnl_pct": round(self.pnl_pct * 100, 4),
            "reason": self.reason,
        }


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class KarateBot:
    def __init__(self, cfg: KarateConfig, exchange: Any, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.ex = exchange
        self.clock = clock
        self.symbol = cfg.symbol
        self.base, self.quote = cfg.base, cfg.quote
        self.rules: MarketRules | None = None
        self.run_id = secrets.token_hex(2)
        self._tf_s = timeframe_seconds(cfg.timeframe)
        self.max_lots = int(cfg.max_position_pct / cfg.order_pct + 1e-9)
        self._seq = 0
        self._lot_seq = 0
        # the ledger, in the quote currency unless noted
        self.cash = cfg.capital
        self.reserved = 0.0
        self.coin = 0.0            # coin the bot owns (units of the base asset)
        self.dust = 0.0            # coin too small to sell on its own
        self.dust_cost = 0.0       # what that coin cost, so lots are costed fairly
        self.fees_paid = 0.0
        self.peak = cfg.capital
        # market view
        self.last_price = self.bid = self.ask = 0.0
        self.atr: float | None = None
        self._vol_ts = -math.inf
        # the grid
        self.anchor: float | None = None
        self.step = cfg.step_floor
        self.generation = 0
        # the book
        self.orders: dict[str, Tracked] = {}
        self.lots: dict[int, Lot] = {}
        self.trips: list[RoundTrip] = []
        self.curve: list[tuple[float, float]] = []
        # state
        self.cooldown_until = -math.inf
        self.halted = False
        self.halt_reason = ""
        self._must_flatten = False
        self.started_ts = 0.0
        self.errors = 0
        self.ticks = 0
        self.ticks_in_market = 0
        self._last_status = -math.inf
        self._warned: set[str] = set()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Check the market and the money, clear leftovers, then stand ready."""
        cfg = self.cfg
        markets = self.ex.load_markets()
        if self.symbol not in markets:
            raise StartupError(f"{cfg.exchange} has no market {self.symbol}")
        self._read_ticker(self.ex.fetch_ticker(self.symbol))
        market = self.ex.market(self.symbol)
        self.rules = MarketRules.from_market(
            market, getattr(self.ex, "precisionMode", 4), self.last_price,
            cfg.order_size / self.last_price)
        amount = floor_to(cfg.order_size / self.last_price, self.rules.amount_step)
        if (amount < self.rules.min_amount
                or amount * self.last_price < self.rules.min_cost):
            raise StartupError(
                f"one grid buy is {cfg.order_size:,.2f} {self.quote}, under "
                f"{cfg.exchange}'s minimum order for {self.symbol} "
                f"({self.rules.min_amount} {self.base} / {self.rules.min_cost} "
                f"{self.quote}). Raise capital or order_pct.")
        maker = market.get("maker")
        if maker is not None and float(maker) > cfg.fee_pct + 1e-12:
            log.warning("%s lists a %.3f%% maker fee but fee_pct is %.3f%%: "
                        "the fee floor may be too thin. Check your fee tier.",
                        cfg.exchange, float(maker) * 100, cfg.fee_pct * 100)
        balance = self.ex.fetch_balance()
        free = float((balance.get(self.quote) or {}).get("free") or 0.0)
        if free + 1e-9 < cfg.capital:
            raise StartupError(
                f"capital is {cfg.capital:,.2f} {self.quote} but the account "
                f"has only {free:,.2f} {self.quote} free")
        self._cancel_orphans()
        self.started_ts = self.clock()
        self.peak = self.equity()
        log.info("Karate bot ready: %s on %s, budget %.2f %s, %d levels of "
                 "%.2f %s, stop %.1f%%, max drawdown %.0f%%", self.symbol,
                 cfg.exchange, cfg.capital, self.quote, cfg.buy_levels,
                 cfg.order_size, self.quote, cfg.stop_loss_pct * 100,
                 cfg.max_drawdown_pct * 100)

    def tick(self) -> None:
        """One turn: read the market, settle fills, guard, then strike."""
        if self.halted:
            return
        now = self.clock()
        self._read_ticker(self.ex.fetch_ticker(self.symbol))
        self._sync()
        self._refresh_volatility(now)
        equity = self.equity()
        self.peak = max(self.peak, equity)
        self.curve.append((now, equity))
        self.ticks += 1
        if self.lots:
            self.ticks_in_market += 1
        drawdown = 1.0 - equity / self.peak if self.peak > 0 else 0.0
        if drawdown >= self.cfg.max_drawdown_pct:
            self.halt(f"drawdown {drawdown:.1%} hit the "
                      f"{self.cfg.max_drawdown_pct:.0%} limit")
            return
        self._check_stops(now)
        self._ensure_take_profits()
        self._maybe_recenter(now)
        self._place_buys(now)

    def run(self, hours: float | None = None, *,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
        """Trade in real time (paper or live) for `hours`, then close out."""
        hours = self.cfg.duration_h if hours is None else hours
        self.start()
        end = self.started_ts + hours * 3600
        reason = "session end"
        try:
            while not self.halted and self.clock() < end:
                try:
                    self.tick()
                    self.errors = 0
                except (NetworkError, ExchangeError) as exc:
                    self.errors += 1
                    log.warning("exchange error %d/%d: %s", self.errors,
                                self.cfg.max_consecutive_errors, exc)
                    if self.errors >= self.cfg.max_consecutive_errors:
                        self.halt(f"{self.errors} exchange errors in a row")
                        break
                self._status()
                sleep(self.cfg.poll_s * min(2 ** self.errors, 12))
        except KeyboardInterrupt:
            reason = "stopped by Ctrl+C"
            log.warning("Ctrl+C: closing out")
        finally:
            self.shutdown(reason)
        self._status(force=True)
        return self.summary()

    def halt(self, reason: str) -> None:
        """A risk limit fired: cancel every order, sell every lot, stop."""
        if self.halted:
            return
        self.halted, self.halt_reason = True, reason
        self._must_flatten = True
        log.warning("HALT  %s: cancelling every order and selling every lot",
                    reason)
        self._close_out(reason, flatten=True)

    def shutdown(self, reason: str = "session end") -> None:
        """End the session. Cancels the bot's orders, and sells its lots when
        flatten_on_exit is on (always after a halt)."""
        if not self.halted:
            self.halted, self.halt_reason = True, reason
            log.info("STOP  %s", reason)
        flatten = self.cfg.flatten_on_exit or self._must_flatten
        if self.orders or (flatten and (self.lots or self.dust > 0)):
            self._close_out(reason, flatten=flatten)
        if self.orders:
            log.error("%d order(s) could not be cancelled: check %s directly: "
                      "%s", len(self.orders), self.cfg.exchange,
                      ", ".join(self.orders))

    # ------------------------------------------------------------------
    # views
    # ------------------------------------------------------------------
    def equity(self, price: float | None = None) -> float:
        """Cash + quote locked in the bot's buy orders + coin at `price`."""
        p = self.last_price if price is None else price
        return self.cash + self.reserved + self.coin * p

    def summary(self) -> dict[str, Any]:
        equity = self.equity()
        trips = self.trips
        wins = sum(1 for t in trips if t.pnl > 0)
        return {
            "exchange": self.cfg.exchange,
            "symbol": self.symbol,
            "capital": self.cfg.capital,
            "started": iso(self.started_ts) if self.started_ts else None,
            "equity": round(equity, 6),
            "pnl": round(equity - self.cfg.capital, 6),
            "return_pct": round((equity / self.cfg.capital - 1) * 100, 4),
            "max_drawdown_pct": round(
                max_drawdown(v for _, v in self.curve) * 100, 4),
            "round_trips": len(trips),
            "take_profits": sum(1 for t in trips if t.reason == TAKE_PROFIT),
            "stop_losses": sum(1 for t in trips if t.reason == STOP_LOSS),
            "wins": wins,
            "losses": len(trips) - wins,
            "realized_pnl": round(sum(t.pnl for t in trips), 6),
            "fees_paid": round(self.fees_paid, 6),
            "time_in_market_pct": round(
                100 * self.ticks_in_market / self.ticks, 2) if self.ticks else 0.0,
            "open_lots": len(self.lots),
            "open_orders": len(self.orders),
            "coin_left": self.coin,
            "last_step_pct": round(self.step * 100, 4),
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }

    # ------------------------------------------------------------------
    # market data
    # ------------------------------------------------------------------
    def _read_ticker(self, ticker: dict) -> None:
        last = ticker.get("last") or ticker.get("close")
        if not last:
            raise ExchangeError(f"no last price in ticker for {self.symbol}")
        self.last_price = float(last)
        self.bid = float(ticker.get("bid") or last)
        self.ask = float(ticker.get("ask") or last)

    def _refresh_volatility(self, now: float) -> None:
        """Re-measure ATR once per candle. The step it sets applies to the
        next grid; lots keep the step they were bought with."""
        if now - self._vol_ts < self._tf_s:
            return
        rows = self.ex.fetch_ohlcv(self.symbol, self.cfg.timeframe,
                                   limit=self.cfg.atr_period + 2)
        self.atr = atr_pct(rows[:-1], self.cfg.atr_period)  # last one is forming
        self._vol_ts = now

    # ------------------------------------------------------------------
    # guard: stops and take-profits
    # ------------------------------------------------------------------
    def _check_stops(self, now: float) -> None:
        for lot in list(self.lots.values()):
            if lot.exiting or self.bid > lot.stop:
                continue
            log.info("STOP  lot %d: bid %s <= stop %s (bought %s)", lot.id,
                     self._px(self.bid), self._px(lot.stop), self._px(lot.entry))
            self.cooldown_until = max(self.cooldown_until,
                                      now + self.cfg.stop_cooldown_s)
            self._exit_lot(lot, STOP_LOSS)

    def _ensure_take_profits(self) -> None:
        for lot in list(self.lots.values()):
            if lot.sell_id is None and not lot.exiting:
                self._place_take_profit(lot)

    def _place_take_profit(self, lot: Lot) -> None:
        price = ceil_to(lot.entry * (1 + lot.step), self.rules.price_tick)
        tracked = self._create("limit", "sell", lot.qty, price, kind=TAKE_PROFIT,
                               lot_id=lot.id, reason=TAKE_PROFIT)
        if tracked is not None and lot.id in self.lots:
            lot.sell_id = tracked.id if tracked.id in self.orders else None

    def _exit_lot(self, lot: Lot, reason: str) -> None:
        """Sell one lot at market, after taking its take-profit off the book."""
        if lot.sell_id is not None and not self._cancel(lot.sell_id):
            return  # the exchange has not confirmed the cancel; retry next tick
        if lot.id not in self.lots:
            return  # its take-profit filled before the cancel landed
        qty = floor_to(lot.qty, self.rules.amount_step)
        if qty < max(self.rules.min_amount, self.rules.amount_step):
            self._close_lot(lot, reason)  # too small to sell: becomes dust
            return
        lot.exiting = True
        if self._create("market", "sell", qty, None, kind=EXIT, lot_id=lot.id,
                        reason=reason) is None:
            lot.exiting = False

    # ------------------------------------------------------------------
    # strike: the grid
    # ------------------------------------------------------------------
    def _pending_buys(self) -> list[Tracked]:
        return [t for t in self.orders.values() if t.kind == GRID_BUY]

    def _maybe_recenter(self, now: float) -> None:
        price = self.last_price
        if self.anchor is None:
            self._recenter("first grid")
        elif price >= self.anchor * (1 + self.step):
            self._recenter("price climbed a step above the grid")
        elif (not self.lots and not self._pending_buys()
              and now >= self.cooldown_until
              and price <= self.anchor / (1 + self.step)):
            self._recenter("grid emptied under the price")

    def _recenter(self, why: str) -> None:
        """Move the ladder under the current price. Only unfilled buys move:
        a lot keeps its own take-profit, so a moving grid never sells a lot
        below what it paid."""
        for t in self._pending_buys():
            self._cancel(t.id)
        self.generation += 1
        self.anchor = self.last_price
        self.step = grid_step(self.atr, self.cfg)
        log.info("GRID  #%d under %s, step %.2f%% (ATR %s): %s",
                 self.generation, self._px(self.anchor), self.step * 100,
                 f"{self.atr:.3%}" if self.atr is not None else "n/a", why)

    def _place_buys(self, now: float) -> None:
        if self.halted or self.anchor is None or now < self.cooldown_until:
            return
        cfg, rules = self.cfg, self.rules
        gen = self.generation
        taken = {t.level for t in self._pending_buys() if t.generation == gen}
        taken |= {lot.level for lot in self.lots.values() if lot.generation == gen}
        # The position cap counts lots, each at most one order_size at cost:
        # max_position_pct / order_pct of them, held or waiting to fill.
        # Dust and price moves cannot jam it.
        committed = len(self.lots) + len(self._pending_buys())
        for level in range(1, cfg.buy_levels + 1):
            if level in taken:
                continue
            price = floor_to(level_price(self.anchor, self.step, level),
                             rules.price_tick)
            if price >= self.bid:
                continue  # at or above the market: it would take, not rest
            amount = floor_to(cfg.order_size / price, rules.amount_step)
            if amount < rules.min_amount or amount * price < rules.min_cost:
                self._warn_once("min-order", "grid buy of %.2f %s is under the "
                                "exchange minimum at %s", cfg.order_size,
                                self.quote, self._px(price))
                return
            if committed >= self.max_lots:
                return  # position cap: deeper levels would not fit either
            if amount * price * (1 + cfg.fee_pct) > self.cash + 1e-9:
                return
            if self._create("limit", "buy", amount, price, kind=GRID_BUY,
                            level=level, post_only=cfg.post_only) is not None:
                committed += 1

    # ------------------------------------------------------------------
    # orders
    # ------------------------------------------------------------------
    def _create(self, type_: str, side: str, amount: float, price: float | None,
                *, kind: str, level: int = 0, lot_id: int = 0, reason: str = "",
                post_only: bool = False) -> Tracked | None:
        self._seq += 1
        params: dict[str, Any] = {
            "clientOrderId": f"{self.cfg.client_order_prefix}-{self.run_id}-{self._seq}"}
        if post_only:
            params["postOnly"] = True
        reserve = amount * price * (1 + self.cfg.fee_pct) if side == "buy" and price else 0.0
        try:
            order = self.ex.create_order(self.symbol, type_, side, amount, price,
                                         params)
        except (InsufficientFunds, InvalidOrder) as exc:
            log.warning("order refused (%s %s %s @ %s): %s", kind, side, amount,
                        self._px(price) if price else "market", exc)
            return None
        t = Tracked(id=str(order["id"]), side=side, kind=kind, amount=amount,
                    price=price, reserve=reserve, level=level,
                    generation=self.generation, step=self.step, lot_id=lot_id,
                    reason=reason)
        self.orders[t.id] = t
        if reserve:
            self.cash -= reserve
            self.reserved += reserve
        if order.get("status") not in (None, "open"):
            # market orders, and limits that crossed, can be done on arrival
            if order.get("filled") is None:
                order = self.ex.fetch_order(t.id, self.symbol)
            if order.get("status") != "open":
                self.orders.pop(t.id, None)
                self._settle(t, order)
        return t

    def _cancel(self, order_id: str) -> bool:
        """Cancel one of the bot's orders and settle whatever filled first.
        False when the exchange still reports it open."""
        t = self.orders.get(order_id)
        if t is None:
            return True
        try:
            self.ex.cancel_order(order_id, self.symbol)
        except OrderNotFound:
            pass  # already filled or gone; fetch_order says which
        order = self.ex.fetch_order(order_id, self.symbol)
        if order.get("status") == "open":
            return False
        self.orders.pop(order_id, None)
        self._settle(t, order)
        return True

    def _sync(self) -> None:
        """Settle every tracked order the exchange no longer lists as open."""
        if not self.orders:
            return
        open_ids = {str(o["id"]) for o in self.ex.fetch_open_orders(self.symbol)}
        for order_id in [i for i in self.orders if i not in open_ids]:
            try:
                order = self.ex.fetch_order(order_id, self.symbol)
            except OrderNotFound:
                log.warning("order %s vanished; treating it as unfilled", order_id)
                order = {"id": order_id, "status": "canceled", "filled": 0.0}
            if order.get("status") == "open":
                continue  # the two endpoints disagree for a moment
            t = self.orders.pop(order_id, None)
            if t is not None:
                self._settle(t, order)

    def _cancel_orphans(self) -> None:
        """Cancel orders an earlier run of this bot left on the book. Orders
        without this bot's client-id prefix, such as your own, are never
        touched."""
        prefix = f"{self.cfg.client_order_prefix}-"
        for o in self.ex.fetch_open_orders(self.symbol):
            if str(o.get("clientOrderId") or "").startswith(prefix):
                log.warning("cancelling order %s left by an earlier run "
                            "(any coin that run bought is not managed)", o["id"])
                try:
                    self.ex.cancel_order(o["id"], self.symbol)
                except OrderNotFound:
                    pass

    # ------------------------------------------------------------------
    # the ledger
    # ------------------------------------------------------------------
    def _fees(self, order: dict, side: str, filled: float,
              avg: float) -> tuple[float, float]:
        """(fee taken in coin, fee taken in quote). Uses the exchange's figure
        when it gives one; otherwise assumes fee_pct, charged the Binance way:
        in the coin on buys, in the quote on sells."""
        fees = order.get("fees") or ([order["fee"]] if order.get("fee") else [])
        fee_coin = fee_quote = 0.0
        known = False
        for f in fees:
            if not f or f.get("cost") is None:
                continue
            known = True
            cost = float(f["cost"])
            if f.get("currency") == self.base:
                fee_coin += cost
            elif f.get("currency") == self.quote:
                fee_quote += cost
            # paid in a third asset (e.g. BNB): outside this bot's budget
        if not known and filled > 0:
            if side == "buy":
                fee_coin = filled * self.cfg.fee_pct
            else:
                fee_quote = filled * avg * self.cfg.fee_pct
        return fee_coin, fee_quote

    def _settle(self, t: Tracked, order: dict) -> None:
        filled = float(order.get("filled") or 0.0)
        avg = float(order.get("average") or order.get("price") or t.price
                    or self.last_price)
        fee_coin, fee_quote = self._fees(order, t.side, filled, avg)
        self.fees_paid += fee_quote + fee_coin * avg
        if t.side == "buy":
            self.reserved -= t.reserve
            self.cash += t.reserve - filled * avg - fee_quote
            if filled > 0:
                self._open_lot(t, filled - fee_coin, avg, filled * avg + fee_quote)
            return
        net = filled * avg - fee_quote
        self.coin -= filled
        self.cash += net
        lot = self.lots.get(t.lot_id)
        if lot is None:  # a dust sale
            if self.dust > 0:
                self.dust_cost *= max(0.0, 1 - filled / self.dust)
            self.dust = max(0.0, self.dust - filled)
            return
        if lot.sell_id == t.id:
            lot.sell_id = None
        if t.kind == EXIT:
            lot.exiting = False
        if filled > 0:
            share = min(1.0, filled / lot.qty) if lot.qty > 0 else 1.0
            basis = lot.cost * share
            lot.cost -= basis
            lot.sold_cost += basis
            lot.proceeds += net
            lot.sold_value += filled * avg
            lot.sold_qty += filled
            lot.qty -= filled
        if lot.qty <= self.rules.amount_step / 2:
            self._close_lot(lot, t.reason or t.kind)

    def _open_lot(self, t: Tracked, qty: float, avg: float, cost: float) -> None:
        """A grid buy filled: book the coin and give it its own take-profit."""
        rules = self.rules
        self.coin += qty
        pool = self.dust + qty
        pool_cost = self.dust_cost + cost
        sell_qty = floor_to(pool, rules.amount_step)
        target = ceil_to(avg * (1 + t.step), rules.price_tick)
        if sell_qty < rules.min_amount or sell_qty * target < rules.min_cost:
            self.dust, self.dust_cost = pool, pool_cost
            log.info("BUY   %s %s @ %s is too small to sell alone; held as dust",
                     qty, self.base, self._px(avg))
            return
        # The fee came out of the coin and the exchange sells only whole lot
        # steps, so a remainder rides along with a later lot, cost and all.
        lot_cost = pool_cost * sell_qty / pool
        self.dust, self.dust_cost = pool - sell_qty, pool_cost - lot_cost
        self._lot_seq += 1
        lot = Lot(id=self._lot_seq, level=t.level, generation=t.generation,
                  entry=avg, qty=sell_qty, cost=lot_cost, step=t.step,
                  stop=avg * (1 - self.cfg.stop_loss_pct),
                  opened_ts=self.clock())
        self.lots[lot.id] = lot
        log.info("BUY   lot %d: %s %s @ %s (level %d) -> sell @ %s, stop @ %s",
                 lot.id, sell_qty, self.base, self._px(avg), t.level,
                 self._px(target), self._px(lot.stop))
        if not self.halted:
            self._place_take_profit(lot)

    def _close_lot(self, lot: Lot, reason: str) -> None:
        self.lots.pop(lot.id, None)
        if lot.qty > 0:
            self.dust += lot.qty
            self.dust_cost += lot.cost
        exit_px = lot.sold_value / lot.sold_qty if lot.sold_qty else 0.0
        trip = RoundTrip(lot_id=lot.id, entry=lot.entry, exit=exit_px,
                         qty=lot.sold_qty, cost=lot.sold_cost,
                         proceeds=lot.proceeds, pnl=lot.proceeds - lot.sold_cost,
                         reason=reason, opened_ts=lot.opened_ts,
                         closed_ts=self.clock())
        self.trips.append(trip)
        log.info("SELL  lot %d @ %s: %+.4f %s (%+.2f%%) %s", lot.id,
                 self._px(exit_px), trip.pnl, self.quote, trip.pnl_pct * 100,
                 reason)

    # ------------------------------------------------------------------
    # closing out
    # ------------------------------------------------------------------
    def _close_out(self, reason: str, *, flatten: bool) -> None:
        for order_id in list(self.orders):
            t = self.orders.get(order_id)
            if t is None or t.kind == EXIT:
                continue  # let market exits finish
            try:
                self._cancel(order_id)
            except (NetworkError, ExchangeError) as exc:
                log.error("could not cancel %s: %s", order_id, exc)
        if flatten:
            for lot in list(self.lots.values()):
                if lot.exiting:
                    continue
                try:
                    self._exit_lot(lot, reason)
                except (NetworkError, ExchangeError) as exc:
                    log.error("could not sell lot %d: %s", lot.id, exc)
            self._sell_dust(reason)
        for _ in range(3):  # some exchanges settle market orders a moment later
            if not any(t.kind == EXIT for t in self.orders.values()):
                break
            try:
                self._sync()
            except (NetworkError, ExchangeError) as exc:
                log.error("could not confirm exits: %s", exc)
                break

    def _sell_dust(self, reason: str) -> None:
        rules = self.rules
        if rules is None or self.lots:
            return
        qty = floor_to(min(self.dust, self.coin), rules.amount_step)
        if qty < max(rules.min_amount, rules.amount_step) or qty * self.bid < rules.min_cost:
            return
        try:
            self._create("market", "sell", qty, None, kind=EXIT, reason=reason)
        except (NetworkError, ExchangeError) as exc:
            log.error("could not sell leftover %s: %s", self.base, exc)

    # ------------------------------------------------------------------
    # logging
    # ------------------------------------------------------------------
    def _px(self, price: float | None) -> str:
        if price is None:
            return "-"
        tick = self.rules.price_tick if self.rules else 0.01
        decimals = max(0, -math.floor(math.log10(tick))) if tick < 1 else 0
        return f"{price:.{decimals}f}"

    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg, *args)

    def _status(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_status < self.cfg.status_every_s:
            return
        self._last_status = now
        equity = self.equity()
        log.info("%s %s | equity %.2f %s (%+.2f%%) | round trips %d | lots %d "
                 "| orders %d | step %.2f%%%s", self.symbol,
                 self._px(self.last_price), equity, self.quote,
                 (equity / self.cfg.capital - 1) * 100, len(self.trips),
                 len(self.lots), len(self.orders), self.step * 100,
                 " | cooling down after a stop" if now < self.cooldown_until else "")
