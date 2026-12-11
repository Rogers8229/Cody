"""The overnight question: deposit $100, sleep, wake up $2,000 richer?

That is +2,000% in 24 hours (equity x21). This module does not argue about it;
it replays every night since 2020 on real hourly data and counts.

Three ways to try, each all-in with leverage L on a perpetual future:

* btc_long      buy BTC at bedtime
* btc_momentum  buy or sell BTC in the direction of its last 24 hours
* hindsight     the single best coin and direction among the top 30 that night,
                chosen *after the fact*. Nobody can do this; it is the ceiling.

Rules: fill at the bedtime hour's open, taker fees on both sides of the full
leveraged position, liquidation when the loss reaches the margin minus a 0.5%
maintenance margin (it fills first if a bar touches both), otherwise close
24 hours later. The goal counts only if it was reached before liquidation.
"""
from __future__ import annotations

import numpy as np

from .context import Ctx
from .data import hour_of


def _nights(o, h, l, c, ts, side, lev, goal_x, fee, maint):
    """All-in nights starting at rows `ts` for one coin and side. Returns the
    ending multiple of the deposit for each night (NaN if no price)."""
    win = ts[:, None] + np.arange(24)
    entry = o[ts]
    H, L = h[win], l[win]
    cost = 2 * fee * lev                          # fees as a share of the deposit
    need = (goal_x - 1 + cost) / lev              # favourable move for the goal
    liq = max(1.0 / lev - maint, 1e-4)            # adverse move that liquidates
    with np.errstate(all="ignore"):
        if side > 0:
            adverse, favour = (entry[:, None] - L) / entry[:, None], (H - entry[:, None]) / entry[:, None]
        else:
            adverse, favour = (H - entry[:, None]) / entry[:, None], (entry[:, None] - L) / entry[:, None]
        liq_hit = np.nan_to_num(adverse, nan=-1) >= liq
        goal_hit = np.nan_to_num(favour, nan=-1) >= need
        first_liq = np.where(liq_hit.any(1), liq_hit.argmax(1), 99)
        first_goal = np.where(goal_hit.any(1), goal_hit.argmax(1), 99)
        move = side * (c[ts + 23] - entry) / entry
        end = np.maximum(0.0, 1.0 + lev * move - cost)
    out = np.where(first_liq <= first_goal,
                   np.where(first_liq < 99, 0.0, end), goal_x)
    out[np.isnan(entry) | np.isnan(c[ts + 23])] = np.nan
    return out


def overnight_odds(ctx: Ctx, start: str = "2020-03-01", bed_hour_utc: int = 4,
                   deposit: float = 100.0, goal_profit: float = 2000.0,
                   leverages=(10, 20, 50, 100, 125), fee: float = 0.0005,
                   maint: float = 0.005) -> dict:
    goal_x = (deposit + goal_profit) / deposit
    t0 = max(0, hour_of(start) - int(ctx.p.hours[0]))
    nights = np.array([t for t in range(max(t0, 25), ctx.T - 24)
                       if ctx.p.hours[t] % 24 == bed_hour_utc])
    j = ctx.p.col("BTCUSDT")
    o, h, l, c = ctx.o, ctx.h, ctx.l, ctx.c
    out: dict = {"deposit": deposit, "goal_profit": goal_profit,
                 "goal_multiple": goal_x, "nights": len(nights),
                 "bed_hour_utc": bed_hour_utc, "methods": {}}
    btc_prev = c[nights - 1, j] / c[nights - 25, j] - 1
    for lev in leverages:
        args = (lev, goal_x, fee, maint)
        long_ = _nights(o[:, j], h[:, j], l[:, j], c[:, j], nights, 1, *args)
        short = _nights(o[:, j], h[:, j], l[:, j], c[:, j], nights, -1, *args)
        best = np.zeros(len(nights))
        for jj in range(ctx.N):
            live = ctx.rank[nights - 1, jj] <= 30
            if not live.any():
                continue
            for s_ in (1, -1):
                x = _nights(o[:, jj], h[:, jj], l[:, jj], c[:, jj], nights, s_, *args)
                best = np.where(live & (np.nan_to_num(x) > best), np.nan_to_num(x), best)
        res = {"btc_long": long_,
               "btc_momentum": np.where(btc_prev >= 0, long_, short),
               "hindsight": best}
        for name, xs in res.items():
            x = xs[~np.isnan(xs)]
            p_goal = float(np.mean(x >= goal_x - 1e-9))
            out["methods"].setdefault(name, {})[str(lev)] = {
                "p_goal": p_goal,
                "p_wiped_out": float(np.mean(x <= 0.0)),
                "median_end": float(np.median(x) * deposit),
                "average_end": float(np.mean(x) * deposit),
                "nights_with_goal": int(np.sum(x >= goal_x - 1e-9)),
                "p_goal_once_in_30_nights": 1 - (1 - p_goal) ** 30,
            }
    return out


def desk_context(res, deposit: float = 100.0, goal_profit: float = 2000.0) -> dict:
    """What the Trenches desk itself does in a day, and the account size its
    average day would need to make the goal."""
    from .evaluate import daily_equity
    d = daily_equity(res)
    r = d.pct_change().dropna().to_numpy()
    mean = float(r.mean())
    return {
        "days": len(r), "best_day": float(r.max()), "worst_day": float(r.min()),
        "p99_day": float(np.percentile(r, 99)), "average_day": mean,
        "days_at_or_above_goal": int(np.sum(r >= goal_profit / deposit)),
        "best_day_on_deposit": float(deposit * r.max()),
        "account_needed_for_goal_on_average_day":
            float(goal_profit / mean) if mean > 0 else float("inf"),
    }
