import numpy as np
from scipy.stats import norm, skew, kurtosis

def backtest(bars, signal, fee_bps=5, slip_bps=5):
    # signal: +1 long, 0 flat, -1 short, set at close
    pos = signal.shift(1).fillna(0)  # act next open
    r = bars["open"].shift(-1) / bars["open"] - 1
    turnover = pos.diff().abs().fillna(pos.abs())
    cost = turnover * (fee_bps + slip_bps) / 1e4
    return (pos * r - cost).dropna()

def deflated_sharpe(daily, n_trials, sr_var):
    sr, g = daily.mean() / daily.std(), 0.5772
    sr0 = np.sqrt(sr_var) * ((1 - g) * norm.ppf(1 - 1/n_trials)
          + g * norm.ppf(1 - 1/(n_trials * np.e)))
    g3, g4 = skew(daily), kurtosis(daily, fisher=False)
    z = (sr - sr0) * np.sqrt(len(daily) - 1) / np.sqrt(
        1 - g3 * sr + (g4 - 1) / 4 * sr**2)
    return norm.cdf(z)   # gate: >= 0.95
