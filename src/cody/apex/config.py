"""APEX-MICRO configuration: typed, validated, unknown keys rejected."""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


class ApexConfigError(ValueError):
    pass


@dataclass
class Tier:
    name: str
    min_win_probability: float
    max_rug_risk: float
    pct: float


@dataclass
class BankrollCfg:
    start_usd: float = 150.0
    reserve_pct: float = 65.0 / 150.0
    compounding_threshold_usd: float = 300.0
    survival_below_usd: float = 100.0
    survival_max_position_usd: float = 10.0
    min_win_probability: float = 85.0
    max_rug_risk: float = 20.0
    tiers: list[Tier] = field(default_factory=lambda: [
        Tier("Tier 1", 95.0, 5.0, 0.30),
        Tier("Tier 2", 85.0, 15.0, 25.0 / 150.0),
        Tier("Tier 3", 75.0, 25.0, 0.10),
    ])


@dataclass
class ScoutCfg:
    min_market_cap_usd: float = 20_000
    max_market_cap_usd: float = 2_000_000
    min_volume_velocity_pct: float = 150
    min_unique_wallets_15m: int = 40
    require_trigger: bool = True


@dataclass
class ForensicsCfg:
    max_sell_tax: float = 0.10
    ideal_tax: float = 0.01
    max_top10_pct: float = 0.30
    min_lp_locked_pct: float = 0.90
    min_lp_lock_days: float = 365
    max_insider_supply_pct: float = 0.05
    rug_spike_exit: float = 40.0


@dataclass
class OracleCfg:
    min_narrative_alignment: float = 0.8
    min_influencer_tier: int = 2
    require_trigger: bool = False


@dataclass
class QuantCfg:
    horizon_min: int = 60
    paths: int = 3000
    seed: int = 7
    drift_shrink: float = 0.25
    student_t_df: float = 3.0
    min_candles: int = 30


@dataclass
class ExecutorCfg:
    gas_usd_per_tx: float = 0.50
    max_entry_cost_pct: float = 0.05
    deep_pool_usd: float = 50_000
    shallow_pool_usd: float = 10_000
    slippage_deep: float = 0.05
    slippage_mid: float = 0.10
    slippage_shallow: float = 0.15
    twap_pool_frac: float = 0.01


@dataclass
class JudgeCfg:
    stop_loss_pct: float = 0.20
    time_decay_hours: float = 4.0
    time_decay_multiple: float = 2.0
    correlation_drop_pct: float = 0.05
    correlation_exit_frac: float = 0.50
    tp1_gain: float = 0.50
    tp1_sell_frac: float = 0.50
    tp2_gain: float = 2.00
    tp2_sell_frac: float = 0.25
    tp3_gain: float = 10.0
    trailing_arm_gain: float = 1.00
    trailing_stop_pct: float = 0.20


@dataclass
class ApexConfig:
    bankroll: BankrollCfg = field(default_factory=BankrollCfg)
    scout: ScoutCfg = field(default_factory=ScoutCfg)
    forensics: ForensicsCfg = field(default_factory=ForensicsCfg)
    oracle: OracleCfg = field(default_factory=OracleCfg)
    quant: QuantCfg = field(default_factory=QuantCfg)
    executor: ExecutorCfg = field(default_factory=ExecutorCfg)
    judge: JudgeCfg = field(default_factory=JudgeCfg)
    leaders: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None) -> "ApexConfig":
        cfg = cls()
        if path is None:
            cfg.validate()
            return cfg
        raw = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(raw, dict):
            raise ApexConfigError("apex config must be a mapping")
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ApexConfigError(f"unknown sections: {sorted(unknown)}")
        for name, section in raw.items():
            if name == "leaders":
                cfg.leaders = {str(k): str(v) for k, v in (section or {}).items()}
                continue
            target = getattr(cfg, name)
            _apply(target, section or {}, name)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        b = self.bankroll
        _check(b.start_usd > 0, "bankroll.start_usd must be > 0")
        _check(0 <= b.reserve_pct < 1, "bankroll.reserve_pct must be in [0,1)")
        _check(b.tiers, "bankroll.tiers must not be empty")
        for t in b.tiers:
            _check(0 < t.pct <= 1, f"{t.name}: pct must be in (0,1]")
            _check(0 <= t.min_win_probability <= 100, f"{t.name}: bad win prob")
        _check(sum(t.pct for t in b.tiers) + b.reserve_pct <= 1.0 + 1e-6,
               "tiers + reserve exceed 100% of the bankroll")
        _check(0 < self.judge.stop_loss_pct < 1, "judge.stop_loss_pct in (0,1)")
        _check(0 < self.judge.trailing_stop_pct < 1, "judge.trailing_stop_pct in (0,1)")
        _check(self.quant.paths >= 100, "quant.paths must be >= 100")
        _check(self.scout.min_market_cap_usd < self.scout.max_market_cap_usd,
               "scout market-cap band is empty")


def _check(cond: Any, msg: str) -> None:
    if not cond:
        raise ApexConfigError(msg)


def _apply(target: Any, section: dict, name: str) -> None:
    if not isinstance(section, dict):
        raise ApexConfigError(f"{name} must be a mapping")
    known = {f.name: f for f in fields(target)}
    for key, value in section.items():
        if key not in known:
            raise ApexConfigError(f"unknown key {name}.{key}")
        if key == "tiers":
            try:
                value = [Tier(**t) for t in value]
            except TypeError as exc:
                raise ApexConfigError(f"bad tier: {exc}") from exc
        else:
            current = getattr(target, key)
            if isinstance(current, bool):
                if not isinstance(value, bool):
                    raise ApexConfigError(f"{name}.{key} must be true/false")
            elif isinstance(current, (int, float)):
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ApexConfigError(f"{name}.{key} must be a number")
                value = type(current)(value)
        setattr(target, key, value)
