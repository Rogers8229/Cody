"""Cody's Gambler as a freqtrade strategy, for paper trading on a real exchange.

The entry rule, sizing and exits are imported from Cody, not copied, so this
file cannot drift from the backtested strategy. Settings come from Cody's YAML
config (``CODY_CONFIG`` env var, else ``config/default.yaml`` in the repo).

How Cody's rules map onto freqtrade:

  Cody                          freqtrade
  ----------------------------  ------------------------------------------
  signals.gambler_entry         populate_entry_trend  (launch-age test off)
  fixed_fraction_size           custom_stake_amount   (no martingale)
  stop + trailing stop          custom_stoploss       (exact same rule)
  take profit                   minimal_roi
  max hold                      custom_exit
  exposure gate                 confirm_trade_entry
  consecutive-loss breaker      StoplossGuard protection
  drawdown / daily-loss breaker MaxDrawdown protections
  contract gate                 n/a on an exchange listing: choose liquid pairs

Requires Cody installed in the freqtrade environment:  pip install -e /path/to/Cody
Run in paper mode only (dry_run: true) until it has a track record.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, stoploss_from_absolute

from cody.config import Config
from cody.integrations.ohlcv_features import add_gambler_features
from cody.portfolio import fixed_fraction_size
from cody.signals import gambler_entry, gambler_score


def _load_cody_config() -> Config:
    path = os.environ.get("CODY_CONFIG")
    if path:
        return Config.load(path)
    default = Path(__file__).resolve().parents[2] / "config" / "default.yaml"
    return Config.load(default) if default.exists() else Config()


CODY = _load_cody_config()
_R = CODY.risk
_CANDLE_S = 300  # 5m


class CodyGambler(IStrategy):
    INTERFACE_VERSION = 3
    can_short = False
    timeframe = "5m"
    startup_candle_count = 288  # 24h of 5m candles for the volume baseline
    process_only_new_candles = True

    minimal_roi = {"0": _R.take_profit_pct}
    # Hard floor; custom_stoploss tightens it (never loosens).
    stoploss = -_R.stop_loss_pct
    use_custom_stoploss = True
    trailing_stop = False
    use_exit_signal = False

    @property
    def protections(self):
        cooldown_candles = max(1, int(_R.consecutive_loss_cooldown_s // _CANDLE_S))
        return [
            {   # consecutive-loss breaker
                "method": "StoplossGuard",
                "lookback_period_candles": 288,
                "trade_limit": _R.consecutive_loss_limit,
                "stop_duration_candles": cooldown_candles,
                "only_per_pair": False,
            },
            {   # drawdown breaker
                "method": "MaxDrawdown",
                "lookback_period_candles": 288 * 30,
                "trade_limit": 1,
                "stop_duration_candles": 12,
                "max_allowed_drawdown": _R.drawdown_halt_pct,
            },
            {   # daily-loss breaker
                "method": "MaxDrawdown",
                "lookback_period_candles": 288,
                "trade_limit": 1,
                "stop_duration_candles": 288,
                "max_allowed_drawdown": _R.daily_loss_halt_pct,
            },
        ]

    # -- signals ---------------------------------------------------------
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        add_gambler_features(dataframe, self.timeframe)
        dataframe["cody_score"] = gambler_score(
            dataframe["buy_pressure"], dataframe["volume_surge"],
            dataframe["change_5m"])
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        signal = gambler_entry(
            dataframe["buy_pressure"], dataframe["volume_surge"],
            dataframe["change_5m"], None, CODY.gambler, check_age=False)
        dataframe.loc[signal & (dataframe["volume"] > 0),
                      ["enter_long", "enter_tag"]] = (1, "cody_gambler")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        return dataframe

    # -- sizing: fixed fraction of the current book ------------------------
    def custom_stake_amount(self, pair: str, current_time: datetime,
                            current_rate: float, proposed_stake: float,
                            min_stake: float | None, max_stake: float,
                            leverage: float, entry_tag: str | None, side: str,
                            **kwargs) -> float:
        equity = self.wallets.get_total_stake_amount() if self.wallets else 0.0
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        liquidity = float(df["liquidity_usd"].iloc[-1]) if len(df) else 0.0
        stake = fixed_fraction_size(
            equity=equity,
            risk_per_trade_pct=_R.risk_per_trade_pct,
            max_position_pct=_R.max_position_pct,
            liquidity_usd=liquidity,
            max_liquidity_frac=_R.max_liquidity_frac,
        )
        if min_stake and stake < min_stake:
            return 0.0  # too small to trade honestly: skip, do not size up
        return min(stake, max_stake)

    # -- exposure gate ---------------------------------------------------
    def confirm_trade_entry(self, pair: str, order_type: str, amount: float,
                            rate: float, time_in_force: str,
                            current_time: datetime, entry_tag: str | None,
                            side: str, **kwargs) -> bool:
        equity = self.wallets.get_total_stake_amount() if self.wallets else 0.0
        if equity <= 0:
            return False
        open_stake = sum(t.stake_amount for t in Trade.get_open_trades())
        return (open_stake + amount * rate) / equity <= _R.max_gross_exposure_pct

    # -- exits -----------------------------------------------------------
    def custom_stoploss(self, pair: str, trade: Trade, current_time: datetime,
                        current_rate: float, current_profit: float,
                        after_fill: bool, **kwargs) -> float | None:
        """Cody's exit rule: fixed stop, plus a trailing stop that arms once
        the trade has been in profit."""
        entry = trade.open_rate
        stop = entry * (1 - _R.stop_loss_pct)
        peak = trade.max_rate or entry
        if peak > entry:
            stop = max(stop, peak * (1 - _R.trailing_stop_pct))
        return stoploss_from_absolute(stop, current_rate, is_short=False)

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime,
                    current_rate: float, current_profit: float, **kwargs):
        if current_time - trade.open_date_utc >= timedelta(seconds=_R.max_hold_s):
            return "max_hold"
        return None
