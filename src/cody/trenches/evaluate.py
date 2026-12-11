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


# --------------------------------------------------------------------------
# the proving ground (Hedge Fund prompt, section 15)
# --------------------------------------------------------------------------

def standalone(ctx, bot: str, signals=None, params: dict | None = None,
               start: str | None = None, end: str | None = None,
               costs: float = 1.0, base_cfg=None):
    """One bot alone: every regime, both sides, no learning, no kill switch,
    generous caps. Measures the bot's own edge, not the desk's management."""
    from .bots import BOTS
    from .config import TrenchesConfig
    from .engine import run
    cfg = (base_cfg.copy() if base_cfg is not None
           else TrenchesConfig.preset("trenches", "perps"))
    if start:
        cfg.start = start
    cfg.end = end
    cfg.learn.enabled = False
    cfg.probe_mult = 0.5
    L = cfg.limits
    L.kill_switch_pct, L.daily_loss_pct, L.crisis_pause_hours = 0.35, 0.10, 0
    L.max_heat_pct = L.max_cluster_heat_pct = 0.15
    L.max_positions = 40
    cfg.costs.multiplier = costs
    for name, b in cfg.bots.items():
        b.enabled = name == bot
    b = cfg.bots[bot]
    b.max_positions, b.universe_top = 20, 30
    b.params.update(params or {})
    b.regime = {r: [1, 1] for r in b.regime}
    if signals is None or params:
        P = lambda k: float(cfg.param(bot, k))
        signals = BOTS[bot].fn(ctx, P)
    return run(ctx, cfg, {bot: signals}, record_decisions=False)


def _random_signals(ctx, sig, seed: int, keep_times: bool):
    """Same number of entries, same side mix, same stop distance in ATRs,
    same exits; coins (and times, for intraday bots) drawn at random."""
    import copy
    from .bots import EntryTable
    e = sig.entries
    rng = np.random.default_rng(seed)
    n = len(e)
    if n == 0:
        return sig
    k = np.median(np.abs(ctx.c[e.t, e.j] - e.stop) / e.atr)
    times = e.t if keep_times else rng.choice(np.unique(e.t), size=n)
    rank = ctx.rank[times]
    j = np.empty(n, np.int64)
    for i in range(n):
        live = np.flatnonzero(rank[i] <= 30)
        j[i] = rng.choice(live) if len(live) else e.j[i]
    atr_src = sig.trail_atr if sig.trail_atr is not None else ctx.atr
    a = atr_src[times, j]
    side = rng.permutation(e.side)
    ref = ctx.c[times, j]
    order = np.argsort(times, kind="stable")
    tbl = EntryTable(t=times[order], j=j[order], side=side[order],
                     stop=(ref - side * k * a)[order],
                     target=np.full(n, np.nan), strength=np.full(n, 0.5),
                     atr=a[order])
    out = copy.copy(sig)
    out.entries = tbl
    return out


def attempts_from_log(path: str = "outputs/trenches/research_log.jsonl") -> tuple[int, float]:
    """How many variants were tried (for the luck check), and the spread of
    their daily Sharpe ratios."""
    import json
    from pathlib import Path
    sh = []
    p = Path(path)
    if p.exists():
        for line in p.read_text().splitlines():
            d = json.loads(line)
            if d.get("sharpe") is not None:
                sh.append(d["sharpe"] / math.sqrt(365))
    n = len(sh) + 14  # + the 7 bots x 2 sides of the first raw census
    return n, float(np.std(sh)) if len(sh) > 1 else 0.05


def prove_bot(ctx, bot: str, signals, dev_end: str, holdout_start: str,
              robust: list[tuple[str, float]], seeds: int = 10,
              log_path: str = "outputs/trenches/research_log.jsonl",
              progress=print) -> dict:
    """The eight tests for one bot. Returns each test's numbers and verdict."""
    from .bots import BOTS
    spec = BOTS[bot]
    out: dict = {"bot": bot, "title": spec.title, "tests": {}}
    T = out["tests"]

    def rs(res, t_from=None):
        df = trade_frame(res)
        if t_from is not None and len(df):
            df = df[df["exit_t"] >= t_from]
        return r_stats(df["r"].to_numpy(), df["pnl"].to_numpy()) if len(df) else {"trades": 0}

    from .data import hour_of
    h0 = hour_of(holdout_start) - int(ctx.p.hours[0])
    T["1_reason"] = {"pass": bool(spec.who_pays), "who_pays": spec.who_pays,
                     "kill_if": spec.kill_if}
    progress(f"  {bot}: development run")
    dev = standalone(ctx, bot, signals, end=dev_end)
    d = rs(dev)
    out["development"] = d
    progress(f"  {bot}: costs x2")
    c2 = rs(standalone(ctx, bot, signals, end=dev_end, costs=2.0))
    T["2_costs_x2"] = {"pass": c2.get("mean_r", -1) > 0, "mean_r": c2.get("mean_r"),
                       "trades": c2.get("trades")}
    progress(f"  {bot}: holdout (never used to choose settings)")
    full = standalone(ctx, bot, signals, end=None)
    ho = rs(full, h0)
    T["3_out_of_sample"] = {"pass": ho.get("mean_r", -1) > 0 and ho.get("t_stat", 0) >= 1.0,
                            "holdout_from": holdout_start, **{k: ho.get(k) for k in
                            ("trades", "mean_r", "t_stat", "win_rate", "pnl")}}
    rob = []
    for k, v in robust:
        progress(f"  {bot}: robustness {k}={v}")
        r = rs(standalone(ctx, bot, None, params={k: v}, end=dev_end))
        rob.append({"setting": k, "value": v, "mean_r": r.get("mean_r"),
                    "trades": r.get("trades")})
    share = (sum(1 for x in rob if (x["mean_r"] or 0) > 0) / len(rob)) if rob else 0.0
    T["4_robustness"] = {"pass": share >= 0.7, "share_profitable": share,
                         "neighbours": rob}
    fr = rs(full)
    mc = monte_carlo_r(trade_frame(full)["r"].to_numpy()) if fr.get("trades", 0) >= 20 else {}
    n_trials, sd_trials = attempts_from_log(log_path)
    dr = daily_returns(full)
    if len(dr) > 30 and dr.std() > 0:
        sr = float(dr.mean() / dr.std())
        sk = float(pd.Series(dr).skew())
        ku = float(pd.Series(dr).kurt() + 3)
        dsr = deflated_sharpe(sr, len(dr), sk, ku, n_trials, sd_trials)
    else:
        dsr = float("nan")
    T["5_luck_check"] = {"pass": fr.get("t_stat", 0) >= 2.0 and dsr >= 0.9,
                         "t_stat_full": fr.get("t_stat"), "trades_full": fr.get("trades"),
                         "deflated_sharpe_prob": dsr, "variants_counted": n_trials,
                         "monte_carlo": mc}
    progress(f"  {bot}: random-entry baseline ({seeds} seeds)")
    keep_times = spec.timeframe == "1d"
    rnd = []
    for s in range(seeds):
        rr = rs(standalone(ctx, bot, _random_signals(ctx, signals, s, keep_times),
                           end=dev_end))
        rnd.append(rr.get("mean_r", 0.0))
    pct = float(np.mean(np.array(rnd) < d.get("mean_r", -9)))
    T["6_baseline"] = {"pass": pct >= 0.9, "bot_mean_r": d.get("mean_r"),
                       "random_mean_r_median": float(np.median(rnd)),
                       "random_mean_r_p90": float(np.percentile(rnd, 90)),
                       "beats_share_of_random": pct}
    T["7_bias_check"] = {"pass": None, "how": "tests/test_trenches_lookahead.py "
                         "recomputes every signal on data cut at t and checks nothing changes"}
    T["8_paper"] = {"pass": None, "how": "30+ paper trades close to the backtest "
                    "(python -m cody trenches paper)"}
    decided = [v["pass"] for v in T.values() if v["pass"] is not None]
    out["passed"] = sum(1 for x in decided if x)
    out["decided"] = len(decided)
    out["verdict"] = ("ready for paper trading" if all(decided)
                      else "paper only: failed " + ", ".join(
                          k[2:].replace("_", " ") for k, v in T.items()
                          if v["pass"] is False))
    return out
