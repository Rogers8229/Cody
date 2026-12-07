"""The Karate bot's settings: one flat YAML file, validated on load.

A grid step that cannot pay the exchange's fees is not a strategy, it is a slow
leak, so the config refuses one before any order is sent. API keys never live
in this file: they come from environment variables, and only in live mode.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from ..config import ConfigError, _require

# ccxt constructor options that would carry credentials
_CREDENTIAL_KEYS = {"apikey", "secret", "password", "privatekey", "uid",
                    "token", "walletaddress", "login", "twofa"}


@dataclass
class KarateConfig:
    # --- market ---
    exchange: str = "binance"        # any ccxt exchange id
    symbol: str = "SOL/USDT"
    timeframe: str = "1m"
    atr_period: int = 14             # candles of volatility history

    # --- capital: a hard budget, not "whatever is in the account" ---
    capital: float = 100.0           # in the quote currency
    order_pct: float = 0.10          # each grid buy is this share of capital
    max_position_pct: float = 0.50   # share of capital in coin, at cost
    buy_levels: int = 5              # buys laddered under the price

    # --- spacing: volatility sets it, fees floor it ---
    atr_multiplier: float = 2.0      # step = ATR% x this ...
    min_step_pct: float = 0.001      # ... never tighter than this,
    max_step_pct: float = 0.005      # ... never wider than this,
    fee_pct: float = 0.001           # exchange fee per fill ...
    min_edge_pct: float = 0.001      # ... never tighter than 2 fees + this.

    # --- risk ---
    stop_loss_pct: float = 0.02      # sell a lot this far under its entry
    stop_cooldown_s: float = 900.0   # no new buys for this long after a stop
    max_drawdown_pct: float = 0.10   # cancel all, sell all, stop
    max_consecutive_errors: int = 20

    # --- session ---
    duration_h: float = 12.0
    poll_s: float = 5.0
    status_every_s: float = 60.0
    flatten_on_exit: bool = True     # sell remaining lots when a session ends
    post_only: bool = True           # grid buys must rest on the book (maker)

    # --- paper trading and backtest fills ---
    paper_spread_pct: float = 0.0002
    paper_slippage_pct: float = 0.0005

    # --- live: real orders only when every one of these agrees ---
    dry_run: bool = True
    testnet: bool = False
    api_key_env: str = "KARATE_API_KEY"
    api_secret_env: str = "KARATE_API_SECRET"
    client_order_prefix: str = "karate"
    ccxt_options: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @property
    def base(self) -> str:
        return self.symbol.split("/")[0]

    @property
    def quote(self) -> str:
        return self.symbol.split("/")[1]

    @property
    def order_size(self) -> float:
        """Quote currency spent by one grid buy."""
        return self.capital * self.order_pct

    @property
    def step_floor(self) -> float:
        """The thinnest step allowed: two fees plus the minimum edge."""
        return max(self.min_step_pct, 2 * self.fee_pct + self.min_edge_pct)

    def validate(self) -> None:
        _require(isinstance(self.exchange, str) and self.exchange.isidentifier(),
                 f"exchange must be a ccxt id like 'binance', got {self.exchange!r}")
        _require(isinstance(self.symbol, str)
                 and re.fullmatch(r"[A-Z0-9]+/[A-Z0-9]+", self.symbol) is not None,
                 f"symbol must look like SOL/USDT, got {self.symbol!r}")
        _require(isinstance(self.timeframe, str)
                 and re.fullmatch(r"[1-9][0-9]*[smhd]", self.timeframe) is not None,
                 f"timeframe must look like 1m or 5m, got {self.timeframe!r}")
        _require(isinstance(self.atr_period, int) and self.atr_period >= 2,
                 "atr_period must be an integer >= 2")
        _require(self.capital > 0, "capital must be > 0")
        for name in ("order_pct", "max_position_pct", "stop_loss_pct",
                     "max_drawdown_pct"):
            v = getattr(self, name)
            _require(0 < v <= 1.0, f"{name} must be in (0, 1], got {v}")
        _require(self.order_pct <= self.max_position_pct,
                 "order_pct cannot exceed max_position_pct: not even one "
                 "grid buy would fit under the position cap")
        _require(isinstance(self.buy_levels, int) and 1 <= self.buy_levels <= 50,
                 "buy_levels must be an integer from 1 to 50")
        _require(self.atr_multiplier > 0, "atr_multiplier must be > 0")
        _require(0 < self.min_step_pct <= self.max_step_pct < 0.10,
                 "need 0 < min_step_pct <= max_step_pct < 10%")
        _require(0 <= self.fee_pct < 0.01, "fee_pct must be in [0, 1%)")
        _require(self.min_edge_pct >= 0, "min_edge_pct must be >= 0")
        _require(self.step_floor <= self.max_step_pct,
                 f"max_step_pct {self.max_step_pct:.2%} cannot pay two fees "
                 f"({2 * self.fee_pct:.2%}) plus min_edge_pct "
                 f"({self.min_edge_pct:.2%}): every round trip would lose "
                 f"money. Raise max_step_pct to at least {self.step_floor:.2%}"
                 f" or trade where fees are lower.")
        _require(self.stop_loss_pct >= 2 * self.max_step_pct,
                 f"stop_loss_pct {self.stop_loss_pct:.2%} sits inside two grid "
                 f"steps ({2 * self.max_step_pct:.2%}): ordinary grid noise "
                 f"would trip it")
        _require(self.stop_cooldown_s >= 0, "stop_cooldown_s must be >= 0")
        _require(isinstance(self.max_consecutive_errors, int)
                 and self.max_consecutive_errors >= 1,
                 "max_consecutive_errors must be an integer >= 1")
        _require(self.duration_h > 0, "duration_h must be > 0")
        _require(self.poll_s >= 1, "poll_s must be >= 1 second (rate limits)")
        _require(self.status_every_s > 0, "status_every_s must be > 0")
        _require(0 <= self.paper_spread_pct < 0.01
                 and 0 <= self.paper_slippage_pct < 0.01,
                 "paper_spread_pct and paper_slippage_pct must be in [0, 1%)")
        for name in ("flatten_on_exit", "post_only", "dry_run", "testnet"):
            _require(isinstance(getattr(self, name), bool),
                     f"{name} must be true or false")
        for name in ("api_key_env", "api_secret_env"):
            v = getattr(self, name)
            _require(isinstance(v, str)
                     and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v) is not None,
                     f"{name} must name an environment variable, not hold a key")
        _require(isinstance(self.client_order_prefix, str)
                 and re.fullmatch(r"[a-z0-9]{1,6}",
                                  self.client_order_prefix) is not None,
                 "client_order_prefix must be 1-6 lowercase letters or digits "
                 "(exchanges cap the length of client order ids)")
        _require(isinstance(self.ccxt_options, dict),
                 "ccxt_options must be a mapping")
        leaked = sorted(k for k in self.ccxt_options
                        if str(k).lower().replace("_", "") in _CREDENTIAL_KEYS)
        _require(not leaked,
                 f"ccxt_options must not hold credentials {leaked}: keys come "
                 f"from the {self.api_key_env} / {self.api_secret_env} "
                 f"environment variables")

    # ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "KarateConfig":
        data = data or {}
        if not isinstance(data, dict):
            raise ConfigError("the karate config must be a mapping")
        valid = {f.name for f in fields(cls)}
        unknown = set(data) - valid
        if unknown:
            raise ConfigError(f"unknown keys in karate config: {sorted(unknown)}")
        cfg = cls(**data)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | Path) -> "KarateConfig":
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"config not found: {p}")
        text = p.read_text()
        if p.suffix in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError as exc:  # pragma: no cover
                raise ConfigError("PyYAML required for YAML configs") from exc
            data = yaml.safe_load(text) or {}
        elif p.suffix == ".json":
            data = json.loads(text)
        else:
            raise ConfigError(f"unsupported config type: {p.suffix}")
        return cls.from_dict(data)
