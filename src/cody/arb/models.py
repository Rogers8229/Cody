"""Plain data for the arbitrage engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Quote:
    """One bookmaker's price on one outcome."""
    book: str
    market: str            # h2h, spreads, totals, h2h_lay, ...
    outcome: str           # "Boston Celtics", "Draw", "Over"
    price: float           # decimal odds
    last_update: datetime
    point: float | None = None   # handicap / total line, if any

    @property
    def key(self) -> tuple[str, float | None]:
        return (self.outcome, self.point)

    @property
    def label(self) -> str:
        if self.point is None:
            return self.outcome
        return f"{self.outcome} {self.point:+g}" if self.market == "spreads" \
            else f"{self.outcome} {self.point:g}"


@dataclass
class Event:
    id: str
    sport: str
    commence_time: datetime
    home: str
    away: str
    quotes: list[Quote] = field(default_factory=list)

    @property
    def name(self) -> str:
        return f"{self.away} @ {self.home}"


@dataclass(frozen=True)
class Leg:
    outcome: str
    book: str
    price: float           # quoted decimal odds
    effective: float       # after commission
    stake: float
    last_update: datetime
    note: str = ""         # exact instruction where "stake at odds" is not enough

    @property
    def payout(self) -> float:
        return self.stake * self.effective


@dataclass
class Opportunity:
    event_id: str
    event: str
    sport: str
    market: str
    commence_time: datetime
    legs: list[Leg]
    margin: float              # sum of 1/effective odds; < 1 is an arb
    total_stake: float
    worst_profit: float        # after stake rounding, whichever outcome wins
    best_profit: float
    extra_outcomes: dict[str, float] = field(default_factory=dict)  # e.g. a tie

    @property
    def roi(self) -> float:
        return self.worst_profit / self.total_stake if self.total_stake else 0.0

    @property
    def theoretical_roi(self) -> float:
        return 1.0 / self.margin - 1.0

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "event": self.event,
            "sport": self.sport,
            "market": self.market,
            "commence_time": self.commence_time.isoformat(),
            "margin": round(self.margin, 6),
            "theoretical_roi": round(self.theoretical_roi, 6),
            "total_stake": round(self.total_stake, 2),
            "worst_profit": round(self.worst_profit, 2),
            "best_profit": round(self.best_profit, 2),
            "roi": round(self.roi, 6),
            "legs": [
                {"outcome": l.outcome, "book": l.book, "price": l.price,
                 "effective": round(l.effective, 6), "stake": round(l.stake, 2),
                 "payout": round(l.payout, 2), "note": l.note,
                 "last_update": l.last_update.isoformat()}
                for l in self.legs
            ],
            "extra_outcomes": {k: round(v, 2) for k, v in self.extra_outcomes.items()},
        }
