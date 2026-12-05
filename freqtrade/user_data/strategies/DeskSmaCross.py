"""Desk strategy for freqtrade: the same rule the desk's reference backtest and
replay test. Long when the 20-bar SMA is above the 50-bar SMA, flat otherwise."""
from pandas import DataFrame

from freqtrade.strategy import IStrategy


class DeskSmaCross(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1d"
    can_short = False
    minimal_roi = {"0": 100.0}      # no ROI exit: only the crossover exits
    stoploss = -0.99                # no stop: matches the desk's reference test
    startup_candle_count = 50
    process_only_new_candles = True

    fast = 20
    slow = 50

    def populate_indicators(self, df: DataFrame, metadata: dict) -> DataFrame:
        df["sma_fast"] = df["close"].rolling(self.fast).mean()
        df["sma_slow"] = df["close"].rolling(self.slow).mean()
        return df

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        df.loc[df["sma_fast"] > df["sma_slow"], "enter_long"] = 1
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        df.loc[df["sma_fast"] <= df["sma_slow"], "exit_long"] = 1
        return df
