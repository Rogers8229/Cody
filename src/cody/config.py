"""Typed configuration with hard validation.

A risk limit that can be silently set to something insane is not a limit. Every
field is validated on load; a bad config fails before a single order is sent.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    pass


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


@dataclass
class RiskConfig:
    # --- sizing: fixed fraction of the CURRENT book, never the last trade ---
    risk_per_trade_pct: float = 0.02
    max_position_pct: float = 0.05
    max_gross_exposure_pct: float = 0.60
    max_liquidity_frac: float = 0.01  # never take >1% of pool liquidity

    # --- contract gates: reject the order, do not merely lower the score ---
    max_top10_holder_pct: float = 0.25
    min_liquidity_usd: float = 25_000.0
    require_mint_authority_revoked: bool = True
    require_lp_locked: bool = True
    reject_honeypot: bool = True
    max_token_age_s: float = 3600.0

    # --- data integrity ---
    max_feed_lag_s: float = 5.0

    # --- spy ---
    max_chase_pct: float = 0.15
    max_allocation_per_wallet_pct: float = 0.10
    wallet_demote_after_losses: int = 3

    # --- exits ---
    stop_loss_pct: float = 0.25
    take_profit_pct: float = 0.60
    trailing_stop_pct: float = 0.20
    max_hold_s: float = 3600.0

    # --- engineering safety factor (never run at rated limit) ---
    safety_factor: float = 2.0

    # --- circuit breakers ---
    consecutive_loss_limit: int = 3
    consecutive_loss_cooldown_s: float = 900.0
    drawdown_halt_pct: float = 0.20
    daily_loss_halt_pct: float = 0.10
    liquidity_drop_pct: float = 0.40
    liquidity_drop_window_s: float = 120.0

    def validate(self) -> None:
        pct_fields = [
            "risk_per_trade_pct", "max_position_pct", "max_gross_exposure_pct",
            "max_liquidity_frac", "max_top10_holder_pct", "max_chase_pct",
            "max_allocation_per_wallet_pct", "stop_loss_pct", "take_profit_pct",
            "trailing_stop_pct", "drawdown_halt_pct", "daily_loss_halt_pct",
            "liquidity_drop_pct",
        ]
        for name in pct_fields:
            v = getattr(self, name)
            _require(0 < v <= 1.0, f"{name} must be in (0, 1], got {v}")
        _require(self.safety_factor >= 1.0, "safety_factor must be >= 1.0")
        _require(self.risk_per_trade_pct <= self.max_position_pct,
                 "risk_per_trade_pct cannot exceed max_position_pct")
        _require(self.max_gross_exposure_pct <= 1.0,
                 "max_gross_exposure_pct must be <= 1.0")
        _require(self.consecutive_loss_limit >= 1, "consecutive_loss_limit >= 1")
        _require(self.max_feed_lag_s > 0, "max_feed_lag_s must be > 0")


@dataclass
class GamblerConfig:
    enabled: bool = True
    capital_pct: float = 0.40
    launch_window_s: float = 1800.0
    min_score: float = 0.55
    min_buy_pressure: float = 0.55
    min_volume_surge: float = 1.5
    min_change_5m: float = 0.03


@dataclass
class HouseConfig:
    enabled: bool = True
    capital_pct: float = 0.20
    fee_rate: float = 0.02  # 2% of volume
    deploy_cost_usd: float = 1.5
    seed_liquidity_usd: float = 200.0
    gas_cost_usd: float = 0.75
    expected_volume_per_token_usd: float = 18_000.0
    max_launches_per_day: int = 6
    max_open_launches: int = 6  # concurrency cap on seed float
    min_fee_cover_ratio: float = 2.0  # legacy; fee-cover uses risk.safety_factor
    min_edge_multiple: float = 1.15  # fees must clear expected seed loss x this
    launch_cooldown_s: float = 1800.0
    fee_horizon_s: float = 86_400.0
    min_market_volume_5m_usd: float = 5_000.0
    # realistic launch outcomes: most die, a few carry the desk.
    # seed loss is drawn from the same dead/live split as volume so the two are
    # internally consistent; the economics derive E[loss] from these bounds.
    dead_launch_prob: float = 0.40
    dead_volume_frac: float = 0.03
    live_volume_median_frac: float = 0.50
    live_volume_sigma: float = 0.9
    volume_cap_mult: float = 8.0
    dead_seed_loss_lo: float = 0.20
    dead_seed_loss_hi: float = 0.50
    live_seed_loss_lo: float = 0.00
    live_seed_loss_hi: float = 0.08
    # hard stop when fees fall below cost over a rolling window
    fee_stop_window: int = 8
    fee_stop_cooldown_s: float = 21_600.0


@dataclass
class SpyConfig:
    enabled: bool = True
    capital_pct: float = 0.40
    min_wallet_score: float = 0.35
    top_n_wallets: int = 5
    copy_latency_s: float = 12.0
    mirror_exits: bool = True


@dataclass
class ExecutionConfig:
    taker_fee_bps: float = 50.0
    base_slippage_bps: float = 40.0
    impact_coeff: float = 2.0  # extra bps per 1% of pool taken
    latency_s: float = 1.0


@dataclass
class BacktestConfig:
    start_equity_usd: float = 10_000.0
    days: int = 30
    step_s: float = 60.0
    seed: int = 7
    tokens_per_day: float = 12.0
    output_dir: str = "outputs"


@dataclass
class LiveConfig:
    rpc_url: str = ""
    wallet_private_key_env: str = "CODY_WALLET_KEY"
    max_order_usd: float = 250.0
    dry_run: bool = True
    require_confirm: bool = True


@dataclass
class NightConfig:
    """The overnight paper bot from the Block0 article. See README "Night desk"."""

    # --- the night ---
    start_balance_usd: float = 50.0
    until: str = "07:00"            # local wake-up time; everything is sold by then
    stop_entries_min_before: float = 30.0
    poll_s: float = 20.0            # how often open positions are re-priced
    scan_s: float = 60.0            # how often new coins are looked for
    deep_checks_per_scan: int = 4   # Bear checks cost API calls: cap them
    watch_hours: float = 6.0        # forget a coin that did nothing for this long

    # --- rule 1, scanner: follow tracked wallets (empty list = momentum scan) ---
    tracked_wallets: list = field(default_factory=list)
    require_tracked_wallet: bool = False

    # --- rule 2, volume, and the Bull's other conditions ---
    min_volume_spike: float = 2.0   # last 1-minute volume vs the average minute
    volume_lookback_min: int = 30
    candle_settle_s: float = 90.0   # candles arrive late; use minutes this old
    min_buy_share: float = 0.55     # share of 5-minute trades that are buys
    min_change_m5: float = 0.0      # price must be rising over 5 minutes
    min_age_min: float = 10.0       # never trade the first blocks
    max_age_h: float = 48.0
    min_market_cap_usd: float = 20_000.0
    max_market_cap_usd: float = 5_000_000.0
    min_volume_h1_usd: float = 10_000.0

    # --- rule 3 and the Bear's nine layers ---
    min_liquidity_usd: float = 8_000.0
    max_top10_pct: float = 0.35     # top 10 wallets, pools excluded
    max_single_holder_pct: float = 0.10
    min_holders: int = 100
    max_creator_pct: float = 0.05
    max_insiders: int = 0
    min_sells_h1: int = 10          # people must be able to sell
    max_linked_launches_24h: int = 2  # a third linked launch in a day = decoys
    block0_slots: int = 3           # the creation block and the next 3
    block0_max_linked_pct: float = 0.10  # the article's [X]: set it yourself
    block0_max_early_held_pct: float = 0.20
    block0_max_wallets_per_tx: int = 1
    block0_cluster_min: int = 3     # one funder behind 3+ early buyers
    block0_fresh_max_txs: int = 40
    block0_max_wallets_checked: int = 25
    block0_max_pages: int = 25      # x1000 signatures searched for block 0
    block0_max_early_txs: int = 200
    unverified_fails: bool = True   # "if it can't be checked, FAIL"

    # --- rule 4, the Judge's sizing ---
    size_min_pct: float = 0.40
    size_max_pct: float = 0.60
    max_open_positions: int = 2
    min_order_usd: float = 5.0
    fill_on_next_poll: bool = True  # a real order lands seconds later, not now
    max_fill_chase_pct: float = 0.15  # cancel if price ran this far first
    paranoid_from: str = "2026-12-04"  # Block0 fee start date
    paranoid_days: float = 14.0
    paranoid_cap_mult: float = 0.5

    # --- rules 6 and 7, exits ---
    stop_loss_pct: float = 0.12
    take_profit_mult: float = 2.0
    take_profit_sell_frac: float = 0.5
    trail_pct: float = 0.25
    max_hold_min: float = 240.0
    rug_liquidity_drop_pct: float = 0.5

    # --- night-level breakers ---
    max_trades: int = 12
    max_night_drawdown_pct: float = 0.40
    loss_streak_pause: int = 3
    loss_streak_pause_min: float = 30.0

    # --- costs of a trade ---
    fee_pct: float = 0.01           # per side; FOMO says 0.5%, pump.fun ~1%
    network_fee_usd: float = 0.02
    base_slippage_pct: float = 0.01
    impact_coeff: float = 1.0       # extra slippage per 1.0 of pool taken
    unknown_liquidity_slippage_pct: float = 0.03

    # --- plumbing ---
    rpc_url: str = "https://api.mainnet-beta.solana.com"
    output_dir: str = "outputs/night"

    def validate(self) -> None:
        for name in ("min_buy_share", "max_top10_pct", "max_single_holder_pct",
                     "max_creator_pct", "block0_max_linked_pct",
                     "block0_max_early_held_pct", "size_min_pct",
                     "size_max_pct", "paranoid_cap_mult", "stop_loss_pct",
                     "take_profit_sell_frac", "trail_pct",
                     "rug_liquidity_drop_pct", "max_night_drawdown_pct",
                     "max_fill_chase_pct"):
            v = getattr(self, name)
            _require(0 < v <= 1.0, f"night.{name} must be in (0, 1], got {v}")
        _require(self.start_balance_usd > 0, "night.start_balance_usd must be > 0")
        _require(self.size_min_pct <= self.size_max_pct,
                 "night.size_min_pct cannot exceed size_max_pct")
        _require(self.take_profit_mult > 1.0, "night.take_profit_mult must be > 1")
        _require(self.min_volume_spike >= 1.0, "night.min_volume_spike >= 1")
        _require(self.block0_slots >= 0, "night.block0_slots >= 0")
        _require(self.block0_max_wallets_per_tx >= 1,
                 "night.block0_max_wallets_per_tx >= 1")
        _require(self.max_open_positions >= 1, "night.max_open_positions >= 1")
        _require(self.poll_s > 0 and self.scan_s > 0, "night poll/scan must be > 0")
        _require(0 <= self.fee_pct < 0.2, "night.fee_pct must be in [0, 0.2)")
        _require(isinstance(self.tracked_wallets, list),
                 "night.tracked_wallets must be a list")
        _require(not (self.require_tracked_wallet and not self.tracked_wallets),
                 "night.require_tracked_wallet needs night.tracked_wallets")
        try:
            hh, mm = (int(x) for x in str(self.until).split(":"))
            _require(0 <= hh < 24 and 0 <= mm < 60, "bad time")
        except (ValueError, ConfigError):
            raise ConfigError(f"night.until must look like 07:00, got {self.until!r}")
        try:
            from datetime import date
            date.fromisoformat(str(self.paranoid_from))
        except ValueError:
            raise ConfigError("night.paranoid_from must be a date like 2026-12-04")


@dataclass
class Config:
    risk: RiskConfig = field(default_factory=RiskConfig)
    gambler: GamblerConfig = field(default_factory=GamblerConfig)
    house: HouseConfig = field(default_factory=HouseConfig)
    spy: SpyConfig = field(default_factory=SpyConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    night: NightConfig = field(default_factory=NightConfig)

    def validate(self) -> None:
        self.risk.validate()
        self.night.validate()
        total = 0.0
        for s in (self.gambler, self.house, self.spy):
            if s.enabled:
                _require(0 < s.capital_pct <= 1.0, "capital_pct must be in (0,1]")
                total += s.capital_pct
        _require(total <= 1.0 + 1e-9,
                 f"enabled strategy capital_pct sums to {total:.2f} > 1.0")
        _require(self.execution.taker_fee_bps >= 0, "taker_fee_bps >= 0")
        _require(self.backtest.start_equity_usd > 0, "start_equity_usd > 0")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        cfg = cls()
        for section in fields(cls):
            if section.name not in data:
                continue
            sub = getattr(cfg, section.name)
            payload = data[section.name] or {}
            if not isinstance(payload, dict):
                raise ConfigError(f"section {section.name} must be a mapping")
            valid = {f.name for f in fields(sub)}
            unknown = set(payload) - valid
            if unknown:
                raise ConfigError(
                    f"unknown keys in {section.name}: {sorted(unknown)}")
            for k, v in payload.items():
                setattr(sub, k, v)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | Path) -> "Config":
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
