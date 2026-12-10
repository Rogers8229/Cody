"""The eight agents.

Each agent holds one role and may only perform the actions assigned to it.
That is enforced by `Authority`: every action an agent takes is checked against
a fixed capability table, and anything outside it raises `AuthorityError`.

    SCOUT   ping, score                 may not trace, size or buy
    GUARD   trace, kill, bury           (bury = add a deployer to GRAVEYARD)
    WHALE   rank_wallets, rate_whales   never approves alone
    PULSE   rate_pulse
    SNIPER  size                        zero authority to choose the token
    BANKER  plan_exits, sell, vault
    TRIP    check_feeds
    BOSS    approve, buy, halt, report  closes everything through BANKER

The rules that span agents ("the agent that finds a token may never size, buy
or sell it", "no agent may grade its own work") fall out of the table and of
the BOSS re-checking every stage it did not perform itself.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..config import ExecutionConfig
from ..execution import compute_slippage_bps
from ..models import TokenSnapshot
from .config import NightConfig
from .world import RpcReading, SocialObs, WalletBuy

SCOUT, GUARD, WHALE, PULSE = "SCOUT", "GUARD", "WHALE", "PULSE"
SNIPER, BANKER, TRIP, BOSS = "SNIPER", "BANKER", "TRIP", "BOSS"
AGENTS = (SCOUT, GUARD, WHALE, PULSE, SNIPER, BANKER, TRIP, BOSS)

CAPABILITIES: dict[str, frozenset[str]] = {
    SCOUT: frozenset({"ping", "score"}),
    GUARD: frozenset({"trace", "kill", "bury"}),
    WHALE: frozenset({"rank_wallets", "rate_whales"}),
    PULSE: frozenset({"rate_pulse"}),
    SNIPER: frozenset({"size"}),
    BANKER: frozenset({"plan_exits", "sell", "vault"}),
    TRIP: frozenset({"check_feeds"}),
    BOSS: frozenset({"approve", "buy", "halt", "report"}),
}


class AuthorityError(PermissionError):
    pass


@dataclass
class Authority:
    log: dict[tuple[str, str], int] = field(default_factory=dict)

    def require(self, agent: str, action: str) -> None:
        if action not in CAPABILITIES.get(agent, frozenset()):
            raise AuthorityError(f"{agent} is not allowed to {action}")
        self.log[(agent, action)] = self.log.get((agent, action), 0) + 1


def age_min(age_s: float) -> float:
    """Pair age in minutes, floored at one so rates stay finite."""
    return max(1.0, age_s / 60.0)


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


# ---------------------------------------------------------------------------
# evidence records
# ---------------------------------------------------------------------------
@dataclass
class Lot:
    mint: str
    symbol: str
    ts: float
    age_s: float
    dims: dict[str, float]
    distance: float
    passed: bool
    author: str = SCOUT


@dataclass
class GuardVerdict:
    mint: str
    deployer: str
    lineage: list[str]
    flags: list[tuple[str, float]]
    p_rug: float
    kill: bool
    why: str
    graveyard_hit: str | None = None
    author: str = GUARD


@dataclass
class WhaleView:
    tracked_in: list[str]
    delta_logit: float
    author: str = WHALE


@dataclass
class PulseView:
    posts: int
    accounts: int
    ratio: float
    pulse: float
    campaign: bool
    author: str = PULSE


@dataclass
class SizeDecision:
    p: float
    b: float
    cost: float
    f_star: float
    fraction: float
    notional_usd: float
    why: str
    author: str = SNIPER


@dataclass
class ExitPlan:
    hard_stop_pct: float
    rungs: list[tuple[float, float]]
    trail_pct: float
    trail_after_rung: int
    author: str = BANKER


@dataclass
class Ticket:
    """What travels down the pipeline. Built by the BOSS from the stages'
    evidence; the SNIPER receives it and cannot pick a different token."""
    mint: str
    symbol: str
    ts: float
    price: float
    liquidity_usd: float
    lot: Lot | None = None
    guard: GuardVerdict | None = None
    whale: WhaleView | None = None
    pulse: PulseView | None = None
    size: SizeDecision | None = None
    plan: ExitPlan | None = None

    def evidence(self) -> dict[str, Any]:
        from dataclasses import asdict
        return {k: (asdict(v) if v is not None else None) for k, v in (
            ("lot", self.lot), ("guard", self.guard), ("whale", self.whale),
            ("pulse", self.pulse), ("size", self.size), ("plan", self.plan))}


# ---------------------------------------------------------------------------
# the agents
# ---------------------------------------------------------------------------
@dataclass
class Agent:
    authority: Authority
    cfg: NightConfig
    name: str = ""

    def _can(self, action: str) -> None:
        self.authority.require(self.name, action)


@dataclass
class Scout(Agent):
    """Pings every new pair in its first 15 minutes and scores 5 dimensions:
    gap, liquidity, speed, whales, pulse. Converts them into one distance from
    the ideal token; passes only tokens inside the green arc."""
    name: str = SCOUT

    def ping(self, snap: TokenSnapshot, social: SocialObs,
             smart_buyers: int) -> Lot | None:
        self._can("ping")
        if snap.age_s > self.cfg.scout.window_s:
            return None
        self._can("score")
        c = self.cfg.scout
        move = snap.change_1h  # for a pair under an hour old: change since launch
        if move <= 0:
            gap = 0.0
        elif move < 0.3:
            gap = move / 0.3
        elif move <= 1.0:
            gap = 1.0
        else:
            gap = _clamp(1.0 - (move - 1.0) / 1.5)  # overextended: no room left
        dims = {
            "gap": gap,
            "liquidity": _clamp(math.log10(max(snap.liquidity_usd, 1) / 10_000)),
            "speed": 0.5 * _clamp((snap.volume_surge - 1.0) / 4.0)
                     + 0.5 * _clamp((snap.buy_pressure - 0.5) / 0.3),
            # rates, not totals: a count mostly measures how old the pair is
            "whales": _clamp(smart_buyers / age_min(snap.age_s) / 0.75),
            "pulse": _clamp(math.log1p(social.posts / age_min(snap.age_s))
                            / math.log1p(40)),
        }
        w = {"gap": c.w_gap, "liquidity": c.w_liquidity, "speed": c.w_speed,
             "whales": c.w_whales, "pulse": c.w_pulse}
        dist = math.sqrt(sum(w[k] * (1 - v) ** 2 for k, v in dims.items())
                         / sum(w.values()))
        return Lot(snap.mint, snap.symbol, snap.ts, snap.age_s,
                   {k: round(v, 4) for k, v in dims.items()}, round(dist, 4),
                   dist <= c.green_arc)


@dataclass
class Guard(Agent):
    """Assumes every token is a rug until the wallets prove otherwise. Traces
    the deployer 3 hops back; one ancestor in the graveyard is a KILL. Combines
    the flags into P(rug); above 0.35 is a KILL with one line why."""
    name: str = GUARD

    def trace(self, snap: TokenSnapshot, deployer: str, lineage: list[str],
              deployer_age_s: float, sell_ok: bool,
              graveyard: set[str]) -> GuardVerdict:
        self._can("trace")
        c = self.cfg.guard
        lineage = lineage[:c.trace_hops]
        for w in [deployer, *lineage]:
            if w in graveyard:
                self._can("kill")
                rel = "deployer" if w == deployer else \
                    f"ancestor {lineage.index(w) + 1} hop(s) back"
                return GuardVerdict(
                    snap.mint, deployer, lineage, [("graveyard", 99.0)], 1.0,
                    True, f"KILL: {rel} {w} is in the graveyard", w)
        flags: list[tuple[str, float]] = [
            ("sell_sim_failed", 5.0) if not sell_ok else ("sell_sim_ok", -0.6),
            ("mint_authority_live", 0.8) if not snap.mint_authority_revoked
            else ("mint_authority_revoked", -0.8),
            ("lp_unlocked", 0.8) if not snap.lp_locked else ("lp_locked", -0.8),
            ("top10_concentrated", 0.7)
            if snap.top10_holder_pct > c.max_top10_holder_pct
            else ("top10_spread", -0.5),
            ("fresh_deployer", 0.4) if deployer_age_s < c.fresh_deployer_age_s
            else ("aged_deployer", -0.4),
            ("lineage_clean", -0.6),
        ]
        p = _sigmoid(_logit(c.prior_p_rug) + sum(v for _, v in flags))
        kill = p > c.kill_p_rug
        if kill:
            self._can("kill")
            red = sorted((f for f in flags if f[1] > 0), key=lambda f: -f[1])
            why = (f"KILL: P(rug)={p:.2f} > {c.kill_p_rug:.2f} — "
                   + ", ".join(n for n, _ in red[:3]))
        else:
            why = f"pass: P(rug)={p:.2f}"
        return GuardVerdict(snap.mint, deployer, lineage,
                            [(n, round(v, 3)) for n, v in flags],
                            round(p, 4), kill, why)

    def bury(self, deployer: str) -> None:
        self._can("bury")


@dataclass
class Whale(Agent):
    """Tracks the 140 wallets with the best 30-day hit rate and raises or
    lowers confidence. Its output has no approve field: it never approves."""
    name: str = WHALE
    tracked: dict[str, float] = field(default_factory=dict)

    def rank(self, hit_rates: dict[str, tuple[float, int]]) -> dict[str, float]:
        self._can("rank_wallets")
        best = sorted(hit_rates.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
        self.tracked = {a: hr for a, (hr, _) in best[:self.cfg.whale.tracked_wallets]}
        return self.tracked

    def rate(self, buys: list[WalletBuy], age_s: float) -> WhaleView:
        self._can("rate_whales")
        c = self.cfg.whale
        inn = sorted({b.wallet for b in buys if b.wallet in self.tracked})
        # tracked wallets per 5 minutes of the pair's life vs. what is normal
        per5 = len(inn) / age_min(age_s) * 5.0
        delta = _clamp(c.per_wallet_logit * (per5 - c.expected_wallets),
                       -c.max_lower, c.max_raise)
        return WhaleView(inn, round(delta, 4))


@dataclass
class Pulse(Agent):
    """Counts people, not posts. 50 posts from 4 accounts is a campaign:
    a posts-per-account ratio above 4 means pulse zero."""
    name: str = PULSE

    def rate(self, obs: SocialObs, age_s: float) -> PulseView:
        self._can("rate_pulse")
        c = self.cfg.pulse
        if obs.accounts <= 0:
            return PulseView(obs.posts, 0, math.inf if obs.posts else 0.0,
                             0.0, obs.posts > 0)
        ratio = obs.posts / obs.accounts
        if ratio > c.max_posts_per_account:
            return PulseView(obs.posts, obs.accounts, round(ratio, 2), 0.0, True)
        # people per minute; full pulse = full_pulse_accounts in 15 minutes
        per_min = obs.accounts / age_min(age_s)
        pulse = _clamp(math.log1p(per_min)
                       / math.log1p(c.full_pulse_accounts / 15.0))
        return PulseView(obs.posts, obs.accounts, round(ratio, 2),
                         round(pulse, 4), False)


def round_trip_cost(notional: float, liquidity: float,
                    ex: ExecutionConfig) -> float:
    """Slippage + fees in and out, as a fraction of the position."""
    one_way = compute_slippage_bps(notional, liquidity, ex) + ex.taker_fee_bps
    return 2.0 * one_way / 10_000.0


@dataclass
class Sniper(Agent):
    """Sizes by edge: f* = (p·b − q) / b. Quarter Kelly, capped at 6% of
    equity, at most 4 open. If the edge is negative, it does nothing.

    It is handed a ticket. There is no parameter through which it could name,
    search for or swap the token: zero authority to choose."""
    name: str = SNIPER

    def size(self, ticket: Ticket, equity: float, open_positions: int,
             record: "TrackRecord | None" = None) -> SizeDecision:
        self._can("size")
        c, bk = self.cfg.sniper, self.cfg.banker
        if open_positions >= c.max_open:
            return SizeDecision(0, 0, 0, 0, 0, 0.0, f"max {c.max_open} open")
        if ticket.guard is None or ticket.whale is None or ticket.pulse is None:
            return SizeDecision(0, 0, 0, 0, 0, 0.0, "no evidence")
        record = record or TrackRecord()
        pulse_term = (c.pulse_logit_weight * (ticket.pulse.pulse - 0.5)
                      if ticket.pulse.pulse > 0 else c.dead_pulse_logit)
        raw = (_logit(c.base_p) + ticket.whale.delta_logit + pulse_term
               - c.rug_logit_weight * ticket.guard.p_rug)
        p = _sigmoid(raw + record.calibration_offset(c.prior_trades))
        b = record.payoff_ratio(c.prior_b, c.prior_trades)
        # the payoff ratio is net of costs at the prior's typical size; this
        # ticket's own extra cost (thin pool, big size) comes off the top
        notional = c.max_position_pct * equity
        f_star = cost = 0.0
        for _ in range(2):
            cost = round_trip_cost(max(notional, 1.0), ticket.liquidity_usd,
                                   self.cfg.execution)
            base_cost = round_trip_cost(1.0, 1e12, self.cfg.execution)
            b_net = max(1e-6, b - (cost - base_cost) / bk.hard_stop_pct)
            f_star = (p * b_net - (1 - p)) / b_net
            if f_star <= 0:
                return SizeDecision(p, b_net, cost, f_star, 0, 0.0,
                                    "negative edge: do nothing")
            fraction = min(c.kelly_fraction * f_star, c.max_position_pct)
            notional = fraction * equity
        b = b_net
        if notional < c.min_ticket_usd:
            return SizeDecision(p, b, cost, f_star, 0, 0.0, "edge too small to fill")
        return SizeDecision(p, b, cost, f_star, fraction, notional,
                            f"quarter Kelly {fraction:.2%} of equity")


@dataclass
class TrackRecord:
    """Closed trades the SNIPER learns from: (predicted p, return fraction).
    Both corrections are shrunk toward the priors until there is a sample."""
    trades: list[tuple[float, float]] = field(default_factory=list)

    def add(self, p_pred: float, ret: float) -> None:
        self.trades.append((p_pred, ret))

    def calibration_offset(self, k: int) -> float:
        n = len(self.trades)
        if n == 0:
            return 0.0
        mean_p = sum(p for p, _ in self.trades) / n
        wins = sum(1 for _, r in self.trades if r > 0)
        smoothed = (wins + k * mean_p) / (n + k)
        smoothed = min(0.99, max(0.01, smoothed))
        mean_p = min(0.99, max(0.01, mean_p))
        return _logit(smoothed) - _logit(mean_p)

    def payoff_ratio(self, prior_b: float, k: int) -> float:
        wins = [r for _, r in self.trades if r > 0]
        losses = [-r for _, r in self.trades if r <= 0]
        if len(wins) < 3 or len(losses) < 3:
            return prior_b
        emp = (sum(wins) / len(wins)) / max(1e-6, sum(losses) / len(losses))
        n = len(self.trades)
        return (k * prior_b + n * emp) / (k + n)


@dataclass
class NightPosition:
    mint: str
    symbol: str
    deployer: str
    opened_ts: float
    entry_price: float           # fill price
    cost_basis: float            # USD paid incl. fees
    entry_qty: float
    qty: float
    peak: float
    p_pred: float
    rungs_hit: int = 0
    realized: float = 0.0
    exits: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Banker(Agent):
    """Sells 40% at 1.6x, 30% at 2.4x, 20% at 4x and trails the rest. Hard
    stop at −22%. Every +$1,000 of profit goes to the VAULT."""
    name: str = BANKER

    def plan(self, ticket: Ticket) -> ExitPlan:
        self._can("plan_exits")
        b = self.cfg.banker
        return ExitPlan(b.hard_stop_pct, [(float(m), float(s)) for m, s in b.ladder],
                        b.trail_pct, b.trail_after_rung)

    def exits(self, pos: NightPosition, price: float) -> list[tuple[float, str]]:
        """Sell orders (qty, reason) for this price. Never paused by TRIP."""
        self._can("sell")
        b = self.cfg.banker
        pos.peak = max(pos.peak, price)
        if price <= pos.entry_price * (1 - b.hard_stop_pct):
            return [(pos.qty, "hard_stop")]
        out, left = [], pos.qty
        while pos.rungs_hit < len(b.ladder):
            mult, share = b.ladder[pos.rungs_hit]
            if price < pos.entry_price * float(mult):
                break
            q = min(left, pos.entry_qty * float(share))
            pos.rungs_hit += 1
            if q > 0:
                out.append((q, f"rung_{pos.rungs_hit}@{mult}x"))
                left -= q
        if (pos.rungs_hit >= b.trail_after_rung and left > 0
                and price <= pos.peak * (1 - b.trail_pct)):
            out.append((left, "trail"))
        return out

    def liquidate(self, pos: NightPosition, reason: str) -> list[tuple[float, str]]:
        self._can("sell")
        return [(pos.qty, reason)] if pos.qty > 0 else []

    def vault_due(self, realized_total: float, vaulted_steps: int) -> int:
        """How many new $1,000 steps of profit to lock right now."""
        self._can("vault")
        step = self.cfg.banker.vault_step_usd
        return max(0, int(realized_total // step) - vaulted_steps)


@dataclass
class TripState:
    paused: bool
    why: str
    winner: RpcReading | None


@dataclass
class Trip(Agent):
    """Races two RPCs. If latency passes 900 ms or price data is older than
    2 s, entries pause. Exits are never paused."""
    name: str = TRIP

    def check(self, readings: list[RpcReading]) -> TripState:
        self._can("check_feeds")
        c = self.cfg.trip
        race = sorted(readings, key=lambda r: r.latency_ms)
        for r in race:
            if r.latency_ms <= c.max_latency_ms and r.data_age_s <= c.max_data_age_s:
                return TripState(False, f"{r.name} {r.latency_ms:.0f} ms, "
                                        f"data {r.data_age_s:.1f} s", r)
        bits = []
        for r in race:
            if r.latency_ms > c.max_latency_ms:
                bits.append(f"{r.name} {r.latency_ms:.0f} ms > {c.max_latency_ms:.0f}")
            else:
                bits.append(f"{r.name} data {r.data_age_s:.1f} s > "
                            f"{c.max_data_age_s:.0f} s")
        return TripState(True, "; ".join(bits), race[0] if race else None)


STAGE_AUTHORS = {"lot": SCOUT, "guard": GUARD, "whale": WHALE, "pulse": PULSE,
                 "size": SNIPER, "plan": BANKER}


@dataclass
class Boss(Agent):
    """Runs the desk. Approves only tickets that went through every stage, in
    order, each stage done by its own agent; re-checks the SNIPER's numbers
    rather than trusting them. No evidence means NO TRADE."""
    name: str = BOSS

    def approve(self, ticket: Ticket, equity: float, open_positions: int,
                entries_paused: bool) -> tuple[bool, str]:
        self._can("approve")
        for stage, author in STAGE_AUTHORS.items():
            ev = getattr(ticket, stage)
            if ev is None:
                return False, f"NO TRADE: no {stage} evidence"
            if ev.author != author:
                return False, f"NO TRADE: {stage} came from {ev.author}, not {author}"
        if not ticket.lot.passed:
            return False, "NO TRADE: outside the green arc"
        if ticket.guard.kill:
            return False, "NO TRADE: GUARD killed it"
        s, c = ticket.size, self.cfg.sniper
        if s.f_star <= 0 or s.notional_usd <= 0:
            return False, f"NO TRADE: {s.why}"
        if s.fraction > c.max_position_pct + 1e-9 or \
                s.notional_usd > c.max_position_pct * equity + 0.01:
            return False, "NO TRADE: size above the 6% cap"
        if s.fraction > c.kelly_fraction * s.f_star + 1e-9:
            return False, "NO TRADE: size above quarter Kelly"
        if open_positions >= c.max_open:
            return False, f"NO TRADE: already {open_positions} open"
        if entries_paused:
            return False, "NO TRADE: TRIP paused entries"
        return True, "approved"
