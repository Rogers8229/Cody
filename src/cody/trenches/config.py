"""Trenches settings: one validated file, three aggression presets.

The aggression dial changes *how often and how widely* the desk trades, never
how much a single trade can lose. Every preset keeps the same hard ceilings:
no trade risks more than 1% of equity, leverage never exceeds 2x, every
position has a stop, and a kill switch halts new entries after a deep
drawdown. Blowing up ends the learning; losing small keeps it going.

    cautious   card rules, top-10/20 coins, 5 bots, no probe trades
    balanced   wider universe, 6 bots, no probe trades
    trenches   (default) top-30 coins, all 7 bots, probe trades in regimes a
               bot was not built for, more positions open at once

Unknown keys are rejected: a typo must fail loudly, not silently fall back to
a default.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

REGIMES = ("trend_up", "range", "trend_down", "high_vol")
MODES = ("cautious", "balanced", "trenches")
VENUES = ("perps", "spot")
BOT_NAMES = ("trend_rider", "dip_buyer", "funding_hunter", "squeeze_breaker",
             "rotator", "breakout_scout", "wick_catcher")


class TrenchesConfigError(ValueError):
    pass


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise TrenchesConfigError(msg)


@dataclass
class Costs:
    """Per-side costs as fractions. Binance USD-M VIP0 by default; check your
    own exchange's fee page and put your real tier here."""
    taker_fee: float = 0.0005
    maker_fee: float = 0.0002
    slippage_top: float = 0.0005      # top-10 coins by volume
    slippage_other: float = 0.0010    # everything else
    stop_slippage_extra: float = 0.0005  # stops fill worse in fast markets
    funding: bool = True              # perps: pay/receive the real funding
    multiplier: float = 1.0           # stress test: 2.0 doubles fees+slippage

    def validate(self) -> None:
        for n in ("taker_fee", "maker_fee", "slippage_top", "slippage_other",
                  "stop_slippage_extra"):
            v = getattr(self, n)
            _req(0 <= v < 0.02, f"costs.{n} must be in [0, 0.02), got {v}")
        _req(0.5 <= self.multiplier <= 5, "costs.multiplier must be in [0.5, 5]")


@dataclass
class Limits:
    """The hard risk layer. Plain code; no model can change these at run time."""
    risk_scale: float = 1.0           # x each bot's risk_pct
    max_risk_pct: float = 0.01        # ceiling for any single trade
    max_heat_pct: float = 0.08        # sum of open risk across the desk
    max_cluster_heat_pct: float = 0.05  # same-direction risk in BTC-correlated coins
    corr_threshold: float = 0.6       # 30-day daily-return correlation with BTC
    max_positions: int = 15
    max_leverage: float = 2.0         # gross notional / equity (spot forces 1.0)
    max_position_pct: float = 0.5     # one position's notional / equity
    min_notional_usd: float = 10.0
    min_volume_24h_usd: float = 5_000_000.0
    daily_loss_pct: float = 0.04      # no new entries until the next UTC day
    kill_switch_pct: float = 0.20     # from the equity peak: stop new entries
    kill_resume_days: int = 30        # backtest only: stands in for your review
    kill_resume_risk: float = 0.5     # size after a kill, until a new high
    crisis_pause_hours: int = 12      # after a BTC crash bar
    max_chase_atr: float = 0.75       # skip the fill if price ran this far
    allow_shorts: bool = True         # forced off on spot

    def validate(self) -> None:
        _req(0 < self.risk_scale <= 2, "limits.risk_scale must be in (0, 2]")
        _req(0 < self.max_risk_pct <= 0.02,
             "limits.max_risk_pct must be in (0, 2%]: no trade risks more")
        _req(0 < self.max_heat_pct <= 0.15, "limits.max_heat_pct must be <= 15%")
        _req(0 < self.max_cluster_heat_pct <= self.max_heat_pct,
             "limits.max_cluster_heat_pct must be <= max_heat_pct")
        _req(0 < self.corr_threshold < 1, "limits.corr_threshold in (0, 1)")
        _req(1 <= self.max_positions <= 40, "limits.max_positions in [1, 40]")
        _req(0 < self.max_leverage <= 3,
             "limits.max_leverage must be <= 3 (the prompts say 2)")
        _req(0 < self.max_position_pct <= 1, "limits.max_position_pct in (0, 1]")
        _req(0 < self.daily_loss_pct <= 0.10, "limits.daily_loss_pct <= 10%")
        _req(0 < self.kill_switch_pct <= 0.35, "limits.kill_switch_pct <= 35%")
        _req(self.kill_resume_days >= 1, "limits.kill_resume_days >= 1")
        _req(0 < self.kill_resume_risk <= 1, "limits.kill_resume_risk in (0, 1]")
        _req(self.crisis_pause_hours >= 0, "limits.crisis_pause_hours >= 0")
        _req(self.max_chase_atr > 0, "limits.max_chase_atr > 0")


@dataclass
class LearnConfig:
    """The learning loop: size follows evidence, per bot x regime x side."""
    enabled: bool = True
    prior_trades: float = 20.0   # shrink toward 0R until a cell has evidence
    gain: float = 2.0            # multiplier = 1 + gain * shrunk mean R
    floor: float = 0.25          # losing cells keep trading small (exploring)
    cap: float = 1.5
    bench_min_trades: int = 40   # no verdict on fewer trades
    bench_t_stat: float = -2.0   # confidently negative -> bench the cell
    bench_days: int = 30         # then it re-enters at floor size
    prior_win_rate: float = 0.40
    # Evidence beats the map: a cell the switchboard switched off (probe size)
    # trades full size once it has 30+ trades averaging > +0.05R, and a cell it
    # switched on drops to probe size once it averages < -0.05R.
    override_switchboard: bool = False
    override_min_trades: int = 30
    override_edge_r: float = 0.05

    def validate(self) -> None:
        _req(self.prior_trades >= 1, "learn.prior_trades >= 1")
        _req(0 <= self.gain <= 10, "learn.gain in [0, 10]")
        _req(0 <= self.floor <= 1 <= self.cap <= 3,
             "learn: need 0 <= floor <= 1 <= cap <= 3")
        _req(self.bench_min_trades >= 10, "learn.bench_min_trades >= 10")
        _req(self.bench_t_stat < 0, "learn.bench_t_stat must be negative")
        _req(self.bench_days >= 1, "learn.bench_days >= 1")
        _req(0 < self.prior_win_rate < 1, "learn.prior_win_rate in (0, 1)")


@dataclass
class BotConfig:
    enabled: bool = True
    risk_pct: float = 0.0075
    max_positions: int = 3
    universe_top: int = 20
    regime: dict[str, list[float]] = field(default_factory=dict)
    params: dict[str, float] = field(default_factory=dict)

    def validate(self, name: str, defaults: dict[str, float]) -> None:
        _req(0 < self.risk_pct <= 0.02, f"{name}.risk_pct must be in (0, 2%]")
        _req(1 <= self.max_positions <= 20, f"{name}.max_positions in [1, 20]")
        _req(1 <= self.universe_top <= 100, f"{name}.universe_top in [1, 100]")
        for r, v in self.regime.items():
            _req(r in REGIMES, f"{name}.regime: unknown regime {r!r}")
            _req(isinstance(v, (list, tuple)) and len(v) == 2,
                 f"{name}.regime.{r} must be [long_mult, short_mult]")
            _req(all(0 <= float(x) <= 1 for x in v),
                 f"{name}.regime.{r} multipliers must be in [0, 1]")
        for k in self.params:
            _req(k in defaults, f"{name}.params: unknown setting {k!r}")


@dataclass
class TrenchesConfig:
    mode: str = "trenches"
    venue: str = "perps"
    start_equity: float = 10_000.0
    start: str = "2020-03-01"
    end: str | None = None
    holdout_start: str = "2024-10-01"   # never used to choose settings
    probe_mult: float = 0.25            # size in regimes a bot was not built for
    costs: Costs = field(default_factory=Costs)
    limits: Limits = field(default_factory=Limits)
    learn: LearnConfig = field(default_factory=LearnConfig)
    bots: dict[str, BotConfig] = field(default_factory=dict)

    # ------------------------------------------------------------------
    def validate(self) -> "TrenchesConfig":
        from .bots import BOTS
        _req(self.mode in MODES, f"mode must be one of {MODES}")
        _req(self.venue in VENUES, f"venue must be one of {VENUES}")
        _req(self.start_equity >= 100, "start_equity must be >= 100")
        _req(0 <= self.probe_mult <= 0.5, "probe_mult must be in [0, 0.5]")
        self.costs.validate()
        self.limits.validate()
        self.learn.validate()
        for name, b in self.bots.items():
            _req(name in BOTS, f"unknown bot {name!r}; bots: {sorted(BOTS)}")
            b.validate(name, BOTS[name].defaults)
        return self

    @property
    def shorts(self) -> bool:
        return self.venue == "perps" and self.limits.allow_shorts

    @property
    def leverage_cap(self) -> float:
        return min(self.limits.max_leverage, 1.0) if self.venue == "spot" \
            else self.limits.max_leverage

    def bot(self, name: str) -> BotConfig:
        return self.bots[name]

    def param(self, bot: str, key: str) -> float:
        from .bots import BOTS
        return self.bots[bot].params.get(key, BOTS[bot].defaults[key])

    def regime_mult(self, bot: str, regime: str, side: int) -> float:
        """Switchboard multiplier. 0 in the card means 'not built for this'.
        In trenches mode such cells trade at probe size so the learning loop
        keeps collecting evidence; in the other modes they stay off."""
        v = self.bots[bot].regime.get(regime, [0.0, 0.0])
        m = float(v[0] if side > 0 else v[1])
        if m == 0.0:
            return self.probe_mult
        return m

    @staticmethod
    def preset(mode: str = "trenches", venue: str = "perps") -> "TrenchesConfig":
        from .bots import BOTS
        _req(mode in MODES, f"mode must be one of {MODES}")
        cfg = TrenchesConfig(mode=mode, venue=venue)
        for name, spec in BOTS.items():
            card = spec.card
            cfg.bots[name] = BotConfig(
                enabled=mode in card["modes"],
                risk_pct=card["risk_pct"],
                max_positions=card["max_positions"][mode],
                universe_top=card["universe_top"][mode],
                regime={r: list(v) for r, v in card["regime"].items()},
                params={})
        L = cfg.limits
        if mode == "cautious":
            cfg.probe_mult = 0.0
            L.risk_scale, L.max_positions = 0.5, 6
            L.max_heat_pct, L.max_cluster_heat_pct = 0.04, 0.025
            L.daily_loss_pct, L.kill_switch_pct = 0.02, 0.10
            cfg.learn.floor = 0.0
        elif mode == "balanced":
            cfg.probe_mult = 0.0
            L.risk_scale, L.max_positions = 0.75, 10
            L.max_heat_pct, L.max_cluster_heat_pct = 0.06, 0.04
            L.daily_loss_pct, L.kill_switch_pct = 0.03, 0.15
        if venue == "spot":
            L.allow_shorts = False
            cfg.costs.funding = False
            cfg.costs.taker_fee, cfg.costs.maker_fee = 0.0010, 0.0010
        return cfg.validate()

    # ------------------------------------------------------------------
    @staticmethod
    def load(path: str | Path | None = None, **overrides: Any) -> "TrenchesConfig":
        import yaml
        raw: dict[str, Any] = {}
        if path:
            raw = yaml.safe_load(Path(path).read_text()) or {}
        raw.update({k: v for k, v in overrides.items() if v is not None})
        mode = raw.pop("mode", "trenches")
        venue = raw.pop("venue", "perps")
        cfg = TrenchesConfig.preset(mode, venue)
        _apply(cfg, raw, "config")
        return cfg.validate()

    def to_dict(self) -> dict[str, Any]:
        return _dump(self)

    def copy(self) -> "TrenchesConfig":
        return copy.deepcopy(self)


def _apply(obj: Any, raw: dict[str, Any], where: str) -> None:
    if not isinstance(raw, dict):
        raise TrenchesConfigError(f"{where} must be a mapping")
    names = {f.name for f in fields(obj)}
    for k, v in raw.items():
        _req(k in names, f"{where}: unknown key {k!r}")
        cur = getattr(obj, k)
        if k == "bots":
            _req(isinstance(v, dict), "bots must be a mapping")
            for bname, braw in v.items():
                _req(bname in cur, f"bots: unknown bot {bname!r}")
                b = cur[bname]
                for bk, bv in (braw or {}).items():
                    bnames = {f.name for f in fields(b)}
                    _req(bk in bnames, f"bots.{bname}: unknown key {bk!r}")
                    if bk in ("regime", "params"):
                        merged = dict(getattr(b, bk))
                        merged.update(bv or {})
                        setattr(b, bk, merged)
                    else:
                        setattr(b, bk, bv)
        elif is_dataclass(cur):
            _apply(cur, v, f"{where}.{k}")
        else:
            setattr(obj, k, v)


def _dump(obj: Any) -> Any:
    if is_dataclass(obj):
        return {f.name: _dump(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_dump(v) for v in obj]
    return obj
