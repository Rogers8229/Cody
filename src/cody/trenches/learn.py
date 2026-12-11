"""The learning loop: every closed trade teaches the desk something.

The desk keeps a scoreboard per *cell*: one bot, in one market regime, on one
side (e.g. "dip_buyer / trend_up / long"). Each cell's average result in R
(R = profit divided by the money the stop put at risk) is shrunk toward zero
until it has evidence ("no verdict under 30 trades"), and older trades slowly
fade so the desk adapts when an edge decays.

* Size follows evidence:  multiplier = clip(1 + 2 x shrunk mean R, 0.25, 1.5).
  A cell earning +0.25R a trade trades at 1.5x; one losing gets 0.25x but keeps
  trading, because the only way to find out whether it recovered is to trade it
  small. That is the "get your hands dirty and learn" part, with a hard limit
  on what the lesson can cost.
* Bench a confidently broken cell: 40+ trades and a t-statistic below -2.
  It sits out 30 days (the graveyard), then comes back at the floor size with
  half its old evidence forgotten.
* Every losing trade gets a post-mortem label, as in the Hedge Fund prompt:
      A  normal loss: rules followed, the market went the other way
      B  execution: it lost much more than 1R (gap, slippage, delisting)
      C  wrong regime: a probe trade in a regime the bot was not built for
      D  broken edge: the cell is benched or deep in negative evidence
  Only B, C and D call for a change; A is the cost of having an edge.
* Calibration: each trade carries the win probability the desk believed at
  entry; the Brier score in the report shows whether those beliefs were honest.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import LearnConfig


@dataclass
class Cell:
    n: float = 0.0
    sum_r: float = 0.0
    sum_r2: float = 0.0
    wins: float = 0.0
    trades: int = 0                 # undecayed count, for reports
    bench_until: int = -1
    benches: int = 0
    history: list[float] = field(default_factory=list)

    def mean(self) -> float:
        return self.sum_r / self.n if self.n else 0.0

    def t_stat(self) -> float:
        if self.n < 2:
            return 0.0
        m = self.mean()
        var = max(self.sum_r2 / self.n - m * m, 1e-12) * self.n / (self.n - 1)
        return m / math.sqrt(var / self.n)


class Learner:
    HALF_LIFE_TRADES = 150.0

    def __init__(self, cfg: LearnConfig):
        self.cfg = cfg
        self.cells: dict[tuple[str, str, int], Cell] = {}
        self._decay = 0.5 ** (1.0 / self.HALF_LIFE_TRADES)

    def cell(self, bot: str, regime: str, side: int) -> Cell:
        key = (bot, regime, int(side))
        c = self.cells.get(key)
        if c is None:
            c = self.cells[key] = Cell()
        return c

    # -- what the desk believes now ---------------------------------------
    def shrunk_mean(self, bot: str, regime: str, side: int) -> float:
        c = self.cell(bot, regime, side)
        return c.sum_r / (c.n + self.cfg.prior_trades)

    def p_win(self, bot: str, regime: str, side: int) -> float:
        c = self.cell(bot, regime, side)
        k = self.cfg.prior_trades
        return (c.wins + k * self.cfg.prior_win_rate) / (c.n + k)

    def benched(self, bot: str, regime: str, side: int, t: int) -> bool:
        c = self.cell(bot, regime, side)
        if c.bench_until < 0:
            return False
        if t < c.bench_until:
            return True
        # Back from the graveyard: forget half the old evidence, re-enter small.
        c.n, c.sum_r, c.sum_r2, c.wins = (c.n * 0.5, c.sum_r * 0.5,
                                         c.sum_r2 * 0.5, c.wins * 0.5)
        c.bench_until = -1
        return False

    def mult(self, bot: str, regime: str, side: int) -> float:
        if not self.cfg.enabled:
            return 1.0
        m = self.shrunk_mean(bot, regime, side)
        return min(self.cfg.cap, max(self.cfg.floor, 1.0 + self.cfg.gain * m))

    def regime_mult(self, bot: str, regime: str, side: int, prior: float,
                    probe: float) -> float:
        """The switchboard is a prior; enough evidence overrides it."""
        if not (self.cfg.enabled and self.cfg.override_switchboard):
            return prior
        c = self.cell(bot, regime, side)
        if c.trades < self.cfg.override_min_trades:
            return prior
        m = self.shrunk_mean(bot, regime, side)
        if m > self.cfg.override_edge_r:
            return 1.0
        if m < -self.cfg.override_edge_r:
            return min(prior, probe)
        return prior

    # -- learning ----------------------------------------------------------
    def record(self, bot: str, regime: str, side: int, r: float, t: int) -> bool:
        """Add one closed trade. Returns True if this trade benched the cell."""
        c = self.cell(bot, regime, side)
        d = self._decay
        c.n, c.sum_r, c.sum_r2, c.wins = c.n * d, c.sum_r * d, c.sum_r2 * d, c.wins * d
        c.n += 1.0
        c.sum_r += r
        c.sum_r2 += r * r
        c.wins += 1.0 if r > 0 else 0.0
        c.trades += 1
        c.history.append(r)
        if (self.cfg.enabled and c.bench_until < 0
                and c.trades >= self.cfg.bench_min_trades
                and c.t_stat() <= self.cfg.bench_t_stat):
            c.bench_until = t + 24 * self.cfg.bench_days
            c.benches += 1
            return True
        return False

    def label(self, r: float, regime_mult: float, benched_now: bool,
              shrunk_mean: float, cell_trades: int, exit_reason: str) -> str:
        if r >= 0:
            return "+"
        if r < -1.3 or exit_reason in ("data_end",):
            return "B"
        if regime_mult < 0.5:
            return "C"
        if benched_now or (cell_trades >= 40 and shrunk_mean <= -0.15):
            return "D"
        return "A"

    # -- carry the evidence from the backtest into paper trading -----------
    def to_json(self) -> dict:
        return {"|".join((b, r, str(sd))): {
                    "n": c.n, "sum_r": c.sum_r, "sum_r2": c.sum_r2, "wins": c.wins,
                    "trades": c.trades}
                for (b, r, sd), c in self.cells.items() if c.trades}

    @classmethod
    def from_json(cls, cfg: LearnConfig, data: dict) -> "Learner":
        lr = cls(cfg)
        for key, v in data.items():
            b, r, sd = key.split("|")
            c = lr.cell(b, r, int(sd))
            c.n, c.sum_r, c.sum_r2, c.wins = v["n"], v["sum_r"], v["sum_r2"], v["wins"]
            c.trades = int(v["trades"])
        return lr

    def table(self) -> list[dict]:
        out = []
        for (bot, regime, side), c in sorted(self.cells.items()):
            if not c.trades:
                continue
            h = c.history
            out.append({
                "bot": bot, "regime": regime, "side": "long" if side > 0 else "short",
                "trades": c.trades,
                "mean_r": sum(h) / len(h) if h else c.mean(),
                "win_rate": (sum(1 for x in h if x > 0) / len(h)) if h else
                            (c.wins / c.n if c.n else 0.0),
                "t_stat_recent": c.t_stat(), "size_mult_now": self.mult(bot, regime, side),
                "benches": c.benches})
        return out
