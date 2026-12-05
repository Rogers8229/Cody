"""The Harvester bot: scan live Kalshi markets for validated rules, paper-trade them.

A rule here is exactly a study cell (window x price band x mode x category), so
the bot trades what the study measured and nothing else. Every paper order,
fill and settlement is appended to a JSONL ledger; settlement uses Kalshi's own
result, so the paper record is as real as a record without money can be.

Live order placement is deliberately not wired in. Kalshi's trading API needs
a signed key; add it only after the paper ledger has agreed with the study for
long enough to matter (see README).
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

from .client import KalshiClient
from .collect import parse_ts, series_of
from .fees import order_fee
from .study import BUCKETS, CATEGORIES, MODES, WINDOWS, category_index


@dataclass
class LiveRule:
    name: str
    mode: str                       # "maker" or "taker"
    hours: tuple[float, float]      # hours before scheduled expiry
    price: tuple[float, float]      # price of the contract bought
    categories: list[str] | None = None   # None = any
    side: str = "any"               # "yes", "no" or "any"

    @classmethod
    def from_cell(cls, window: int, bucket: int, mode: int, cat: int | None) -> "LiveRule":
        return cls(name=f"{MODES[mode]}-{WINDOWS[window][0]}-{WINDOWS[window][1]}h-"
                        f"{int(BUCKETS[bucket][0]*100)}-{int(BUCKETS[bucket][1]*100)}c-"
                        f"{'all' if cat is None else CATEGORIES[cat].lower()}",
                   mode=MODES[mode], hours=WINDOWS[window], price=BUCKETS[bucket],
                   categories=None if cat is None else [CATEGORIES[cat]])


@dataclass
class BotConfig:
    rules: list[LiveRule] = field(default_factory=list)
    max_spread: float = 0.10
    min_volume: float = 200.0
    stake_frac: float = 0.05
    max_order_usd: float = 250.0
    min_contracts: int = 10
    max_per_event: int = 2
    maker_rest_hours: float = 2.0
    start_equity: float = 1000.0
    ledger: str = "data/paper_ledger.jsonl"

    @classmethod
    def load(cls, path: str | Path) -> "BotConfig":
        d = json.loads(Path(path).read_text())
        rules = [LiveRule(**{**r, "hours": tuple(r["hours"]), "price": tuple(r["price"])})
                 for r in d.pop("rules", [])]
        return cls(rules=rules, **d)


@dataclass
class Signal:
    rule: str
    mode: str
    ticker: str
    event_ticker: str
    side: str                 # "yes" or "no"
    price: float              # the price we pay (maker: our bid)
    hours_to_expiry: float
    category: str


def market_signals(m: dict, category: str, rules: Iterable[LiveRule], cfg: BotConfig,
                   now: float) -> list[Signal]:
    """Signals for one open market, from its current top of book."""
    out: list[Signal] = []
    try:
        bid = float(m.get("yes_bid_dollars") or 0)
        ask = float(m.get("yes_ask_dollars") or 1)
    except (TypeError, ValueError):
        return out
    if bid <= 0 or ask >= 1 or ask <= bid or ask - bid > cfg.max_spread:
        return out
    if float(m.get("volume_fp") or 0) < cfg.min_volume:
        return out
    exp = parse_ts(m.get("expected_expiration_time")) or parse_ts(m.get("close_time"))
    hours = (exp - now) / 3600.0
    cat = CATEGORIES[category_index(category)]
    for r in rules:
        if not r.hours[0] <= hours < r.hours[1]:
            continue
        if r.categories and cat not in r.categories:
            continue
        for side in ("yes", "no"):
            if r.side not in ("any", side):
                continue
            if r.mode == "taker":
                price = ask if side == "yes" else 1.0 - bid
            else:
                price = bid if side == "yes" else 1.0 - ask
            price = round(price, 4)
            if r.price[0] <= price < r.price[1]:
                out.append(Signal(r.name, r.mode, m["ticker"], m["event_ticker"], side,
                                  price, round(hours, 2), cat))
    return out


def scan(client: KalshiClient, cfg: BotConfig, now: float | None = None,
         max_pages: int | None = None) -> list[Signal]:
    now = now or time.time()
    series = {s["ticker"]: s.get("category") or "" for s in client.series()}
    max_h = max((r.hours[1] for r in cfg.rules), default=0)
    signals: list[Signal] = []
    for m in client.paginate("/markets", "markets",
                             {"status": "open", "mve_filter": "exclude",
                              "max_close_ts": int(now + max_h * 3600 + 7 * 86400)},
                             max_pages=max_pages):
        signals.extend(market_signals(m, series.get(series_of(m["event_ticker"]), ""),
                                      cfg.rules, cfg, now))
    return signals


# --- paper ledger -------------------------------------------------------------------

class PaperLedger:
    """Append-only JSONL. State is rebuilt by replaying it, so it cannot drift."""

    def __init__(self, path: str | Path, start_equity: float):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.start_equity = start_equity
        self.orders: dict[str, dict] = {}     # resting maker orders
        self.positions: dict[str, dict] = {}  # filled, unsettled
        self.closed: list[dict] = []
        self.cash = start_equity
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                if line.strip():
                    self._apply(json.loads(line))

    def _apply(self, e: dict) -> None:
        kind = e["kind"]
        if kind == "order":
            self.orders[e["id"]] = e
        elif kind == "cancel":
            self.orders.pop(e["id"], None)
        elif kind == "fill":
            self.orders.pop(e["id"], None)
            self.positions[e["id"]] = e
            self.cash -= e["cost"]
        elif kind == "settle":
            pos = self.positions.pop(e["id"], None)
            if pos:
                self.cash += e["payout"]
                self.closed.append({**pos, **e})

    def _write(self, e: dict) -> None:
        e = {"t": time.time(), **e}
        with self.path.open("a") as f:
            f.write(json.dumps(e) + "\n")
        self._apply(e)

    @property
    def locked(self) -> float:
        return sum(p["cost"] for p in self.positions.values())

    @property
    def equity(self) -> float:
        return self.cash + self.locked

    def held_tickers(self) -> set[str]:
        return {p["ticker"] for p in self.positions.values()} | \
               {o["ticker"] for o in self.orders.values()}

    def event_count(self, event: str) -> int:
        return sum(1 for p in list(self.positions.values()) + list(self.orders.values())
                   if p["event_ticker"] == event)

    def order(self, s: Signal, contracts: int) -> None:
        self._write({"kind": "order", "id": uuid.uuid4().hex[:12], **asdict(s),
                     "contracts": contracts})

    def fill(self, order: dict, fee: float) -> None:
        cost = order["contracts"] * order["price"] + fee
        self._write({"kind": "fill", **{k: order[k] for k in order if k not in ("kind", "t")},
                     "fee": fee, "cost": round(cost, 4)})

    def cancel(self, oid: str, why: str) -> None:
        self._write({"kind": "cancel", "id": oid, "why": why})

    def settle(self, pid: str, result: str) -> None:
        pos = self.positions[pid]
        won = result == pos["side"]
        payout = float(pos["contracts"]) if won else 0.0
        self._write({"kind": "settle", "id": pid, "result": result, "payout": payout,
                     "pnl": round(payout - pos["cost"], 4)})


def _fill_through(trades: list[dict], side: str, price: float) -> bool:
    """A resting bid fills when someone trades strictly through it (no queue luck)."""
    for t in trades:
        yp = float(t.get("yes_price_dollars") or 0)
        if side == "yes" and 0 < yp < price:
            return True
        if side == "no" and yp > 1.0 - price:
            return True
    return False


def run_once(client: KalshiClient, cfg: BotConfig, log=print, now: float | None = None,
             max_pages: int | None = None) -> PaperLedger:
    now = now or time.time()
    led = PaperLedger(cfg.ledger, cfg.start_equity)
    # 1. settle filled positions whose markets have resolved
    for pid, pos in list(led.positions.items()):
        m = client.get(f"/markets/{pos['ticker']}").get("market", {})
        if (m.get("result") or "") in ("yes", "no"):
            led.settle(pid, m["result"])
            log(f"  settled {pos['ticker']} {pos['side']} -> {m['result']}")
    # 2. resting maker orders: fill if traded through, cancel when stale
    for oid, o in list(led.orders.items()):
        trades = client.get("/markets/trades", {"ticker": o["ticker"],
                                                "min_ts": int(o["t"]), "limit": 1000}
                            ).get("trades", [])
        if _fill_through(trades, o["side"], o["price"]):
            led.fill(o, order_fee(o["contracts"], o["price"], maker=True))
            log(f"  maker fill {o['ticker']} {o['side']} {o['contracts']} @ {o['price']}")
        elif now - o["t"] > cfg.maker_rest_hours * 3600:
            led.cancel(oid, "expired")
    # 3. new signals
    held = led.held_tickers()
    signals = scan(client, cfg, now, max_pages)
    log(f"  {len(signals)} signals; equity ${led.equity:,.2f}, cash ${led.cash:,.2f}")
    for s in signals:
        if s.ticker in held or led.event_count(s.event_ticker) >= cfg.max_per_event:
            continue
        stake = min(cfg.stake_frac * led.equity, cfg.max_order_usd)
        contracts = int(stake / s.price)
        if contracts < cfg.min_contracts:
            continue
        fee = order_fee(contracts, s.price, maker=(s.mode == "maker"))
        if contracts * s.price + fee > led.cash - sum(
                o["contracts"] * o["price"] for o in led.orders.values()):
            continue
        led.order(s, contracts)
        oid = next(reversed(led.orders))
        if s.mode == "taker":
            led.fill(led.orders[oid], fee)
        held.add(s.ticker)
        log(f"  {s.mode} {s.side.upper()} {contracts} x {s.ticker} @ {s.price} "
            f"({s.hours_to_expiry:.1f}h, {s.rule})")
    return led


def summary(led: PaperLedger) -> dict:
    pnl = [c["pnl"] for c in led.closed]
    return {"equity": round(led.equity, 2), "cash": round(led.cash, 2),
            "open_positions": len(led.positions), "resting_orders": len(led.orders),
            "settled": len(pnl), "wins": sum(1 for c in led.closed if c["payout"] > 0),
            "realized_pnl": round(sum(pnl), 2),
            "return": round(led.equity / led.start_equity - 1, 4)}
