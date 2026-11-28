"""Typed, strictly validated config for the arbitrage engine.

Same rule as the trading desk: unknown keys are rejected and every limit is
range-checked, so a typo cannot silently disable a gate.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from ..config import ConfigError, _require

# Feed keys for sportsbooks that are not licensed in any US state. They are off
# by default: no consumer protection, and no recourse if a payout is refused.
OFFSHORE_BOOKS = frozenset({
    "bovada", "mybookieag", "betonlineag", "betus", "lowvig",
    "betanysports", "everygame", "gtbets",
})


@dataclass
class ScanConfig:
    markets: list[str] = field(default_factory=lambda: ["h2h", "spreads", "totals"])
    bankroll_per_arb_usd: float = 500.0
    stake_round_to: float = 1.0          # whole-dollar stakes look like a human
    max_stake_per_book_usd: float = 400.0
    min_roi: float = 0.005               # below this the account heat is not worth it
    max_roi: float = 0.08                # above this, assume a bad line or palpable error
    max_quote_age_s: float = 180.0
    min_lead_time_s: float = 900.0       # time to get every leg on before kickoff
    include_books: list[str] = field(default_factory=list)   # empty = all
    exclude_books: list[str] = field(default_factory=list)
    allow_offshore_books: bool = False   # see OFFSHORE_BOOKS

    def validate(self) -> None:
        _require(self.markets, "scan.markets must not be empty")
        _require(self.bankroll_per_arb_usd > 0, "scan.bankroll_per_arb_usd > 0")
        _require(self.stake_round_to >= 0, "scan.stake_round_to >= 0")
        _require(self.max_stake_per_book_usd > 0, "scan.max_stake_per_book_usd > 0")
        _require(0 <= self.min_roi < self.max_roi <= 1.0,
                 "need 0 <= scan.min_roi < scan.max_roi <= 1")
        _require(self.max_quote_age_s > 0, "scan.max_quote_age_s > 0")
        _require(self.min_lead_time_s >= 0, "scan.min_lead_time_s >= 0")


@dataclass
class MatchedConfig:
    min_back_odds: float = 1.5           # most offers set a minimum
    max_back_odds: float = 12.0          # long odds need huge lay liability
    max_lay_spread: float = 0.15         # lay must be within 15% of back
    exclude_back_books: list[str] = field(default_factory=list)

    def validate(self) -> None:
        _require(1.0 < self.min_back_odds < self.max_back_odds,
                 "need 1 < matched.min_back_odds < matched.max_back_odds")
        _require(0 < self.max_lay_spread <= 1.0, "matched.max_lay_spread in (0, 1]")


@dataclass
class FeedConfig:
    api_key_env: str = "ODDS_API_KEY"
    base_url: str = "https://api.the-odds-api.com/v4"
    regions: list[str] = field(default_factory=lambda: ["us"])
    sports: list[str] = field(default_factory=lambda: ["upcoming"])
    timeout_s: float = 20.0

    def validate(self) -> None:
        _require(self.regions, "feed.regions must not be empty")
        _require(self.sports, "feed.sports must not be empty")
        _require(self.base_url.startswith("https://"), "feed.base_url must be https")


@dataclass
class KalshiConfig:
    base_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    fee_rate: float = 0.07               # taker fee coefficient
    # sportsbook sport key -> Kalshi game-winner series
    series: dict[str, str] = field(default_factory=lambda: {
        "basketball_nba": "KXNBAGAME",
        "americanfootball_nfl": "KXNFLGAME",
        "icehockey_nhl": "KXNHLGAME",
        "americanfootball_ncaaf": "KXNCAAFGAME",
        "basketball_ncaab": "KXNCAAMBGAME",
        "baseball_mlb": "KXMLBGAME",
    })
    tie_sports: list[str] = field(default_factory=lambda: ["americanfootball_nfl"])
    max_day_diff: int = 1                # Kalshi ticker date vs the book's US date
    max_prob_gap: float = 0.15           # ...and roughly on who is favoured
    timeout_s: float = 20.0

    def validate(self) -> None:
        _require(self.base_url.startswith("https://"), "kalshi.base_url must be https")
        _require(0 < self.fee_rate < 0.5, "kalshi.fee_rate must be in (0, 0.5)")
        _require(bool(self.series), "kalshi.series must not be empty")
        _require(0 < self.max_prob_gap <= 0.5, "kalshi.max_prob_gap in (0, 0.5]")
        _require(0 <= self.max_day_diff <= 2, "kalshi.max_day_diff in [0, 2]")


@dataclass
class LedgerConfig:
    path: str = "ledger/arbs.jsonl"

    def validate(self) -> None:
        _require(bool(self.path), "ledger.path must be set")


@dataclass
class ArbConfig:
    scan: ScanConfig = field(default_factory=ScanConfig)
    matched: MatchedConfig = field(default_factory=MatchedConfig)
    feed: FeedConfig = field(default_factory=FeedConfig)
    ledger: LedgerConfig = field(default_factory=LedgerConfig)
    kalshi: KalshiConfig = field(default_factory=KalshiConfig)
    # book key -> commission on net winnings. Any book listed here is treated
    # as a betting exchange (it can be laid, and its back prices are netted).
    exchanges: dict[str, float] = field(default_factory=lambda: {
        "betfair_ex_uk": 0.05, "betfair_ex_eu": 0.05, "betfair_ex_au": 0.05,
        "matchbook": 0.02, "smarkets": 0.02,
    })

    def validate(self) -> None:
        self.scan.validate()
        self.matched.validate()
        self.feed.validate()
        self.ledger.validate()
        self.kalshi.validate()
        for book, c in self.exchanges.items():
            _require(0 <= c < 1, f"exchanges.{book} commission must be in [0, 1)")

    def commission(self, book: str) -> float:
        return self.exchanges.get(book, 0.0)

    def is_exchange(self, book: str) -> bool:
        return book in self.exchanges

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArbConfig":
        cfg = cls()
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise ConfigError(f"unknown arb config sections: {sorted(unknown)}")
        for section in fields(cls):
            if section.name not in data:
                continue
            payload = data[section.name] or {}
            if not isinstance(payload, dict):
                raise ConfigError(f"section {section.name} must be a mapping")
            if section.name == "exchanges":
                cfg.exchanges = {str(k): float(v) for k, v in payload.items()}
                continue
            sub = getattr(cfg, section.name)
            valid = {f.name for f in fields(sub)}
            bad = set(payload) - valid
            if bad:
                raise ConfigError(f"unknown keys in {section.name}: {sorted(bad)}")
            for k, v in payload.items():
                setattr(sub, k, v)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | Path) -> "ArbConfig":
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"arb config not found: {p}")
        text = p.read_text()
        if p.suffix in (".yaml", ".yml"):
            import yaml
            data = yaml.safe_load(text) or {}
        elif p.suffix == ".json":
            data = json.loads(text)
        else:
            raise ConfigError(f"unsupported config type: {p.suffix}")
        return cls.from_dict(data)
