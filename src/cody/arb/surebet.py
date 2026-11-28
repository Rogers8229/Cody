"""Sure-bet scanner: find locked-in profit across bookmakers, then try hard
to talk itself out of it.

Pipeline per event and market:

1. group books by the *exact* set of outcomes they quote (so a spread at -3.5
   is never combined with one at -4, and a two-way price is never combined
   with a three-way market that has a draw);
2. take the best fresh price on each outcome;
3. if the implied probabilities sum to less than 1, it is a candidate;
4. run the gates. A gate rejects; it does not shrink the stake.
"""
from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .config import OFFSHORE_BOOKS, ArbConfig
from .models import Event, Leg, Opportunity, Quote
from .odds import effective_odds

# Gate names, worst first. They show up in the rejection histogram.
INCOMPLETE = "incomplete_market"
STALE = "stale_quote"
TOO_SOON = "starts_too_soon"
TOO_GOOD = "too_good_to_be_true"
TOO_THIN = "edge_too_thin"
ROUNDING = "rounding_kills_edge"


@dataclass
class StakePlan:
    stakes: list[float]
    total: float
    payouts: list[float]
    worst_profit: float
    best_profit: float


@dataclass
class ScanReport:
    now: datetime
    opportunities: list[Opportunity] = field(default_factory=list)
    rejections: Counter = field(default_factory=Counter)
    events: int = 0
    markets: int = 0
    candidates: int = 0

    @property
    def total_locked_profit(self) -> float:
        return sum(o.worst_profit for o in self.opportunities)


def plan_stakes(effective: list[float], budget: float, round_to: float = 0.0,
                max_per_leg: float | None = None) -> StakePlan | None:
    """Split ``budget`` so every outcome pays (about) the same.

    Ideal stakes are ``budget * (1/e_i) / sum(1/e)``. Bookmakers notice stakes
    like $47.63, so stakes are rounded to ``round_to`` and every floor/ceil
    combination is checked; the one with the best *worst-case* profit wins.
    Returns None if no rounded plan fits the budget and per-leg cap.
    """
    if len(effective) < 2 or budget <= 0:
        return None
    inv = [1.0 / e for e in effective]
    s = sum(inv)
    total = budget
    if max_per_leg is not None:
        total = min(total, max_per_leg * s / max(inv))
    ideal = [total * i / s for i in inv]

    def evaluate(stakes: list[float]) -> StakePlan:
        t = sum(stakes)
        payouts = [st * e for st, e in zip(stakes, effective)]
        profits = [p - t for p in payouts]
        return StakePlan(stakes, t, payouts, min(profits), max(profits))

    if round_to <= 0:
        return evaluate(ideal)

    options = []
    for x in ideal:
        lo = math.floor(x / round_to + 1e-9) * round_to
        hi = math.ceil(x / round_to - 1e-9) * round_to
        opts = {round(v, 10) for v in (lo, hi) if v > 0}
        if not opts:
            return None
        options.append(sorted(opts))

    if len(options) > 8:     # 2^n blows up; nearest rounding is fine for outrights
        combos = [[max(min(o, key=lambda v: abs(v - x)), round_to)
                   for o, x in zip(options, ideal)]]
    else:
        combos = itertools.product(*options)

    best: StakePlan | None = None
    for combo in combos:
        stakes = list(combo)
        if sum(stakes) > budget + 1e-9:
            continue
        if max_per_leg is not None and max(stakes) > max_per_leg + 1e-9:
            continue
        plan = evaluate(stakes)
        if best is None or plan.worst_profit > best.worst_profit + 1e-12:
            best = plan
    return best


def _best_by_outcome(quotes: list[Quote], cfg: ArbConfig) -> dict:
    best: dict = {}
    for q in quotes:
        eff = effective_odds(q.price, cfg.commission(q.book))
        cur = best.get(q.key)
        if cur is None or eff > cur[1]:
            best[q.key] = (q, eff)
    return best


def _margin(best: dict) -> float:
    return sum(1.0 / eff for _, eff in best.values())


def book_allowed(book: str, cfg: ArbConfig) -> bool:
    if book in OFFSHORE_BOOKS and not cfg.scan.allow_offshore_books:
        return False
    if cfg.scan.include_books and book not in cfg.scan.include_books:
        return False
    return book not in cfg.scan.exclude_books


def market_groups(event: Event, market: str, cfg: ArbConfig) -> list[tuple[frozenset, list[Quote], bool]]:
    """Books grouped by identical outcome set: (outcome_set, quotes, complete)."""
    by_book: dict[str, list[Quote]] = defaultdict(list)
    for q in event.quotes:
        if q.market == market and book_allowed(q.book, cfg):
            by_book[q.book].append(q)
    groups: dict[frozenset, list[Quote]] = defaultdict(list)
    for quotes in by_book.values():
        groups[frozenset(q.key for q in quotes)].extend(quotes)

    out = []
    for keys, quotes in groups.items():
        complete = len(keys) >= 2
        # a strict subset of another book's outcome set is missing an outcome
        if any(keys < other for other in groups):
            complete = False
        # three-way football markets must carry the draw
        if market == "h2h" and event.sport.startswith("soccer") \
                and not any(name == "Draw" for name, _ in keys):
            complete = False
        out.append((keys, quotes, complete))
    return out


def scan_events(events: list[Event], cfg: ArbConfig, now: datetime,
                budget: float | None = None) -> ScanReport:
    sc = cfg.scan
    budget = sc.bankroll_per_arb_usd if budget is None else budget
    report = ScanReport(now=now, events=len(events))

    for ev in events:
        for market in sc.markets:
            if market.endswith("_lay"):
                continue                     # you cannot back a lay price
            for keys, quotes, complete in market_groups(ev, market, cfg):
                if len(keys) < 2:
                    continue                 # one price on its own is not a market
                report.markets += 1
                best_all = _best_by_outcome(quotes, cfg)
                if _margin(best_all) >= 1.0:
                    continue                 # the normal state of the world
                report.candidates += 1

                if not complete:
                    report.rejections[INCOMPLETE] += 1
                    continue

                fresh = [q for q in quotes
                         if (now - q.last_update).total_seconds() <= sc.max_quote_age_s]
                best = _best_by_outcome(fresh, cfg)
                if len(best) < len(keys) or _margin(best) >= 1.0:
                    report.rejections[STALE] += 1
                    continue

                lead = (ev.commence_time - now).total_seconds()
                if lead < sc.min_lead_time_s:
                    report.rejections[TOO_SOON] += 1
                    continue

                margin = _margin(best)
                roi = 1.0 / margin - 1.0
                if roi > sc.max_roi:
                    report.rejections[TOO_GOOD] += 1
                    continue
                if roi < sc.min_roi:
                    report.rejections[TOO_THIN] += 1
                    continue

                ordered = sorted(best.values(), key=lambda qe: qe[0].label)
                plan = plan_stakes([eff for _, eff in ordered], budget,
                                   sc.stake_round_to, sc.max_stake_per_book_usd)
                if plan is None or plan.worst_profit <= 0 \
                        or plan.worst_profit / plan.total < sc.min_roi:
                    report.rejections[ROUNDING] += 1
                    continue

                legs = [Leg(outcome=q.label, book=q.book, price=q.price,
                            effective=eff, stake=st, last_update=q.last_update)
                        for (q, eff), st in zip(ordered, plan.stakes)]
                report.opportunities.append(Opportunity(
                    event_id=ev.id, event=ev.name, sport=ev.sport, market=market,
                    commence_time=ev.commence_time, legs=legs, margin=margin,
                    total_stake=plan.total, worst_profit=plan.worst_profit,
                    best_profit=plan.best_profit,
                ))

    report.opportunities.sort(key=lambda o: o.roi, reverse=True)
    return report


def manual_arb(prices: list[float], commissions: list[float] | None, budget: float,
               round_to: float = 0.0, max_per_leg: float | None = None):
    """For odds typed in by hand: returns (margin, effective odds, plan)."""
    commissions = commissions or [0.0] * len(prices)
    if len(commissions) != len(prices):
        raise ValueError("need one commission per price")
    eff = [effective_odds(p, c) for p, c in zip(prices, commissions)]
    margin = sum(1.0 / e for e in eff)
    return margin, eff, plan_stakes(eff, budget, round_to, max_per_leg)
