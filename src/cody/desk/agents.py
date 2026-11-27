"""The five agents. One job each; a coin moves left to right; any can kill it.

    Finder -> Auditor -> Judge -> Stager -> Closer

Each agent reads a short, fixed list of fields and returns a decision. None of
them sees another agent's reasoning: the Auditor never sees the Judge's score,
and the Stager sizes the order without the score at all. That separation is the
point of the prompt ("with a single agent, you get a story; with five, you get
a name"), so the code keeps it structural: each agent is a plain function of
(rules, view) and can be tested on its own.

Rule order follows the prompt: every rule beats the Judge's score. The Judge
only ever sees coins the rules already let through.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from .market import PairView
from .rules import DeskRules


@dataclass(frozen=True)
class Kill:
    agent: str
    rule: str          # "1".."7", or "judge"
    reason: str


# ---------------------------------------------------------------------------
# 1. FINDER — rules 1-2
# ---------------------------------------------------------------------------
def finder(r: DeskRules, v: PairView) -> Optional[Kill]:
    if v.liquidity_usd < r.min_liquidity_usd:
        return Kill("finder", "1", f"liquidity ${v.liquidity_usd:,.0f}")
    if v.age_s > r.max_age_s:
        return Kill("finder", "2", f"age {v.age_s / 3600:.0f}h")
    return None


# ---------------------------------------------------------------------------
# 2. AUDITOR — rules 3-4
# ---------------------------------------------------------------------------
def auditor(r: DeskRules, v: PairView) -> Optional[Kill]:
    if v.top10_pct > r.max_top10_pct:
        return Kill("auditor", "3", f"top 10 hold {v.top10_pct:.0%}")
    if v.dev_pct > r.max_dev_pct:
        return Kill("auditor", "4", f"dev wallet {v.dev_pct:.1%}")
    if r.require_mint_renounced and not v.mint_renounced:
        return Kill("auditor", "4", "mint authority not renounced")
    return None


# ---------------------------------------------------------------------------
# 3. JUDGE — 0..100, pass only >= judge_min_score, one sentence why
# ---------------------------------------------------------------------------
def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def judge_score(v: PairView) -> tuple[float, str]:
    """A transparent score. The prompt leaves scoring to the model's taste;
    here every point has a source, so a bad pass can be traced to a weight."""
    holders = _clamp(math.log(max(v.holders, 1) / 80.0) / math.log(30.0))
    flow = _clamp((v.buy_pressure - 0.40) / 0.30)
    activity = _clamp(v.vol_liq_ratio / 3.0)
    spread = _clamp((0.35 - v.top10_pct) / 0.25)
    lp = 1.0 if v.lp_locked else 0.0
    parts = {
        "holders": 30 * holders,
        "buy flow": 30 * flow,
        "volume/liquidity": 20 * activity,
        "holder spread": 10 * spread,
        "LP locked": 10 * lp,
    }
    score = sum(parts.values())
    best = sorted(parts, key=parts.get, reverse=True)[:2]
    why = (f"{v.holders} holders, {v.buy_pressure:.0%} buys, "
           f"vol/liq {v.vol_liq_ratio:.1f}; strongest: {', '.join(best)}")
    return score, why


def judge(r: DeskRules, v: PairView) -> tuple[Optional[Kill], float, str]:
    score, why = judge_score(v)
    if score < r.judge_min_score:
        return Kill("judge", "judge", f"score {score:.0f} < {r.judge_min_score:.0f}"), score, why
    return None, score, why


# ---------------------------------------------------------------------------
# 4. STAGER — size from the CURRENT book, stop set BEFORE entry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Ticket:
    notional_usd: float
    stop_frac: float   # stop as a fraction of the fill price (0.75 = -25%)
    est_slippage: float


def estimate_slippage(notional: float, liquidity: float) -> float:
    """Base spread plus constant-product price impact (~2 * size / pool)."""
    if liquidity <= 0:
        return 1.0
    return 0.003 + 2.0 * notional / liquidity


def stager(r: DeskRules, book_equity: float, v: PairView) -> tuple[Optional[Kill], Optional[Ticket]]:
    """Rule 5: size is a function of the book only. There is deliberately no
    argument for the last trade, the score, or how exciting the coin is."""
    notional = r.position_pct * book_equity
    slip = estimate_slippage(notional, v.liquidity_usd)
    if slip > r.max_slippage:
        return Kill("stager", "limit", f"slippage {slip:.1%} > {r.max_slippage:.0%}"), None
    return None, Ticket(notional_usd=notional, stop_frac=1.0 - r.stop_pct,
                        est_slippage=slip)


# ---------------------------------------------------------------------------
# 5. CLOSER — exits in steps, never moves a stop down
# ---------------------------------------------------------------------------
@dataclass
class OpenPosition:
    mint: str
    symbol: str
    entry_ts: float
    entry_price: float
    qty0: float
    qty: float
    stop_price: float
    peak: float
    cost_usd: float
    score: float
    why: str
    proceeds_usd: float = 0.0
    fees_usd: float = 0.0
    tp1_done: bool = False
    tp2_done: bool = False
    exits: list = None  # list[(ts, qty, price, cause)]

    def __post_init__(self) -> None:
        if self.exits is None:
            self.exits = []

    def raise_stop(self, new_stop: float) -> None:
        """The only way to touch the stop. It can go up, never down."""
        if new_stop < self.stop_price:
            raise ValueError("rule 6: a stop is never moved down")
        self.stop_price = new_stop


@dataclass(frozen=True)
class ExitInstruction:
    qty: float
    cause: str    # "rule 7", "rule 6 stop", "tp1", "tp2", "trail", "time stop"


def closer(r: DeskRules, pos: OpenPosition, v: PairView) -> list[ExitInstruction]:
    if r.sell_on_dev_exchange_transfer and v.dev_sent_to_exchange:
        return [ExitInstruction(pos.qty, "rule 7")]
    if v.price <= pos.stop_price:
        return [ExitInstruction(pos.qty, "rule 6 stop")]
    if r.max_hold_s is not None and v.ts - pos.entry_ts >= r.max_hold_s:
        return [ExitInstruction(pos.qty, "time stop")]

    pos.peak = max(pos.peak, v.price)
    out: list[ExitInstruction] = []
    remaining = pos.qty
    if not pos.tp1_done and v.price >= pos.entry_price * (1 + r.tp1_gain):
        q = min(remaining, pos.qty0 * r.tp1_frac)
        out.append(ExitInstruction(q, "tp1"))
        remaining -= q
        pos.tp1_done = True
    if not pos.tp2_done and v.price >= pos.entry_price * (1 + r.tp2_gain):
        q = min(remaining, pos.qty0 * r.tp2_frac)
        out.append(ExitInstruction(q, "tp2"))
        remaining -= q
        pos.tp2_done = True
    # "trail the rest": the trail arms once the first take-profit has filled.
    if pos.tp1_done and remaining > 0 and v.price <= pos.peak * (1 - r.trail_pct):
        out.append(ExitInstruction(remaining, "trail"))
    return out
