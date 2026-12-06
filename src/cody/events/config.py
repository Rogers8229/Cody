"""Event desk configuration: delistings + liquidation cascades.

Same rule as the rest of Cody: unknown keys are rejected and every limit is
validated on load. Week 1 is alerts only; `mode` cannot be anything else yet.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from ..config import ConfigError, _require

ALLOWED_MODES = ("alerts",)  # "paper" arrives in week 3, "live" never by default
KNOWN_EXCHANGES = ("binance", "upbit", "bithumb", "hyperliquid")


@dataclass
class DeskConfig:
    name: str = "Cody Event Desk"
    mode: str = "alerts"
    timezone: str = "UTC"
    alert_hours_utc: list = field(default_factory=lambda: [0, 24])
    venue: str = "hyperliquid"
    max_leverage: float = 1.0
    paper_capital_usd: float = 1000.0
    max_daily_loss_pct: float = 0.02
    data_dir: str = "data/events"

    def validate(self) -> None:
        _require(self.mode in ALLOWED_MODES,
                 f"desk.mode must be one of {ALLOWED_MODES} in week 1")
        _require(self.venue == "hyperliquid", "desk.venue: hyperliquid only")
        _require(1.0 <= self.max_leverage <= 2.0, "max_leverage in [1, 2]")
        _require(0 < self.max_daily_loss_pct <= 0.05,
                 "max_daily_loss_pct in (0, 5%]")
        h = self.alert_hours_utc
        _require(isinstance(h, list) and len(h) == 2
                 and 0 <= h[0] < h[1] <= 24, "alert_hours_utc = [start, end]")


@dataclass
class DelistingConfig:
    enabled: bool = True
    exchanges: list = field(default_factory=lambda: list(KNOWN_EXCHANGES))
    poll_minutes: float = 5.0
    alert_sla_minutes: float = 15.0
    risk_per_event_pct: float = 0.005
    max_open: int = 3
    stop_pct: float = 0.50
    max_hold_days: int = 14

    def validate(self) -> None:
        bad = set(self.exchanges) - set(KNOWN_EXCHANGES)
        _require(not bad, f"unknown exchanges: {sorted(bad)}")
        _require(0 < self.poll_minutes <= self.alert_sla_minutes,
                 "poll_minutes must be <= alert_sla_minutes")
        _require(0 < self.risk_per_event_pct <= 0.01, "risk_per_event <= 1%")
        _require(1 <= self.max_open <= 5, "max_open in [1, 5]")
        _require(0 < self.stop_pct <= 1.0, "stop_pct in (0, 100%]")


@dataclass
class CascadeConfig:
    enabled: bool = True
    # Binance USD-M symbol -> Hyperliquid perp name. Liquidations and candles
    # come from Binance (public stream); trades would go to Hyperliquid.
    coins: dict = field(default_factory=lambda: {
        "DOGEUSDT": "DOGE",
        "1000PEPEUSDT": "kPEPE",
        "WIFUSDT": "WIF",
        "1000BONKUSDT": "kBONK",
        "POPCATUSDT": "POPCAT",
        "FARTCOINUSDT": "FARTCOIN",
        "TRUMPUSDT": "TRUMP",
    })
    min_cluster_usd: float = 100_000.0
    cluster_quiet_s: float = 60.0
    pre_move_min: float = 0.02
    lookback_min: int = 60
    trend_gate: str = "btc_sma30"
    risk_per_trade_pct: float = 0.005
    max_open: int = 2

    def validate(self) -> None:
        _require(isinstance(self.coins, dict) and 1 <= len(self.coins) <= 7,
                 "cascade.coins: 1..7 symbols")
        _require(self.min_cluster_usd > 0, "min_cluster_usd > 0")
        _require(5 <= self.cluster_quiet_s <= 600, "cluster_quiet_s in [5,600]")
        _require(0 < self.pre_move_min < 0.5, "pre_move_min in (0, 0.5)")
        _require(5 <= self.lookback_min <= 240, "lookback_min in [5, 240]")
        _require(self.trend_gate in ("btc_sma30", "off"), "trend_gate")
        _require(0 < self.risk_per_trade_pct <= 0.01, "risk_per_trade <= 1%")
        _require(1 <= self.max_open <= 5, "max_open in [1, 5]")


@dataclass
class EventDeskConfig:
    desk: DeskConfig = field(default_factory=DeskConfig)
    delisting: DelistingConfig = field(default_factory=DelistingConfig)
    cascade: CascadeConfig = field(default_factory=CascadeConfig)

    def validate(self) -> None:
        self.desk.validate()
        self.delisting.validate()
        self.cascade.validate()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EventDeskConfig":
        cfg = cls()
        unknown_sections = set(data) - {f.name for f in fields(cls)}
        if unknown_sections:
            raise ConfigError(f"unknown sections: {sorted(unknown_sections)}")
        for section in fields(cls):
            payload = data.get(section.name) or {}
            if not isinstance(payload, dict):
                raise ConfigError(f"section {section.name} must be a mapping")
            sub = getattr(cfg, section.name)
            unknown = set(payload) - {f.name for f in fields(sub)}
            if unknown:
                raise ConfigError(
                    f"unknown keys in {section.name}: {sorted(unknown)}")
            for k, v in payload.items():
                setattr(sub, k, v)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | Path) -> "EventDeskConfig":
        import yaml

        p = Path(path)
        if not p.exists():
            raise ConfigError(f"config not found: {p}")
        return cls.from_dict(yaml.safe_load(p.read_text()) or {})
