"""Scorecards and the proving ground.

Numbers the way funds grade them, not just total return: Sharpe, Sortino,
Calmar, max drawdown, win rate, expectancy in R, profit factor, t-statistic,
plus the tests every bot must pass before real money (Hedge Fund prompt,
section 15): costs x2, out of sample, robustness, luck check, baselines,
bias check, paper.
"""
from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np
import pandas as pd

from .engine import Result

DAY = 24
_N = NormalDist()


# --------------------------------------------------------------------------
# core metrics
# --------------------------------------------------------------------------

def daily_equity(res: Result, t_from: int | None = None,
                 t_to: int | None = None) -> pd.Series:
    t0 = res.t0 if t_from is None else max(res.t0, t_from)
    t1 = res.t1 if t_to is None else min(res.t1, t_to)
    eq = pd.Series(res.equity[t0:t1 + 1],
                   index=pd.to_datetime(res.hours[t0:t1 + 1] * 3600, unit="s",
                                        utc=True)).ffill()
    return eq.resample("1D").last().dropna()


def max_drawdown(x: np.ndarray) -> float:
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    if len(x) == 0:
        return 0.0
    peak = np.maximum.accumulate(x)
    return float(np.max(1 - x / peak))


def curve_stats(res: Result, t_from: int | None = None,
                t_to: int | None = None) -> dict:
    d = daily_equity(res, t_from, t_to)
    if len(d) < 3:
        return {}
    r = d.pct_change().dropna()
    years = max((d.index[-1] - d.index[0]).days / 365.25, 1e-9)
    tot = d.iloc[-1] / d.iloc[0] - 1
    cagr = (d.iloc[-1] / d.iloc[0]) ** (1 / years) - 1 if d.iloc[-1] > 0 else -1.0
    t0 = res.t0 if t_from is None else max(res.t0, t_from)
    t1 = res.t1 if t_to is None else min(res.t1, t_to)
    mdd = max_drawdown(res.equity[t0:t1 + 1])
    sd = r.std()
    dn = r[r < 0]
    dsd = math.sqrt((dn ** 2).mean()) if len(dn) else 0.0
    return {
        "start": str(d.index[0].date()), "end": str(d.index[-1].date()),
        "days": len(d), "start_equity": float(d.iloc[0]),
        "end_equity": float(d.iloc[-1]), "total_return": float(tot),
        "cagr": float(cagr), "max_drawdown": mdd,
        "sharpe": float(r.mean() / sd * math.sqrt(365)) if sd > 0 else 0.0,
        "sortino": float(r.mean() / dsd * math.sqrt(365)) if dsd > 0 else 0.0,
        "calmar": float(cagr / mdd) if mdd > 0 else 0.0,
        "vol_annual": float(sd * math.sqrt(365)),
        "best_day": float(r.max()), "worst_day": float(r.min()),
        "pct_days_up": float((r > 0).mean()),
        "avg_gross_leverage": float(np.nanmean(res.gross[t0:t1 + 1])),
    }


def trade_frame(res: Result) -> pd.DataFrame:
    df = pd.DataFrame(res.trades)
    if len(df):
        df["year"] = df["exit_time"].str[:4]
    return df


def r_stats(r: np.ndarray, pnl: np.ndarray | None = None) -> dict:
    r = np.asarray(r, float)
    n = len(r)
    if n == 0:
        return {"trades": 0}
    m = float(r.mean())
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    wins, losses = r[r > 0], r[r <= 0]
    out = {
        "trades": n, "win_rate": float((r > 0).mean()), "mean_r": m,
        "sum_r": float(r.sum()), "t_stat": m / (sd / math.sqrt(n)) if sd > 0 else 0.0,
        "avg_win_r": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss_r": float(losses.mean()) if len(losses) else 0.0,
        "profit_factor_r": float(wins.sum() / -losses.sum()) if losses.sum() < 0 else float("inf"),
    }
    if pnl is not None:
        out["pnl"] = float(np.sum(pnl))
    return out


def breakdown(df: pd.DataFrame, by: str | list[str]) -> pd.DataFrame:
    if not len(df):
        return pd.DataFrame()
    rows = []
    for key, g in df.groupby(by):
        s = r_stats(g["r"].to_numpy(), g["pnl"].to_numpy())
        s.update(dict(zip([by] if isinstance(by, str) else by,
                          key if isinstance(key, tuple) else (key,))))
        s["fees"] = float(g["fees"].sum())
        s["funding"] = float(g["funding"].sum())
        s["avg_bars"] = float(g["bars"].mean())
        rows.append(s)
    cols = ([by] if isinstance(by, str) else by)
    return pd.DataFrame(rows).set_index(cols)


def btc_hold(res: Result, ctx, t_from: int | None = None,
             t_to: int | None = None) -> dict:
    j = res.symbols.index("BTCUSDT")
    t0 = res.t0 if t_from is None else max(res.t0, t_from)
    t1 = res.t1 if t_to is None else min(res.t1, t_to)
    c = ctx.c[t0:t1 + 1, j]
    eq = res.cfg.start_equity * c / c[0]
    s = pd.Series(eq, index=pd.to_datetime(res.hours[t0:t1 + 1] * 3600, unit="s",
                                           utc=True)).resample("1D").last().dropna()
    r = s.pct_change().dropna()
    years = max((s.index[-1] - s.index[0]).days / 365.25, 1e-9)
    mdd = max_drawdown(eq)
    cagr = (s.iloc[-1] / s.iloc[0]) ** (1 / years) - 1
    return {"total_return": float(s.iloc[-1] / s.iloc[0] - 1), "cagr": float(cagr),
            "max_drawdown": mdd,
            "sharpe": float(r.mean() / r.std() * math.sqrt(365)),
            "calmar": float(cagr / mdd) if mdd > 0 else 0.0}


def summary(res: Result, ctx=None, t_from: int | None = None,
            t_to: int | None = None) -> dict:
    df = trade_frame(res)
    if t_from is not None or t_to is not None:
        lo = res.t0 if t_from is None else t_from
        hi = res.t1 if t_to is None else t_to
        df = df[(df["exit_t"] >= lo) & (df["exit_t"] <= hi)] if len(df) else df
    out = {"curve": curve_stats(res, t_from, t_to)}
    if len(df):
        out["trades"] = r_stats(df["r"].to_numpy(), df["pnl"].to_numpy())
        days = max(out["curve"].get("days", 1), 1)
        out["trades"]["per_day"] = len(df) / days
        out["trades"]["fees"] = float(df["fees"].sum())
        out["trades"]["funding"] = float(df["funding"].sum())
    if ctx is not None:
        out["btc_hold"] = btc_hold(res, ctx, t_from, t_to)
    return out


# --------------------------------------------------------------------------
# luck checks
# --------------------------------------------------------------------------

def deflated_sharpe(sharpe_daily: float, n_obs: int, skew: float, kurt: float,
                    trials: int, trial_sharpe_std: float) -> float:
    """Bailey & Lopez de Prado. Probability the true Sharpe is above what the
    best of `trials` luck-only strategies would show. Sharpes are per-period
    (daily), not annualised."""
    if n_obs < 3 or trials < 1:
        return float("nan")
    emc = 0.5772156649
    if trials > 1:
        z1 = _N.inv_cdf(1 - 1.0 / trials)
        z2 = _N.inv_cdf(1 - 1.0 / (trials * math.e))
        sr0 = trial_sharpe_std * ((1 - emc) * z1 + emc * z2)
    else:
        sr0 = 0.0
    denom = math.sqrt(max(1e-12, 1 - skew * sharpe_daily
                          + (kurt - 1) / 4 * sharpe_daily ** 2))
    return float(_N.cdf((sharpe_daily - sr0) * math.sqrt(n_obs - 1) / denom))


def daily_returns(res: Result, t_from=None, t_to=None) -> np.ndarray:
    return daily_equity(res, t_from, t_to).pct_change().dropna().to_numpy()


def monte_carlo_r(r: np.ndarray, n_paths: int = 2000, horizon: int | None = None,
                  seed: int = 7) -> dict:
    """Bootstrap the trade sequence: how deep can a drawdown in R get by luck
    alone, and what does a bad 20-trade stretch look like (drift alarm)?"""
    r = np.asarray(r, float)
    if len(r) < 20:
        return {}
    rng = np.random.default_rng(seed)
    n = horizon or len(r)
    idx = rng.integers(0, len(r), size=(n_paths, n))
    paths = np.cumsum(r[idx], axis=1)
    peak = np.maximum.accumulate(np.maximum(paths, 0), axis=1)
    dd = (peak - paths).max(axis=1)
    w20 = r[rng.integers(0, len(r), size=(n_paths, 20))].sum(axis=1)
    return {"dd_r_p50": float(np.percentile(dd, 50)),
            "dd_r_p95": float(np.percentile(dd, 95)),
            "sum20_p05": float(np.percentile(w20, 5)),
            "sum20_p50": float(np.percentile(w20, 50)),
            "final_r_p05": float(np.percentile(paths[:, -1], 5))}
