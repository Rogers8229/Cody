"""Sweep the Gambler's settings with vectorbt, then test the winners out of
sample in Cody's own simulator.

A parameter sweep is the fastest way to fool yourself. Test 600 settings on one
market and one of them will look brilliant by luck. So this is two steps:

1. **In sample (vectorbt).** Every combination in the grid is run on one
   synthetic market (the "train" seed). vectorbt does this in a few seconds
   because each combination is just more columns in one array.
2. **Out of sample (Cody).** The top few settings, and today's defaults, are
   re-run in Cody's full simulator — gates, breakers, price impact and all —
   on markets the sweep never saw (the "test" seeds). A setting only counts
   as better if it beats the defaults *there*.

Simplifications in step 1, all deliberate (step 2 has none of them):
  * each token is traded on its own fixed-size slice of cash: no breakers,
    no gross-exposure cap, no compounding;
  * Cody's two stops (a fixed stop, plus a trailing stop that arms once the
    trade is in profit) become one vectorbt trailing stop at the tighter of
    the two distances. Prices are noisy, so Cody's trailing stop arms almost
    at once and this is close; step 2 uses the real pair.
"""
from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config, ConfigError
from ..signals import gambler_entry
from . import require
from .market_frames import generate_market, token_frames

# Which config section each sweepable key lives in.
SWEEPABLE = {
    "min_score": "gambler",
    "min_buy_pressure": "gambler",
    "min_volume_surge": "gambler",
    "min_change_5m": "gambler",
    "launch_window_s": "gambler",
    "stop_loss_pct": "risk",
    "trailing_stop_pct": "risk",
    "take_profit_pct": "risk",
}
# Keys that only change exits; everything else changes entries.
EXIT_KEYS = ("stop_loss_pct", "trailing_stop_pct", "take_profit_pct")

DEFAULT_GRID: dict[str, list[float]] = {
    "min_score": [0.50, 0.55, 0.60, 0.65],
    "min_buy_pressure": [0.50, 0.55, 0.60],
    "min_volume_surge": [1.2, 1.5, 2.0],
    "min_change_5m": [0.02, 0.03, 0.05],
    "trailing_stop_pct": [0.10, 0.20],
    "take_profit_pct": [0.40, 0.60, 1.00],
}


def load_grid(path: str | Path | None) -> dict[str, list[float]]:
    if path is None:
        return dict(DEFAULT_GRID)
    yaml = require("yaml")
    data = yaml.safe_load(Path(path).read_text()) or {}
    grid = data.get("grid", data)
    unknown = set(grid) - set(SWEEPABLE)
    if unknown:
        raise ConfigError(f"unknown sweep keys: {sorted(unknown)}; "
                          f"allowed: {sorted(SWEEPABLE)}")
    return {k: list(v) for k, v in grid.items()}


def apply_params(cfg: Config, params: dict) -> Config:
    c = copy.deepcopy(cfg)
    for k, v in params.items():
        setattr(getattr(c, SWEEPABLE[k]), k, v)
    c.validate()
    return c


@dataclass
class SweepRow:
    params: dict
    trades: int
    wins: int
    pnl_usd: float
    gross_win: float
    gross_loss: float

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0

    @property
    def profit_factor(self) -> float:
        if self.gross_loss <= 0:
            return float("inf") if self.gross_win > 0 else 0.0
        return self.gross_win / self.gross_loss

    def as_dict(self) -> dict:
        pf = self.profit_factor
        return {**self.params, "trades": self.trades,
                "win_rate": round(self.win_rate, 4),
                "profit_factor": None if pf == float("inf") else round(pf, 3),
                "pnl_usd": round(self.pnl_usd, 2)}


@dataclass
class Validation:
    label: str
    params: dict
    in_sample_pnl_usd: float | None
    oos_pnl_usd: list[float]
    oos_trades: list[int]

    @property
    def oos_mean(self) -> float:
        return sum(self.oos_pnl_usd) / len(self.oos_pnl_usd)

    def as_dict(self) -> dict:
        return {"label": self.label, "params": self.params,
                "in_sample_pnl_usd": (None if self.in_sample_pnl_usd is None
                                      else round(self.in_sample_pnl_usd, 2)),
                "oos_pnl_usd": [round(x, 2) for x in self.oos_pnl_usd],
                "oos_trades": self.oos_trades,
                "oos_mean_pnl_usd": round(self.oos_mean, 2)}


@dataclass
class SweepResult:
    train_seed: int
    test_seeds: list[int]
    combos: int
    rows: list[SweepRow]
    validations: list[Validation] = field(default_factory=list)

    def ranked(self, min_trades: int) -> list[SweepRow]:
        ok = [r for r in self.rows if r.trades >= min_trades]
        return sorted(ok, key=lambda r: r.pnl_usd, reverse=True)

    @property
    def verdict(self) -> str:
        if not self.validations:
            return "no out-of-sample check run"
        base = next(v for v in self.validations if v.label == "defaults")
        tuned = [v for v in self.validations if v.label != "defaults"]
        if not tuned:
            return "no setting met the minimum trade count"
        best = max(tuned, key=lambda v: v.oos_mean)
        beats = sum(1 for a, b in zip(best.oos_pnl_usd, base.oos_pnl_usd)
                    if a > b)
        if best.oos_mean > base.oos_mean and beats == len(base.oos_pnl_usd):
            return (f"{best.label} beat the defaults on every test market "
                    f"(mean ${best.oos_mean:,.0f} vs ${base.oos_mean:,.0f}). "
                    "Worth paper trading, not yet worth trusting.")
        if best.oos_mean > base.oos_mean:
            return (f"{best.label} beat the defaults on average "
                    f"(${best.oos_mean:,.0f} vs ${base.oos_mean:,.0f}) but "
                    f"only on {beats} of {len(base.oos_pnl_usd)} test markets. "
                    "Probably luck: keep the defaults.")
        return ("No swept setting beat the defaults out of sample "
                f"(best ${best.oos_mean:,.0f} vs ${base.oos_mean:,.0f}). "
                "The in-sample winners were overfit: keep the defaults.")


def _wide(frames: dict, col: str, n_rows: int, fill):
    np = require("numpy")
    out = np.full((n_rows, len(frames)), fill,
                  dtype=float if not isinstance(fill, bool) else bool)
    for j, df in enumerate(frames.values()):
        v = df[col].to_numpy()
        out[: len(v), j] = v
    return out


def run_sweep(cfg: Config, grid: dict[str, list[float]] | None = None,
              train_seed: int | None = None, next_bar: bool = False,
              progress=None) -> SweepResult:
    """Step 1: every grid combination on the train market, via vectorbt."""
    np = require("numpy")
    vbt = require("vectorbt")
    grid = grid or dict(DEFAULT_GRID)
    train_seed = cfg.backtest.seed if train_seed is None else train_seed

    frames = token_frames(cfg, generate_market(cfg, train_seed))
    n_rows = max(len(df) for df in frames.values())
    n_tok = len(frames)

    close = _wide(frames, "Close", n_rows, np.nan)
    # pad past each token's end with its last price, so nothing trades there
    for j in range(n_tok):
        good = ~np.isnan(close[:, j])
        last = np.flatnonzero(good)[-1]
        close[last + 1:, j] = close[last, j]
    open_ = np.where(np.isnan(_wide(frames, "Open", n_rows, np.nan)),
                     close, _wide(frames, "Open", n_rows, np.nan))
    high = np.fmax(_wide(frames, "High", n_rows, np.nan), close)
    low = np.fmin(_wide(frames, "Low", n_rows, np.nan), close)
    bp = _wide(frames, "buy_pressure", n_rows, 0.0)
    surge = _wide(frames, "volume_surge", n_rows, 0.0)
    chg = _wide(frames, "change_5m", n_rows, 0.0)
    age = _wide(frames, "age_s", n_rows, -1.0)
    liq = _wide(frames, "liquidity_usd", n_rows, 0.0)
    gate = _wide(frames, "contract_ok", n_rows, False)

    r = cfg.risk
    cash = cfg.backtest.start_equity_usd * cfg.gambler.capital_pct
    size = np.minimum(np.minimum(cash * r.risk_per_trade_pct,
                                 cash * r.max_position_pct),
                      liq * r.max_liquidity_frac)
    hold = max(1, int(r.max_hold_s // cfg.backtest.step_s))

    entry_keys = [k for k in grid if k not in EXIT_KEYS]
    exit_keys = [k for k in grid if k in EXIT_KEYS]
    exit_combos = list(itertools.product(*(grid[k] for k in exit_keys))) or [()]
    k = len(exit_combos)

    def tile(a):
        return np.tile(a, (1, k))

    price_kw = {}
    if next_bar:
        # signal on bar t's close, fill at bar t+1's open
        price_kw["price"] = tile(open_)

    def exit_value(combo, key):
        return dict(zip(exit_keys, combo)).get(key, getattr(r, key))

    sl = np.repeat([min(exit_value(c, "stop_loss_pct"),
                        exit_value(c, "trailing_stop_pct"))
                    for c in exit_combos], n_tok)[None, :]
    tp = np.repeat([exit_value(c, "take_profit_pct")
                    for c in exit_combos], n_tok)[None, :]

    rows: list[SweepRow] = []
    entry_combos = list(itertools.product(*(grid[k_] for k_ in entry_keys)))
    for i, ec in enumerate(entry_combos):
        eparams = dict(zip(entry_keys, ec))
        gcfg = apply_params(cfg, eparams).gambler
        sig = gambler_entry(bp, surge, chg, age, gcfg) & gate & (size >= 10.0)
        if next_bar:
            sig = np.vstack([np.zeros((1, n_tok), bool), sig[:-1]])
        exits = np.vstack([np.zeros((hold, n_tok), bool), sig[:-hold]]) \
            if hold < n_rows else np.zeros_like(sig)
        pf = vbt.Portfolio.from_signals(
            tile(close), tile(sig), tile(exits),
            open=tile(open_), high=tile(high), low=tile(low),
            size=tile(size), size_type="value",
            sl_stop=sl, sl_trail=True, tp_stop=tp,
            fees=cfg.execution.taker_fee_bps / 10_000.0,
            slippage=cfg.execution.base_slippage_bps / 10_000.0,
            init_cash=cash, freq=f"{int(cfg.backtest.step_s)}s",
            **price_kw,
        )
        rec = pf.trades.records_arr
        combo_of = rec["col"] // n_tok
        pnl = rec["pnl"]
        for j, xc in enumerate(exit_combos):
            m = combo_of == j
            p = pnl[m]
            rows.append(SweepRow(
                params={**eparams, **dict(zip(exit_keys, xc))},
                trades=int(m.sum()), wins=int((p > 0).sum()),
                pnl_usd=float(p.sum()),
                gross_win=float(p[p > 0].sum()),
                gross_loss=float(-p[p <= 0].sum())))
        if progress:
            progress(i + 1, len(entry_combos))
    return SweepResult(train_seed=train_seed, test_seeds=[],
                       combos=len(rows), rows=rows)


def validate_out_of_sample(cfg: Config, result: SweepResult,
                           test_seeds: list[int], top: int = 3,
                           min_trades: int = 20) -> SweepResult:
    """Step 2: re-run the top settings and the defaults in Cody's simulator
    on markets the sweep never saw."""
    from .backtesting_py import run_native_gambler

    if result.train_seed in test_seeds:
        raise ConfigError("test seeds must not include the train seed")
    result.test_seeds = list(test_seeds)
    candidates = [("defaults", {}, None)]
    for n, row in enumerate(result.ranked(min_trades)[:top], 1):
        candidates.append((f"sweep #{n}", row.params, row.pnl_usd))
    for label, params, in_sample in candidates:
        c = apply_params(cfg, params)
        pnls, trades = [], []
        for s in test_seeds:
            res = run_native_gambler(c, s)
            pnls.append(res.ending_equity - res.starting_equity)
            trades.append(res.metrics.trades)
        result.validations.append(Validation(
            label=label, params=params, in_sample_pnl_usd=in_sample,
            oos_pnl_usd=pnls, oos_trades=trades))
    return result
