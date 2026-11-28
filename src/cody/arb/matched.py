"""Matched betting: turn bookmaker promotions into cash.

Back an outcome at the bookmaker (where the free bet is), lay the same outcome
at a betting exchange. Whichever way the game goes, the two bets offset and
what is left is (most of) the value of the promotion.

    qualifying bet   lay = B * b / (l - c)          small, known loss
    free bet (SNR)   lay = F * (b - 1) / (l - c)    ~70-80% of F, locked in
    free bet (SR)    lay = F * b / (l - c)          stake returned

b = back odds, l = lay odds, c = exchange commission on net winnings.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .config import ArbConfig
from .models import Event


@dataclass(frozen=True)
class MatchedBet:
    kind: str               # qualifying | free_snr | free_sr
    back_stake: float
    back_odds: float
    lay_odds: float
    commission: float
    lay_stake: float
    liability: float        # what the exchange holds if the lay loses
    if_back_wins: float
    if_lay_wins: float

    @property
    def locked_profit(self) -> float:
        return min(self.if_back_wins, self.if_lay_wins)

    @property
    def retention(self) -> float:
        """Locked profit as a fraction of the stake / free bet."""
        return self.locked_profit / self.back_stake if self.back_stake else 0.0


def _check(back_stake: float, back_odds: float, lay_odds: float, commission: float) -> None:
    if back_stake <= 0:
        raise ValueError("stake must be positive")
    if back_odds <= 1 or lay_odds <= 1:
        raise ValueError("odds must be > 1.0")
    if not 0 <= commission < 1:
        raise ValueError("commission must be in [0, 1)")
    if lay_odds - commission <= 0:
        raise ValueError("lay odds too low for this commission")


def qualifying_bet(stake: float, back_odds: float, lay_odds: float,
                   commission: float) -> MatchedBet:
    """A normal-money bet placed to unlock an offer."""
    _check(stake, back_odds, lay_odds, commission)
    lay = stake * back_odds / (lay_odds - commission)
    liability = lay * (lay_odds - 1)
    back_wins = stake * (back_odds - 1) - liability
    lay_wins = lay * (1 - commission) - stake
    return MatchedBet("qualifying", stake, back_odds, lay_odds, commission,
                      lay, liability, back_wins, lay_wins)


def free_bet(amount: float, back_odds: float, lay_odds: float, commission: float,
             stake_returned: bool = False) -> MatchedBet:
    """Convert a free bet into locked profit."""
    _check(amount, back_odds, lay_odds, commission)
    gross = back_odds if stake_returned else back_odds - 1
    lay = amount * gross / (lay_odds - commission)
    liability = lay * (lay_odds - 1)
    back_wins = amount * gross - liability
    lay_wins = lay * (1 - commission)
    return MatchedBet("free_sr" if stake_returned else "free_snr", amount,
                      back_odds, lay_odds, commission, lay, liability,
                      back_wins, lay_wins)


@dataclass
class MatchedOption:
    event_id: str
    event: str
    sport: str
    commence_time: datetime
    outcome: str
    back_book: str
    lay_book: str
    bet: MatchedBet

    def to_dict(self) -> dict:
        b = self.bet
        return {
            "event": self.event, "sport": self.sport, "outcome": self.outcome,
            "commence_time": self.commence_time.isoformat(),
            "back_book": self.back_book, "back_odds": b.back_odds,
            "lay_book": self.lay_book, "lay_odds": b.lay_odds,
            "commission": b.commission, "kind": b.kind,
            "back_stake": round(b.back_stake, 2), "lay_stake": round(b.lay_stake, 2),
            "liability": round(b.liability, 2),
            "locked_profit": round(b.locked_profit, 2),
            "retention": round(b.retention, 4),
        }


@dataclass
class MatchedReport:
    options: list[MatchedOption] = field(default_factory=list)
    rejections: Counter = field(default_factory=Counter)


def scan_matched(events: list[Event], cfg: ArbConfig, now: datetime, amount: float,
                 kind: str = "free_snr", back_books: list[str] | None = None) -> MatchedReport:
    """Rank every (bookmaker back, exchange lay) pairing for one offer.

    kind: ``free_snr`` / ``free_sr`` maximise locked profit, ``qualifying``
    minimises the qualifying loss. ``back_books`` limits the back side to the
    bookmaker(s) actually running the promotion.
    """
    from .surebet import book_allowed

    mc, sc = cfg.matched, cfg.scan
    report = MatchedReport()
    for ev in events:
        lead = (ev.commence_time - now).total_seconds()
        backs: dict[str, list] = defaultdict(list)
        lays: dict[str, list] = defaultdict(list)
        for q in ev.quotes:
            if (now - q.last_update).total_seconds() > sc.max_quote_age_s:
                continue
            if not book_allowed(q.book, cfg):
                continue
            if q.market == "h2h" and not cfg.is_exchange(q.book):
                if back_books and q.book not in back_books:
                    continue
                if q.book in mc.exclude_back_books:
                    continue
                backs[q.outcome].append(q)
            elif q.market == "h2h_lay" and cfg.is_exchange(q.book):
                lays[q.outcome].append(q)
        if not lays:
            continue                      # no exchange covers this event
        for outcome, back_quotes in backs.items():
            if outcome not in lays:
                report.rejections["no_lay_price"] += 1
                continue
            if lead < sc.min_lead_time_s:
                report.rejections["starts_too_soon"] += 1
                continue
            for bq in back_quotes:
                if not mc.min_back_odds <= bq.price <= mc.max_back_odds:
                    report.rejections["back_odds_out_of_range"] += 1
                    continue
                for lq in lays[outcome]:
                    if lq.price / bq.price - 1 > mc.max_lay_spread:
                        report.rejections["lay_spread_too_wide"] += 1
                        continue
                    if bq.price / lq.price - 1 > sc.max_roi:
                        report.rejections["too_good_to_be_true"] += 1
                        continue
                    c = cfg.commission(lq.book)
                    if kind == "qualifying":
                        bet = qualifying_bet(amount, bq.price, lq.price, c)
                    else:
                        bet = free_bet(amount, bq.price, lq.price, c,
                                       stake_returned=(kind == "free_sr"))
                    report.options.append(MatchedOption(
                        ev.id, ev.name, ev.sport, ev.commence_time, outcome,
                        bq.book, lq.book, bet))
    report.options.sort(key=lambda o: o.bet.locked_profit, reverse=True)
    return report


# ------------------------------------------------------------------ hedging
# Where there is no exchange to lay at (most of the US), a promotion is
# converted by backing every *other* outcome at other sportsbooks instead.
# With P the payout the promoted bet returns if it wins (net of stake for a
# stake-not-returned free bet), staking P / h_j on each other outcome j makes
# every result pay P, so the locked profit is P - sum(hedges) - cash staked.


@dataclass(frozen=True)
class HedgeLeg:
    outcome: str
    book: str
    price: float
    effective: float
    stake: float


@dataclass(frozen=True)
class HedgeBet:
    kind: str
    amount: float
    back_outcome: str
    back_odds: float
    hedges: tuple[HedgeLeg, ...]
    profit_if: tuple[tuple[str, float], ...]
    note: str = ""

    @property
    def locked_profit(self) -> float:
        return min(p for _, p in self.profit_if)

    @property
    def retention(self) -> float:
        return self.locked_profit / self.amount if self.amount else 0.0

    @property
    def hedge_total(self) -> float:
        return sum(h.stake for h in self.hedges)


def hedge_bet(kind: str, amount: float, back_outcome: str, back_odds: float,
              others: list[tuple[str, str, float, float]]) -> HedgeBet:
    """others: (outcome, book, quoted price, effective price) for every other outcome."""
    if kind not in ("qualifying", "free_snr", "free_sr"):
        raise ValueError(f"unknown kind {kind}")
    if amount <= 0 or back_odds <= 1 or not others:
        raise ValueError("need a positive amount, odds > 1 and at least one hedge")
    gross = back_odds - 1 if kind == "free_snr" else back_odds
    payout = amount * gross
    cash = amount if kind == "qualifying" else 0.0
    legs = tuple(HedgeLeg(o, b, p, e, payout / e) for o, b, p, e in others)
    total = sum(l.stake for l in legs)
    profits = [(back_outcome, payout - total - cash)]
    profits += [(l.outcome, l.stake * l.effective - total - cash) for l in legs]
    return HedgeBet(kind, amount, back_outcome, back_odds, legs, tuple(profits))


@dataclass
class HedgeOption:
    event_id: str
    event: str
    sport: str
    commence_time: datetime
    back_book: str
    bet: HedgeBet

    @property
    def outcome(self) -> str:
        return self.bet.back_outcome

    def to_dict(self) -> dict:
        b = self.bet
        return {
            "event": self.event, "sport": self.sport, "kind": b.kind,
            "commence_time": self.commence_time.isoformat(),
            "back_book": self.back_book, "back_outcome": b.back_outcome,
            "back_odds": b.back_odds, "amount": b.amount,
            "hedges": [{"outcome": h.outcome, "book": h.book, "price": h.price,
                        "stake": round(h.stake, 2)} for h in b.hedges],
            "locked_profit": round(b.locked_profit, 2),
            "retention": round(b.retention, 4),
        }


def scan_hedges(events: list[Event], cfg: ArbConfig, now: datetime, amount: float,
                kind: str = "free_snr", back_books: list[str] | None = None) -> MatchedReport:
    """Rank ways to convert a promotion by hedging at other sportsbooks."""
    from .odds import effective_odds
    from .surebet import market_groups

    mc, sc = cfg.matched, cfg.scan
    report = MatchedReport()
    for ev in events:
        if (ev.commence_time - now).total_seconds() < sc.min_lead_time_s:
            report.rejections["starts_too_soon"] += 1
            continue
        for keys, quotes, complete in market_groups(ev, "h2h", cfg):
            if len(keys) < 2:
                continue
            if not complete:
                report.rejections["incomplete_market"] += 1
                continue
            fresh = [q for q in quotes
                     if (now - q.last_update).total_seconds() <= sc.max_quote_age_s]
            for bq in fresh:
                if cfg.is_exchange(bq.book) or bq.book in mc.exclude_back_books:
                    continue
                if back_books and bq.book not in back_books:
                    continue
                if not mc.min_back_odds <= bq.price <= mc.max_back_odds:
                    report.rejections["back_odds_out_of_range"] += 1
                    continue
                others = []
                for key in sorted(keys - {bq.key}, key=str):
                    cands = [(q, effective_odds(q.price, cfg.commission(q.book)))
                             for q in fresh if q.key == key and q.book != bq.book]
                    if not cands:
                        break
                    q, eff = max(cands, key=lambda c: c[1])
                    others.append((q.label, q.book, q.price, eff))
                else:
                    # the backed price plus its hedges must not itself be an
                    # implausible arb: that is a mispriced line about to be voided
                    margin = 1 / bq.price + sum(1 / e for *_, e in others)
                    if 1 / margin - 1 > sc.max_roi:
                        report.rejections["too_good_to_be_true"] += 1
                        continue
                    bet = hedge_bet(kind, amount, bq.label, bq.price, others)
                    report.options.append(HedgeOption(
                        ev.id, ev.name, ev.sport, ev.commence_time, bq.book, bet))
                    continue
                report.rejections["no_hedge_price"] += 1
    report.options.sort(key=lambda o: o.bet.locked_profit, reverse=True)
    return report
