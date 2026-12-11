"""The hard risk layer. Plain code, no model inside, the final word on every
order. Bots propose; this decides.

Two kinds of rules, deliberately different:

* **Safety gates** reject: bad data, kill switch, daily loss limit, crisis
  pause, shorts on a spot venue, coin already held, desk or bot full, a
  position too small to trade honestly. These protect the account.
* **Caps** shrink instead of rejecting: risk per trade, position size,
  leverage, total open risk ("heat"), and BTC-correlated risk on one side.
  A trade that does not fit at full size is taken at the size that fits.

Quality never rejects here. A weak setup gets a smaller size from the tier
and learning multipliers, so the desk keeps trading and keeps learning; only
the safety gates and the caps can stop an order.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import TrenchesConfig

# Reason codes, in gate order. The first failing gate is the reason.
OK = "approved"
REASONS = (
    OK, "bad data", "kill switch", "daily loss limit", "crisis pause",
    "shorts not allowed", "regime off", "cell benched", "coin already held",
    "bot full", "desk full", "too small", "heat cap full",
    "cluster cap full", "leverage cap full",
)
REASON_ID = {r: i for i, r in enumerate(REASONS)}


@dataclass
class Order:
    t: int
    j: int
    bot: str
    side: int
    ref: float          # signal close
    stop: float
    atr: float
    strength: float
    regime: str
    regime_mult: float
    tier_mult: float
    learn_mult: float
    benched: bool
    clustered: bool     # moves with BTC (30d correlation >= threshold)
    slip: float         # per-side slippage for this coin
    target: float = float("nan")


@dataclass
class Book:
    """What the risk layer is allowed to see: totals, not opinions."""
    equity: float
    gross: float = 0.0
    heat: float = 0.0
    cluster_long: float = 0.0
    cluster_short: float = 0.0
    n_positions: int = 0
    per_bot: dict[str, int] = field(default_factory=dict)
    held: set[int] = field(default_factory=set)


@dataclass
class Decision:
    ok: bool
    reason: str
    qty: float = 0.0
    risk_usd: float = 0.0
    notional: float = 0.0
    risk_pct: float = 0.0
    shrunk_by: str = ""


NEVER = 2 ** 62     # a kill with no human resume yet lasts this long


class RiskLayer:
    """``manual_resumes=None`` (backtests): a kill pauses for
    ``kill_resume_days`` as a stand-in for a human review. A list (paper
    trading): a kill pauses until the first human resume recorded after it,
    and forever if there is none. The desk never re-arms itself."""

    def __init__(self, cfg: TrenchesConfig,
                 manual_resumes: list[int] | None = None):
        self.cfg = cfg
        self.manual_resumes = (None if manual_resumes is None
                               else sorted(manual_resumes))
        self.L = cfg.limits
        self.kill_until = -1
        self.kill_peak = 0.0
        self.kill_scale = 1.0
        self.kills: list[tuple[int, float]] = []
        self.daily_halt = False
        self.daily_halts = 0
        self.day_start = cfg.start_equity
        self.peak = cfg.start_equity
        self.crisis_until = -1

    # -- breakers ----------------------------------------------------------
    def on_new_day(self, equity: float) -> None:
        self.day_start = equity
        self.daily_halt = False

    def on_crisis(self, t: int) -> None:
        self.crisis_until = max(self.crisis_until, t + self.L.crisis_pause_hours)

    def on_mark(self, t: int, equity: float) -> None:
        if equity > self.peak:
            self.peak = equity
        if self.kill_scale < 1.0 and equity > self.kill_peak:
            self.kill_scale = 1.0          # back to a new high: full size
        if not self.daily_halt and equity <= self.day_start * (1 - self.L.daily_loss_pct):
            self.daily_halt = True
            self.daily_halts += 1
        if t >= self.kill_until and equity <= self.peak * (1 - self.L.kill_switch_pct):
            # Stop new entries, keep every stop. Paper trading waits for a
            # human; the backtest stands in for that review with a fixed pause.
            # Either way the desk comes back at a smaller size until the old
            # high is regained.
            self.kills.append((t, equity))
            if self.manual_resumes is None:
                self.kill_until = t + 24 * self.L.kill_resume_days
            else:
                self.kill_until = next(
                    (r for r in self.manual_resumes if r > t), NEVER)
            self.kill_peak = self.peak
            self.kill_scale = self.L.kill_resume_risk
            self.peak = equity

    # -- the gate ----------------------------------------------------------
    def check(self, o: Order, book: Book) -> Decision:
        cfg, L = self.cfg, self.L
        bot = cfg.bots[o.bot]
        if not (o.ref > 0 and o.stop > 0 and o.atr > 0
                and o.side * (o.ref - o.stop) > 0 and book.equity > 0):
            return Decision(False, "bad data")
        if o.t < self.kill_until:
            return Decision(False, "kill switch")
        if self.daily_halt:
            return Decision(False, "daily loss limit")
        if o.t < self.crisis_until:
            return Decision(False, "crisis pause")
        if o.side < 0 and not cfg.shorts:
            return Decision(False, "shorts not allowed")
        if o.regime_mult <= 0:
            return Decision(False, "regime off")
        if o.benched:
            return Decision(False, "cell benched")
        if o.j in book.held:
            return Decision(False, "coin already held")
        if book.per_bot.get(o.bot, 0) >= bot.max_positions:
            return Decision(False, "bot full")
        if book.n_positions >= L.max_positions:
            return Decision(False, "desk full")

        eq = book.equity
        risk_pct = (bot.risk_pct * L.risk_scale * o.regime_mult * o.tier_mult
                    * o.learn_mult * self.kill_scale)
        risk_pct = min(risk_pct, L.max_risk_pct)
        risk_usd = eq * risk_pct
        c = cfg.costs
        cost_rt = 2 * (c.taker_fee + o.slip) * c.multiplier
        per_unit = abs(o.ref - o.stop) + o.ref * cost_rt
        qty = risk_usd / per_unit
        shrunk = ""
        caps = [
            ("position cap", L.max_position_pct * eq / o.ref),
            ("leverage cap full", max(0.0, cfg.leverage_cap * eq - book.gross) / o.ref),
            ("heat cap full", max(0.0, L.max_heat_pct * eq - book.heat) / per_unit),
        ]
        if o.clustered:
            used = book.cluster_long if o.side > 0 else book.cluster_short
            caps.append(("cluster cap full",
                         max(0.0, L.max_cluster_heat_pct * eq - used) / per_unit))
        for name, limit in caps:
            if limit < qty:
                qty, shrunk = limit, name
        notional = qty * o.ref
        if notional < L.min_notional_usd:
            reason = shrunk if shrunk and shrunk != "position cap" else "too small"
            return Decision(False, reason)
        return Decision(True, OK, qty=qty, risk_usd=qty * per_unit,
                        notional=notional, risk_pct=qty * per_unit / eq,
                        shrunk_by=shrunk)
