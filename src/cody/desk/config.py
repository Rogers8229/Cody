"""Desk configuration (config/desk.yaml). Unknown keys are rejected."""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


class DeskConfigError(ValueError):
    pass


@dataclass
class DataConfig:
    use_ccxt: bool = True
    public_api_url: str = ""       # optional mirror for the exchange's public API
    since: str = ""                # YYYY-MM-DD: fetch from this date (paged); blank: last `days` bars
    timeframe: str = "1d"
    days: int = 365
    seed: int = 7


@dataclass
class StrategyConfig:
    fast: int = 20
    slow: int = 50
    fee_bps: float = 10.0
    slippage_bps: float = 5.0


@dataclass
class TradingAgentsConfig:
    bin: str = "tradingagents"
    model: str = ""                # provider/id; blank: TradingAgents' own setting
    reasoning: str = ""            # none..max; blank: provider default
    limits: list = field(default_factory=lambda: ["question.time=10m"])
    timeout_s: int = 900
    analysis_date: str = ""                       # blank: last bar's date
    ticker_map: dict = field(default_factory=dict)  # "BTC/USDT": "BTC-USD"


@dataclass
class AiHedgeFundConfig:
    python: str = ".venv-aihf/bin/python"
    runner: str = "tools/aihf_views.py"
    agents: list = field(default_factory=lambda: [
        "buffett", "munger", "graham", "lynch", "druckenmiller"])
    model: str = ""                # blank: HEDGE_FUND_LLM_MODEL, else aihf's default
    ticker_map: dict = field(default_factory=dict)
    # keys a network secret injects at the proxy: the desk sets a placeholder
    # so the client sends the header, and counts the key as present
    proxy_injected_keys: list = field(default_factory=list)
    timeout_s: int = 900


@dataclass
class FreqtradeConfig:
    bin: str = "freqtrade"         # command name or path (e.g. .venv/bin/freqtrade)
    config: str = ""
    extra_configs: list = field(default_factory=list)  # merged in order; missing files skipped
    strategy: str = ""
    userdir: str = ""
    timerange: str = ""
    download_data: bool = True     # download candles for the idea's pair first
    timeout_s: int = 900


@dataclass
class ReplayConfig:
    material_return_diff_pct: float = 2.0         # percentage points


@dataclass
class ReviewConfig:
    min_backtest_return: float = 0.0
    require_replay_consistency: bool = False


@dataclass
class ExecutionConfig:
    paper_notional_usd: float = 100.0
    max_notional_usd: float = 250.0


@dataclass
class SampleIdea:
    symbol: str = "BTC/USDT"
    exchange: str = "binance"
    side: str = "long"
    thesis: str = "Trend continuation: 20-bar average above 50-bar average."
    sources: list = field(default_factory=lambda: ["desk sample idea"])


@dataclass
class DeskConfig:
    record_path: str = "outputs/desk/desk_record.json"
    allow_stand_ins: bool = True
    data: DataConfig = field(default_factory=DataConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    tradingagents: TradingAgentsConfig = field(default_factory=TradingAgentsConfig)
    ai_hedge_fund: AiHedgeFundConfig = field(default_factory=AiHedgeFundConfig)
    freqtrade: FreqtradeConfig = field(default_factory=FreqtradeConfig)
    replay: ReplayConfig = field(default_factory=ReplayConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    sample_idea: SampleIdea = field(default_factory=SampleIdea)

    @classmethod
    def load(cls, path: str | Path | None) -> "DeskConfig":
        if path is None or not Path(path).exists():
            cfg = cls()
        else:
            raw = yaml.safe_load(Path(path).read_text()) or {}
            cfg = _build(cls, raw, "desk")
        cfg.validate()
        return cfg

    def validate(self) -> None:
        s = self.strategy
        if not (0 < s.fast < s.slow):
            raise DeskConfigError("strategy: need 0 < fast < slow")
        if self.data.since:
            try:
                datetime.strptime(self.data.since, "%Y-%m-%d")
            except ValueError as exc:
                raise DeskConfigError("data.since must be YYYY-MM-DD") from exc
        if self.data.days < s.slow + 10:
            raise DeskConfigError("data.days must exceed strategy.slow + 10")
        if s.fee_bps < 0 or s.slippage_bps < 0:
            raise DeskConfigError("strategy: fees and slippage must be >= 0")
        e = self.execution
        if not (0 < e.paper_notional_usd <= e.max_notional_usd):
            raise DeskConfigError("execution: need 0 < paper_notional_usd "
                                  "<= max_notional_usd")
        if self.sample_idea.side not in ("long", "short"):
            raise DeskConfigError("sample_idea.side must be long or short")

    def freqtrade_missing(self) -> list[str]:
        ft = self.freqtrade
        out = []
        if not ft.config:
            out.append("freqtrade.config in config/desk.yaml (path to config.json)")
        elif not Path(ft.config).exists():
            out.append(f"freqtrade.config file not found: {ft.config}")
        if not ft.strategy:
            out.append("freqtrade.strategy in config/desk.yaml (strategy class name)")
        return out


def _build(cls, raw: Any, where: str):
    if not isinstance(raw, dict):
        raise DeskConfigError(f"{where}: expected a mapping")
    known = {f.name: f for f in fields(cls)}
    unknown = set(raw) - set(known)
    if unknown:
        raise DeskConfigError(f"{where}: unknown keys {sorted(unknown)}")
    kwargs = {}
    for name, value in raw.items():
        default = known[name].default_factory() if callable(
            known[name].default_factory) else known[name].default
        if is_dataclass(default):
            kwargs[name] = _build(type(default), value or {}, f"{where}.{name}")
        else:
            kwargs[name] = value
    return cls(**kwargs)
