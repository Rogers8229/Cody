"""The paper book: the Executor, the stop guard, take profit and the logger.

"The agent that finds the trade is never the one that buys it": ``buy`` only
accepts a Judge decision. Fills pay a percentage fee, a network fee and
slippage that grows with order size against pool liquidity, so a paper night
costs what a real one would.
"""
from __future__ import annotations

import math
from dataclasses import asdict
from datetime import datetime
from typing import Optional

from ..config import NightConfig
from .models import JudgeDecision, MarketView, PaperPosition, TradeRecord


def fmt_price(p: float) -> str:
    if p <= 0:
        return "$0"
    if p >= 1:
        return f"${p:,.4f}"
    decimals = min(12, -math.floor(math.log10(p)) + 3)
    return f"${p:.{decimals}f}"


def fmt_usd(v: float) -> str:
    sign = "-" if v < 0 else ""
    return f"{sign}${abs(v):,.2f}"


def trade_line(rec: TradeRecord) -> str:
    """One line per trade: when, what, how much, and exactly why."""
    t = datetime.fromtimestamp(rec.ts).strftime("%H:%M:%S")
    head = f"{t}  {rec.side:<4}  {rec.symbol[:12]:<12} {fmt_usd(rec.notional_usd):>9} @ {fmt_price(rec.price)}"
    if rec.side == "SELL" and rec.pnl_usd is not None:
        part = "" if rec.closes_position else " (part)"
        head += f"  {'+' if rec.pnl_usd >= 0 else ''}{fmt_usd(rec.pnl_usd)} ({rec.pnl_pct:+.0%}){part}"
    return f"{head}  | {rec.why}"


class PaperBook:
    def __init__(self, cfg: NightConfig, cash_usd: float) -> None:
        self.cfg = cfg
        self.cash = cash_usd
        self.positions: dict[str, PaperPosition] = {}
        self.trades: list[TradeRecord] = []
        self.fees_usd = 0.0
        self.last_prices: dict[str, float] = {}

    # -- valuation ---------------------------------------------------------
    def equity(self, prices: Optional[dict[str, float]] = None) -> float:
        prices = {**self.last_prices, **(prices or {})}
        return self.cash + sum(p.value(prices.get(m, p.entry_price))
                               for m, p in self.positions.items())

    def slippage_pct(self, notional_usd: float,
                     liquidity_usd: Optional[float]) -> float:
        if not liquidity_usd or liquidity_usd <= 0:
            return self.cfg.unknown_liquidity_slippage_pct
        slip = (self.cfg.base_slippage_pct
                + self.cfg.impact_coeff * notional_usd / liquidity_usd)
        return min(0.5, slip)

    # -- the Executor ------------------------------------------------------
    def buy(self, decision: JudgeDecision, mv: MarketView, now: float) -> TradeRecord:
        if not isinstance(decision, JudgeDecision) or not decision.buy:
            raise ValueError("the Executor only buys on a Judge BUY decision")
        if decision.mint != mv.mint:
            raise ValueError("decision and market data are for different coins")
        if mv.mint in self.positions:
            raise ValueError(f"already holding {mv.symbol}")
        cfg = self.cfg
        notional = min(decision.notional_usd, self.cash - cfg.network_fee_usd)
        if notional <= 0:
            raise ValueError("not enough cash")
        fill = mv.price_usd * (1.0 + self.slippage_pct(notional, mv.liquidity_usd))
        fee = notional * cfg.fee_pct
        qty = (notional - fee) / fill
        cost = notional + cfg.network_fee_usd
        self.cash -= cost
        self.fees_usd += fee + cfg.network_fee_usd
        self.positions[mv.mint] = PaperPosition(
            mint=mv.mint, symbol=mv.symbol, qty=qty, entry_price=fill,
            entry_ts=now, cost_usd=cost, entry_liquidity_usd=mv.liquidity_usd,
            why_bought=decision.line)
        self.last_prices[mv.mint] = mv.price_usd
        rec = TradeRecord(now, "BUY", mv.mint, mv.symbol, qty, fill, notional,
                          fee + cfg.network_fee_usd, decision.line)
        self.trades.append(rec)
        return rec

    def sell(self, mint: str, frac: float, mv: MarketView, now: float,
             why: str) -> TradeRecord:
        cfg = self.cfg
        pos = self.positions[mint]
        closing = frac >= 0.999
        qty = pos.qty if closing else pos.qty * frac
        price = max(0.0, mv.price_usd)
        fill = price * (1.0 - self.slippage_pct(qty * price, mv.liquidity_usd))
        gross = qty * fill
        fee = gross * cfg.fee_pct
        net = gross - fee - cfg.network_fee_usd
        cost_share = pos.cost_usd * qty / pos.qty0
        pnl = net - cost_share
        self.cash += net
        self.fees_usd += fee + cfg.network_fee_usd
        pos.qty -= qty
        pos.proceeds_usd += net
        self.last_prices[mint] = price
        if closing:
            del self.positions[mint]
        rec = TradeRecord(now, "SELL", mint, pos.symbol, qty, fill, gross,
                          fee + cfg.network_fee_usd, why, pnl,
                          pnl / cost_share if cost_share else 0.0, closing)
        self.trades.append(rec)
        return rec

    # -- stop guard, rug guard, take profit, trailing stop, time stop -------
    def exits(self, markets: dict[str, MarketView], now: float) -> list[TradeRecord]:
        cfg = self.cfg
        out: list[TradeRecord] = []
        for mint, pos in list(self.positions.items()):
            mv = markets.get(mint)
            if mv is None or mv.price_usd <= 0:
                continue
            price = mv.price_usd
            self.last_prices[mint] = price
            pos.peak_price = max(pos.peak_price, price)
            mult = price / pos.entry_price
            if mult <= 1.0 - cfg.stop_loss_pct:
                out.append(self.sell(mint, 1.0, mv, now,
                                     f"stop guard: {mult - 1:+.0%} "
                                     f"(limit -{cfg.stop_loss_pct:.0%})"))
            elif (pos.entry_liquidity_usd and mv.liquidity_usd is not None
                  and mv.liquidity_usd < pos.entry_liquidity_usd
                  * (1.0 - cfg.rug_liquidity_drop_pct)):
                drop = mv.liquidity_usd / pos.entry_liquidity_usd - 1.0
                out.append(self.sell(mint, 1.0, mv, now,
                                     f"rug guard: pool liquidity {drop:+.0%} "
                                     "since entry"))
            elif not pos.took_profit and mult >= cfg.take_profit_mult:
                pos.took_profit = True
                out.append(self.sell(
                    mint, cfg.take_profit_sell_frac, mv, now,
                    f"take profit: {mult:.1f}x, selling "
                    f"{cfg.take_profit_sell_frac:.0%} into the pump"))
            elif pos.took_profit and price <= pos.peak_price * (1.0 - cfg.trail_pct):
                off = price / pos.peak_price - 1.0
                out.append(self.sell(mint, 1.0, mv, now,
                                     f"trailing stop: {off:+.0%} from the "
                                     f"{fmt_price(pos.peak_price)} peak"))
            elif now - pos.entry_ts >= cfg.max_hold_min * 60:
                out.append(self.sell(mint, 1.0, mv, now,
                                     f"time stop: held {cfg.max_hold_min:.0f} min "
                                     f"at {mult - 1:+.0%}"))
        return out

    def close_all(self, markets: dict[str, MarketView], now: float,
                  why: str) -> list[TradeRecord]:
        out = []
        for mint, pos in list(self.positions.items()):
            mv = markets.get(mint)
            if mv is None:  # no fresh price: sell at the last one seen
                mv = _stale_view(pos, self.last_prices.get(mint, pos.entry_price), now)
                out.append(self.sell(mint, 1.0, mv, now, f"{why} (last known price)"))
            else:
                out.append(self.sell(mint, 1.0, mv, now, why))
        return out

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict:
        return {"cash": self.cash, "fees_usd": self.fees_usd,
                "last_prices": self.last_prices,
                "positions": [asdict(p) for p in self.positions.values()],
                "trades": [asdict(t) for t in self.trades]}

    @classmethod
    def from_dict(cls, cfg: NightConfig, data: dict) -> "PaperBook":
        book = cls(cfg, float(data["cash"]))
        book.fees_usd = float(data.get("fees_usd", 0.0))
        book.last_prices = dict(data.get("last_prices") or {})
        for p in data.get("positions") or []:
            book.positions[p["mint"]] = PaperPosition(**p)
        book.trades = [TradeRecord(**t) for t in data.get("trades") or []]
        return book


def _stale_view(pos: PaperPosition, price: float, now: float) -> MarketView:
    return MarketView(mint=pos.mint, symbol=pos.symbol, name="", dex="",
                      pair_address="", price_usd=price, liquidity_usd=None,
                      market_cap_usd=None, volume_m5=0.0, volume_h1=0.0,
                      buys_m5=0, sells_m5=0, buys_h1=0, sells_h1=0,
                      change_m5=0.0, change_h1=0.0, pair_created_ts=None, ts=now)
