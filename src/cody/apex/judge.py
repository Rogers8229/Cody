"""The Judge: exit logic for an open paper position, in the prompt's priority order.

1. Hard stop: -20% from entry, or rug risk spikes above 40.  -> sell 100%
2. Time decay: no 2x within 4 hours.                          -> sell 100%
3. Correlation: leader asset (WIF / BRETT) -5% in 5 minutes.  -> sell 50%, once
4. Take profit: +50% sell 50%; +200% sell 25% of the rest; +1000% flag only
5. Trailing stop: once up 100%, exit if price falls 20% from its peak.

``judge_tick`` is pure apart from mutating the position it is given, so the
same function drives the ledger review and the tests.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .config import JudgeCfg


@dataclass
class PaperPosition:
    id: str
    symbol: str
    chain: str
    address: str
    entry_price: float
    entry_ts: float
    cost_usd: float
    qty: float
    remaining_qty: float
    peak_price: float
    tier: str = ""
    entry_rug_risk: float = 0.0
    entry_win_probability: float = 0.0
    tp1_done: bool = False
    tp2_done: bool = False
    tp3_done: bool = False
    corr_exit_done: bool = False
    proceeds_usd: float = 0.0
    closed: bool = False
    close_reason: str = ""
    log: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PaperPosition":
        return cls(**d)

    def mark_value(self, price: float) -> float:
        return self.remaining_qty * price

    def pnl_usd(self, price: float) -> float:
        return self.proceeds_usd + self.mark_value(price) - self.cost_usd


@dataclass(frozen=True)
class ExitAction:
    rule: str
    sell_qty: float
    price: float
    proceeds_usd: float
    note: str


def _sell(pos: PaperPosition, qty: float, price: float, gas: float, rule: str,
          note: str, ts: float) -> ExitAction:
    qty = min(qty, pos.remaining_qty)
    proceeds = max(qty * price - gas, 0.0)
    pos.remaining_qty -= qty
    pos.proceeds_usd += proceeds
    if pos.remaining_qty <= pos.qty * 1e-9:
        pos.remaining_qty = 0.0
        pos.closed = True
        pos.close_reason = rule
    act = ExitAction(rule, qty, price, proceeds, note)
    pos.log.append({"ts": ts, **asdict(act)})
    return act


def judge_tick(pos: PaperPosition, cfg: JudgeCfg, price: float, now: float,
               rug_risk: Optional[float] = None, rug_spike_exit: float = 40.0,
               leader_change_5m: Optional[float] = None, gas_usd: float = 0.0
               ) -> list[ExitAction]:
    if pos.closed or price <= 0:
        return []
    pos.peak_price = max(pos.peak_price, price)
    e = pos.entry_price
    gain = price / e - 1.0
    acts: list[ExitAction] = []

    # 1. hard stop
    if price <= e * (1 - cfg.stop_loss_pct):
        return [_sell(pos, pos.remaining_qty, price, gas_usd, "stop_loss",
                      f"{gain:+.1%} from entry", now)]
    if rug_risk is not None and rug_risk > rug_spike_exit:
        return [_sell(pos, pos.remaining_qty, price, gas_usd, "rug_spike",
                      f"rug risk {rug_risk:.0f} > {rug_spike_exit:.0f}", now)]

    # 2. time decay
    held_h = (now - pos.entry_ts) / 3600.0
    if held_h >= cfg.time_decay_hours and \
            pos.peak_price < e * cfg.time_decay_multiple:
        return [_sell(pos, pos.remaining_qty, price, gas_usd, "time_decay",
                      f"no {cfg.time_decay_multiple:.0f}x in {held_h:.1f}h", now)]

    # 3. correlation exit
    if leader_change_5m is not None and not pos.corr_exit_done and \
            leader_change_5m <= -cfg.correlation_drop_pct:
        pos.corr_exit_done = True
        acts.append(_sell(pos, pos.remaining_qty * cfg.correlation_exit_frac, price,
                          gas_usd, "correlation",
                          f"leader {leader_change_5m:+.1%} in 5m", now))
        if pos.closed:
            return acts

    # 5. trailing stop (checked before new take-profits: a falling price
    #    should not trigger a partial sell and then a trail in the same tick)
    armed = pos.peak_price >= e * (1 + cfg.trailing_arm_gain)
    if armed and price <= pos.peak_price * (1 - cfg.trailing_stop_pct):
        acts.append(_sell(pos, pos.remaining_qty, price, gas_usd, "trailing_stop",
                          f"{price / pos.peak_price - 1:+.1%} from peak", now))
        return acts

    # 4. take-profit ladder
    if not pos.tp1_done and gain >= cfg.tp1_gain:
        pos.tp1_done = True
        acts.append(_sell(pos, pos.remaining_qty * cfg.tp1_sell_frac, price, gas_usd,
                          "tp1", f"{gain:+.0%}", now))
    if not pos.tp2_done and gain >= cfg.tp2_gain and not pos.closed:
        pos.tp2_done = True
        acts.append(_sell(pos, pos.remaining_qty * cfg.tp2_sell_frac, price, gas_usd,
                          "tp2", f"{gain:+.0%}", now))
    if not pos.tp3_done and gain >= cfg.tp3_gain:
        pos.tp3_done = True
        pos.log.append({"ts": now, "rule": "tp3", "note":
                        f"{gain:+.0%}: trailing stop already active, riding the rest"})
    return acts


def force_exit(pos: PaperPosition, price: float, now: float, gas_usd: float,
               rule: str, note: str = "") -> Optional[ExitAction]:
    """Close whatever is left, e.g. when the data ends."""
    if pos.closed or pos.remaining_qty <= 0:
        return None
    return _sell(pos, pos.remaining_qty, price, gas_usd, rule, note, now)


def judge_bar(pos: PaperPosition, cfg: JudgeCfg, o: float, h: float, l: float, c: float,
              now: float, *, skip_open: bool = False,
              leader_change_5m: Optional[float] = None, gas_usd: float = 0.0,
              rug_spike_exit: float = 40.0) -> list[ExitAction]:
    """Apply the Judge to one OHLC candle, pessimistically.

    The path inside a candle is unknown, so assume the worst order for a long:
    open, then the low, then the high, then the close.

    * Stops (fixed or trailing) fill at their level, or at the open if the
      candle opened through them (a gap).
    * Take-profits fill at their level when the high reaches it.
    * A trailing stop armed by this candle's high can fire on the way down
      to the close, at the trailing level.
    * The correlation exit is checked at the close, when the leader's 5-minute
      move for this minute is known.
    ``skip_open`` is for the candle the position was bought at the open of.
    """
    acts: list[ExitAction] = []

    def tick(price: float, lead: Optional[float] = None) -> None:
        if not pos.closed:
            acts.extend(judge_tick(pos, cfg, price, now, leader_change_5m=lead,
                                   rug_spike_exit=rug_spike_exit, gas_usd=gas_usd))

    def stop_level() -> float:
        level = pos.entry_price * (1 - cfg.stop_loss_pct)
        if pos.peak_price >= pos.entry_price * (1 + cfg.trailing_arm_gain):
            level = max(level, pos.peak_price * (1 - cfg.trailing_stop_pct))
        return level

    if not skip_open:
        tick(o)                                   # gaps and time decay fill here
    if not pos.closed and l <= stop_level():
        tick(stop_level())                        # the low came first
    if not pos.closed:
        for gain in sorted((cfg.tp1_gain, cfg.tp2_gain, cfg.tp3_gain)):
            level = pos.entry_price * (1 + gain)
            if l < level <= h:                    # only prices this candle traded
                tick(level)                       # (levels <= open filled at open)
        tick(h)                                   # new peak
    if not pos.closed and c <= stop_level():
        tick(stop_level())                        # trail from the new peak
    tick(c, leader_change_5m)
    return acts
