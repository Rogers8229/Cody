"""Night Desk configuration.

Every number from the desk prompt lives here, named, with validation. The
defaults ARE the prompt: 15-minute scout window, 3-hop trace, P(rug) 0.35,
140 wallets, ratio 4, quarter Kelly capped at 6% with 4 open, the 40/30/20
ladder at 1.6x/2.4x/4x, -22% hard stop, $1,000 vault sweeps, 900 ms / 2 s
trip limits and the 12% kill switch.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from ..config import ConfigError, ExecutionConfig


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


@dataclass
class ScoutConfig:
    window_s: float = 900.0            # ping every new pair in its first 15 min
    green_arc: float = 0.45            # pass only distance <= green_arc
    # weights of the five dimensions in the distance
    w_gap: float = 1.0
    w_liquidity: float = 1.0
    w_speed: float = 1.0
    w_whales: float = 1.0
    w_pulse: float = 1.0


@dataclass
class GuardConfig:
    trace_hops: int = 3
    kill_p_rug: float = 0.35
    prior_p_rug: float = 0.5           # "assume every token is a rug"
    max_top10_holder_pct: float = 0.25
    fresh_deployer_age_s: float = 86_400.0


@dataclass
class WhaleConfig:
    tracked_wallets: int = 140
    lookback_s: float = 30 * 86_400.0
    min_resolved_trades: int = 5
    per_wallet_logit: float = 0.45     # confidence per tracked wallet in
    expected_wallets: float = 1.0      # tracked buyers per 5 min that is neutral
    max_raise: float = 1.2
    max_lower: float = 0.8


@dataclass
class PulseConfig:
    max_posts_per_account: float = 4.0  # ratio above = campaign = pulse zero
    full_pulse_accounts: int = 150


@dataclass
class SniperConfig:
    kelly_fraction: float = 0.25        # quarter Kelly
    max_position_pct: float = 0.06      # cap 6% of equity
    max_open: int = 4
    base_p: float = 0.35                # prior P(a trade closes positive)
    prior_b: float = 1.6                # prior avg win / avg loss of the ladder
    prior_trades: int = 30              # how many trades the priors are worth
    rug_logit_weight: float = 3.0
    pulse_logit_weight: float = 0.9
    dead_pulse_logit: float = -1.0
    min_ticket_usd: float = 10.0


@dataclass
class BankerConfig:
    ladder: list = field(default_factory=lambda: [
        [1.6, 0.40], [2.4, 0.30], [4.0, 0.20]])   # [multiple, share of entry qty]
    trail_pct: float = 0.30
    trail_after_rung: int = 3           # "trail the rest" after the ladder
    hard_stop_pct: float = 0.22
    vault_step_usd: float = 1_000.0


@dataclass
class TripConfig:
    max_latency_ms: float = 900.0
    max_data_age_s: float = 2.0


@dataclass
class BossConfig:
    kill_switch_pct: float = 0.12
    tool_max_attempts: int = 3          # then the run stops; never retry forever
    close_at_session_end: bool = True


@dataclass
class SessionConfig:
    start_equity_usd: float = 10_000.0
    hours: float = 8.0
    step_s: float = 60.0
    seed: int = 7
    tokens_per_day: float = 150.0
    history_days: int = 30              # wallet / graveyard history before night 1
    # how much smart wallets and organic posters favour the tokens that really
    # run (0 = the evidence carries no information). A modelling assumption:
    # the desk only has an edge if this is above zero in the real market.
    signal_strength: float = 0.6
    session_start_utc: str = "2026-01-05T22:00:00Z"
    workspace: str = "NIGHT_DESK"


@dataclass
class NightConfig:
    scout: ScoutConfig = field(default_factory=ScoutConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    whale: WhaleConfig = field(default_factory=WhaleConfig)
    pulse: PulseConfig = field(default_factory=PulseConfig)
    sniper: SniperConfig = field(default_factory=SniperConfig)
    banker: BankerConfig = field(default_factory=BankerConfig)
    trip: TripConfig = field(default_factory=TripConfig)
    boss: BossConfig = field(default_factory=BossConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)

    def validate(self) -> None:
        _require(self.scout.window_s > 0, "scout.window_s > 0")
        _require(0 < self.scout.green_arc <= 1, "scout.green_arc in (0, 1]")
        _require(self.guard.trace_hops >= 1, "guard.trace_hops >= 1")
        _require(0 < self.guard.kill_p_rug < 1, "guard.kill_p_rug in (0, 1)")
        _require(0 < self.guard.prior_p_rug < 1, "guard.prior_p_rug in (0, 1)")
        _require(self.whale.tracked_wallets >= 1, "whale.tracked_wallets >= 1")
        _require(self.pulse.max_posts_per_account > 1,
                 "pulse.max_posts_per_account > 1")
        _require(0 < self.sniper.kelly_fraction <= 1,
                 "sniper.kelly_fraction in (0, 1]")
        _require(0 < self.sniper.max_position_pct <= 0.25,
                 "sniper.max_position_pct in (0, 0.25]")
        _require(self.sniper.max_open >= 1, "sniper.max_open >= 1")
        _require(0 < self.sniper.base_p < 1, "sniper.base_p in (0, 1)")
        _require(self.sniper.prior_b > 0, "sniper.prior_b > 0")
        _require(self.sniper.prior_trades >= 1, "sniper.prior_trades >= 1")
        _require(0 <= self.session.signal_strength <= 2,
                 "session.signal_strength in [0, 2]")
        ladder = self.banker.ladder
        _require(len(ladder) >= 1, "banker.ladder needs at least one rung")
        mults = [float(r[0]) for r in ladder]
        shares = [float(r[1]) for r in ladder]
        _require(all(m > 1 for m in mults), "ladder multiples must be > 1")
        _require(mults == sorted(mults), "ladder multiples must be ascending")
        _require(all(0 < s < 1 for s in shares), "ladder shares in (0, 1)")
        _require(sum(shares) < 1.0, "ladder shares must leave a rest to trail")
        _require(0 < self.banker.hard_stop_pct < 1, "hard_stop_pct in (0, 1)")
        _require(0 < self.banker.trail_pct < 1, "trail_pct in (0, 1)")
        _require(1 <= self.banker.trail_after_rung <= len(ladder),
                 "trail_after_rung must name a ladder rung")
        _require(self.banker.vault_step_usd > 0, "vault_step_usd > 0")
        _require(self.trip.max_latency_ms > 0, "trip.max_latency_ms > 0")
        _require(self.trip.max_data_age_s > 0, "trip.max_data_age_s > 0")
        _require(0 < self.boss.kill_switch_pct < 1, "kill_switch_pct in (0, 1)")
        _require(self.boss.tool_max_attempts >= 1, "tool_max_attempts >= 1")
        _require(self.session.start_equity_usd > 0, "start_equity_usd > 0")
        _require(self.session.hours > 0, "session.hours > 0")
        _require(self.session.step_s > 0, "session.step_s > 0")
        _require(self.session.history_days * 86_400 >= self.whale.lookback_s,
                 "history_days must cover the whale lookback")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NightConfig":
        cfg = cls()
        unknown_sections = set(data) - {f.name for f in fields(cls)}
        if unknown_sections:
            raise ConfigError(f"unknown sections: {sorted(unknown_sections)}")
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
    def load(cls, path: str | Path | None) -> "NightConfig":
        if path is None:
            cfg = cls()
            cfg.validate()
            return cfg
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"config not found: {p}")
        import yaml
        return cls.from_dict(yaml.safe_load(p.read_text()) or {})
