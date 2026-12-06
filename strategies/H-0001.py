"""H-0001: buy and hold SPY.

The baseline the operator asked for in Section III, so every gate can be seen
on a strategy whose behavior is known in advance.
"""
import pandas as pd

ID = "H-0001"
HYPOTHESIS = "Holding SPY long on every day earns a positive return."
DATA = "data/SPY.csv"


def signal(bars: pd.DataFrame) -> pd.Series:
    return pd.Series(1.0, index=bars.index)
