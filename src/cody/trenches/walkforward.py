"""Walk-forward selection: the honest way to tweak.

Every quarter the desk looks at a fixed menu of configurations, scores each on
the previous 24 months only, and trades the winner for the next 3 months,
which it has not seen. Stitching those unseen quarters together measures the
*tweaking process itself*, so a lucky setting cannot hide in the result. This is
the Adaptive Strategy Lab's champion / challenger loop, run on history.

The menu is declared before the run and every entry is counted as an attempt.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import evaluate as ev
from .engine import Result


@dataclass
class Fold:
    test_start: pd.Timestamp
    test_end: pd.Timestamp
    champion: str
    train_sharpe: float
    test_return: float


def _sharpe(r: pd.Series) -> float:
    r = r.dropna()
    if len(r) < 30 or r.std() == 0:
        return -9.0
    return float(r.mean() / r.std() * math.sqrt(365))


def select(runs: dict[str, Result], first_test: str = "2022-03-01",
           train_months: int = 24, test_months: int = 3,
           end: str | None = None) -> dict:
    rets = pd.DataFrame({k: ev.daily_equity(r).pct_change() for k, r in runs.items()})
    rets = rets.dropna(how="all")
    start = pd.Timestamp(first_test, tz="UTC")
    last = rets.index[-1] if end is None else pd.Timestamp(end, tz="UTC")
    folds: list[Fold] = []
    pieces = []
    t = start
    while t < last:
        t_end = min(t + pd.DateOffset(months=test_months), last + pd.Timedelta(days=1))
        train = rets[(rets.index >= t - pd.DateOffset(months=train_months)) & (rets.index < t)]
        scores = {k: _sharpe(train[k]) for k in rets.columns}
        champ = max(scores, key=scores.get)
        test = rets.loc[(rets.index >= t) & (rets.index < t_end), champ].fillna(0.0)
        pieces.append(test)
        folds.append(Fold(t, t_end, champ, scores[champ], float((1 + test).prod() - 1)))
        t = t_end
    oos = pd.concat(pieces)
    return {"oos_returns": oos, "folds": folds, "menu": list(runs),
            "all_returns": rets}


def stats(r: pd.Series) -> dict:
    r = r.dropna()
    eq = (1 + r).cumprod()
    years = max(len(r) / 365.25, 1e-9)
    mdd = float((1 - eq / eq.cummax()).max())
    cagr = float(eq.iloc[-1] ** (1 / years) - 1)
    return {"start": str(r.index[0].date()), "end": str(r.index[-1].date()),
            "total_return": float(eq.iloc[-1] - 1), "cagr": cagr,
            "max_drawdown": mdd, "sharpe": _sharpe(r),
            "calmar": cagr / mdd if mdd > 0 else 0.0,
            "best_day": float(r.max()), "worst_day": float(r.min())}


# --------------------------------------------------------------------------
# the menu (declared once; every entry is an attempt in the luck check)
# --------------------------------------------------------------------------

MENU_SPEC: list[tuple[str, dict, bool, bool]] = [
    # name, trend_rider params, evidence overrides the map, shorts everywhere
    ("base", {}, False, False),
    ("override", {}, True, False),
    ("weaker", {"short_weaker_than_btc": 1}, False, False),
    ("override+weaker", {"short_weaker_than_btc": 1}, True, False),
    ("shorts_everywhere", {}, False, True),
    ("shorts_everywhere+weaker", {"short_weaker_than_btc": 1}, False, True),
    ("no_longs", {"sides": -1}, False, False),
    ("no_longs+weaker+override", {"sides": -1, "short_weaker_than_btc": 1}, True, False),
    ("override entry15", {"entry_bars": 15}, True, False),
    ("override entry25", {"entry_bars": 25}, True, False),
    ("override trail2.25", {"trail_atr": 2.25}, True, False),
    ("override trail3.75", {"trail_atr": 3.75}, True, False),
]


def menu_config(name: str, mode: str = "trenches", venue: str = "perps"):
    from .config import TrenchesConfig
    spec = {m[0]: m for m in MENU_SPEC}
    if name not in spec:
        raise ValueError(f"unknown menu entry {name!r}; one of {list(spec)}")
    _, params, override, everywhere = spec[name]
    cfg = TrenchesConfig.preset(mode, venue)
    cfg.end = None
    cfg.learn.override_switchboard = override
    cfg.bots["trend_rider"].params.update(params)
    if everywhere:
        for v in cfg.bots["trend_rider"].regime.values():
            v[1] = 1
    return cfg


def run_menu(ctx, mode: str = "trenches", venue: str = "perps", progress=print):
    """Run every menu desk over the whole panel (signals shared where equal)."""
    from .bots import BOTS, build_signals
    from .config import TrenchesConfig
    from .engine import run
    base = build_signals(ctx, TrenchesConfig.preset(mode, venue))
    runs = {}
    for name, params, _, _ in MENU_SPEC:
        cfg = menu_config(name, mode, venue)
        sig = dict(base)
        if params:
            P = lambda k, c=cfg: float(c.param("trend_rider", k))
            sig["trend_rider"] = BOTS["trend_rider"].fn(ctx, P)
        runs[name] = run(ctx, cfg, sig, record_decisions=False)
        if progress:
            s = ev.curve_stats(runs[name])
            progress(f"  {name:28s} CAGR {s['cagr']:+.1%}  worst drop "
                     f"{s['max_drawdown']:.0%}  Sharpe {s['sharpe']:.2f}")
    return runs


def current_champion(runs: dict[str, Result], train_months: int = 24) -> dict:
    """The desk to trade next quarter: best Sharpe over the last 24 months."""
    rets = pd.DataFrame({k: ev.daily_equity(r).pct_change() for k, r in runs.items()})
    end = rets.index[-1]
    train = rets[rets.index > end - pd.DateOffset(months=train_months)]
    scores = {k: _sharpe(train[k]) for k in rets.columns}
    champ = max(scores, key=scores.get)
    return {"champion": champ, "as_of": str(end.date()),
            "train_months": train_months,
            "scores": dict(sorted(scores.items(), key=lambda kv: -kv[1]))}
