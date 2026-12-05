"""Cross-check the Gambler with backtesting.py.

Why bother, when Cody already has a simulator? Because a backtest that only
agrees with itself proves little. This runs the *same entry rule* (imported
from ``cody.signals``) through an independent engine with its own fill logic.
If the two engines disagree by a lot, one of them has a bug, and it is better
to find out on synthetic data than with money.

What is the same as Cody's simulator:
  entry rule, contract gate, fixed-fraction sizing (incl. the 1%-of-pool cap),
  stop loss, take profit, trailing stop (only once in profit), max hold.

What is deliberately different (so the check is independent):
  fills happen at the next bar's open by default, not at the signal price;
  costs are a flat spread + commission instead of Cody's price-impact model;
  each token is its own backtest with its own cash, so portfolio-level
  breakers (drawdown, daily loss, loss streak) and the gross-exposure cap are
  not applied. Expect the backtesting.py number to be somewhat worse.
"""
from __future__ import annotations

import os
import warnings
from dataclasses import dataclass, field

from ..config import Config
from ..portfolio import fixed_fraction_size
from . import require
from .market_frames import generate_market, token_frames

# backtesting.py draws a tqdm bar per run; a few hundred of them is noise.
os.environ.setdefault("TQDM_DISABLE", "1")


def make_strategy_class(cfg: Config):
    """Build a backtesting.py ``Strategy`` subclass bound to a Cody config."""
    bt = require("backtesting")
    risk = cfg.risk
    step = cfg.backtest.step_s

    class CodyGambler(bt.Strategy):
        stop_loss_pct = risk.stop_loss_pct
        take_profit_pct = risk.take_profit_pct
        trailing_stop_pct = risk.trailing_stop_pct
        max_hold_bars = max(1, int(risk.max_hold_s // step))
        risk_per_trade_pct = risk.risk_per_trade_pct
        max_position_pct = risk.max_position_pct
        max_liquidity_frac = risk.max_liquidity_frac

        def init(self):
            self.peak = 0.0
            self.entry_bar = -1

        def next(self):
            i = len(self.data) - 1
            price = float(self.data.Close[-1])
            if self.position:
                trade = self.trades[-1]
                self.peak = max(self.peak, price)
                trailed = (self.peak > trade.entry_price
                           and price <= self.peak * (1 - self.trailing_stop_pct))
                held = i - self.entry_bar >= self.max_hold_bars
                if trailed or held:
                    self.position.close()
                return
            if not (self.data.signal[-1] and self.data.contract_ok[-1]):
                return
            equity = float(self.equity)
            notional = fixed_fraction_size(
                equity=equity,
                risk_per_trade_pct=self.risk_per_trade_pct,
                max_position_pct=self.max_position_pct,
                liquidity_usd=float(self.data.liquidity_usd[-1]),
                max_liquidity_frac=self.max_liquidity_frac,
            )
            if notional < 10.0 or equity <= 0:
                return
            self.buy(size=min(notional / equity, 0.9999),
                     sl=price * (1 - self.stop_loss_pct),
                     tp=price * (1 + self.take_profit_pct))
            self.peak = price
            self.entry_bar = i

    return CodyGambler


@dataclass
class CrossCheck:
    seed: int
    tokens: int
    tokens_traded: int
    trades: int
    wins: int
    pnl_usd: float
    by_kind: dict[str, dict] = field(default_factory=dict)
    native_trades: int | None = None
    native_pnl_usd: float | None = None
    per_token: object = None  # pandas DataFrame

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades else 0.0

    def as_dict(self) -> dict:
        return {
            "engine": "backtesting.py",
            "seed": self.seed,
            "tokens": self.tokens,
            "tokens_traded": self.tokens_traded,
            "trades": self.trades,
            "win_rate": round(self.win_rate, 4),
            "pnl_usd": round(self.pnl_usd, 2),
            "by_kind": self.by_kind,
            "native_trades": self.native_trades,
            "native_pnl_usd": (None if self.native_pnl_usd is None
                               else round(self.native_pnl_usd, 2)),
        }


def run_native_gambler(cfg: Config, seed: int | None = None):
    """Cody's own simulator with only the Gambler switched on."""
    import copy

    from ..backtest.simulator import Simulator
    from ..models import StrategyId

    c = copy.deepcopy(cfg)
    if seed is not None:
        c.backtest.seed = seed
    # Keep the Gambler's own slice of the book. With the other bots switched
    # off, split_capital would otherwise hand the Gambler 100% of the equity.
    c.backtest.start_equity_usd = cfg.backtest.start_equity_usd * cfg.gambler.capital_pct
    c.house.enabled = False
    c.spy.enabled = False
    c.validate()
    res = Simulator(c).run().results[StrategyId.GAMBLER]
    return res


def run_crosscheck(cfg: Config, seed: int | None = None,
                   trade_on_close: bool = False,
                   compare_native: bool = True) -> CrossCheck:
    pd = require("pandas")
    bt = require("backtesting")
    seed = cfg.backtest.seed if seed is None else seed
    md = generate_market(cfg, seed)
    frames = token_frames(cfg, md)
    strat = make_strategy_class(cfg)
    cash = cfg.backtest.start_equity_usd * cfg.gambler.capital_pct

    rows = []
    for mint, df in frames.items():
        if not (df["signal"] & df["contract_ok"]).any():
            rows.append({"mint": mint, "kind": df.attrs["kind"],
                         "trades": 0, "wins": 0, "pnl_usd": 0.0})
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            stats = bt.Backtest(
                df, strat, cash=cash,
                commission=cfg.execution.taker_fee_bps / 10_000.0,
                spread=cfg.execution.base_slippage_bps / 10_000.0,
                trade_on_close=trade_on_close,
                finalize_trades=True,
            ).run()
        trades = stats["_trades"]
        rows.append({
            "mint": mint, "kind": df.attrs["kind"],
            "trades": int(len(trades)),
            "wins": int((trades["PnL"] > 0).sum()) if len(trades) else 0,
            "pnl_usd": float(stats["Equity Final [$]"] - cash),
        })

    per = pd.DataFrame(rows)
    by_kind = {}
    for kind, g in per.groupby("kind"):
        by_kind[kind] = {"tokens": int(len(g)),
                         "trades": int(g["trades"].sum()),
                         "pnl_usd": round(float(g["pnl_usd"].sum()), 2)}
    out = CrossCheck(
        seed=seed, tokens=len(per),
        tokens_traded=int((per["trades"] > 0).sum()),
        trades=int(per["trades"].sum()), wins=int(per["wins"].sum()),
        pnl_usd=float(per["pnl_usd"].sum()), by_kind=by_kind, per_token=per,
    )
    if compare_native:
        native = run_native_gambler(cfg, seed)
        out.native_trades = native.metrics.trades
        out.native_pnl_usd = native.ending_equity - native.starting_equity
    return out
