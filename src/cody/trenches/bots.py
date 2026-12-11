"""The seven bots: who pays each one, its exact rules, and where it breaks.

Five come straight from the "One Person AI Hedge Fund" bot cards (Trend Rider,
Dip Buyer, Funding Hunter, Squeeze Breaker, Rotator). Breakout Scout is the
"Market Scout" prompt's 20-bar breakout. Wick Catcher is the "liquidation-wick
buys" challenger from the same bench. Where a card is silent (shorts, time
stops), the addition is marked EXTENSION and is a hypothesis to be tested, not
evidence.

Each bot only *proposes*. It returns where it would enter, where its stop and
target sit, when its exit rule fires, and how strong the setup looks. Whether a
proposal becomes an order, and at what size, is decided by the risk layer and
the learning loop, never by the bot.

All rules are evaluated at a bar's close using closed bars only, and fill at
the next bar's open ("decide on bar N, trade on bar N+1").
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

from .context import Ctx
from .indicators import (atr, bollinger, rolling_max, rolling_median,
                         rolling_min, rsi, shift, sma)


@dataclass
class EntryTable:
    """Sparse entry proposals, sorted by time."""
    t: np.ndarray
    j: np.ndarray
    side: np.ndarray       # +1 long, -1 short
    stop: np.ndarray
    target: np.ndarray     # NaN = no fixed target
    strength: np.ndarray   # 0..1, how clean the setup looks
    atr: np.ndarray        # ATR at the signal (chase gate, trailing)

    def __len__(self) -> int:
        return len(self.t)


@dataclass
class BotSignals:
    name: str
    entries: EntryTable
    exit_long: np.ndarray | None = None    # [T, N] bool, rule exit at the close
    exit_short: np.ndarray | None = None
    trail_atr: np.ndarray | None = None    # [T, N] ATR the trailing stop uses
    trail_mult: float = 0.0                # 0 = no trailing stop
    trail_after_r: float = 0.0             # arm the trail after this profit (R)
    breakeven_r: float = 0.0               # move stop to entry after this (R); 0 = never
    time_stop: int = 0                     # bars; 0 = none


@dataclass
class BotSpec:
    name: str
    title: str
    timeframe: str
    source: str
    who_pays: str
    weak_spot: str
    kill_if: str
    defaults: dict[str, float]
    card: dict
    fn: Callable[[Ctx, Callable[[str], float]], BotSignals]


def _clip01(x: np.ndarray) -> np.ndarray:
    return np.nan_to_num(np.clip(x, 0.0, 1.0), nan=0.0)


def _table(ctx: Ctx, parts: list[tuple]) -> EntryTable:
    """parts: (mask, side, stop, target, strength, atr) on the hourly grid."""
    cols: dict[str, list[np.ndarray]] = {k: [] for k in
                                         ("t", "j", "side", "stop", "target",
                                          "strength", "atr")}
    for mask, side, stop, target, strength, a in parts:
        with np.errstate(all="ignore"):
            ok = (np.asarray(mask, bool) & np.isfinite(stop) & np.isfinite(a)
                  & np.isfinite(ctx.c) & (a > 0)
                  & (side * (ctx.c - stop) > 0))
        t, j = np.nonzero(ok)
        cols["t"].append(t)
        cols["j"].append(j)
        cols["side"].append(np.full(len(t), side, np.int8))
        cols["stop"].append(stop[t, j])
        cols["target"].append(np.full(len(t), np.nan) if target is None
                              else target[t, j])
        cols["strength"].append(_clip01(strength[t, j]))
        cols["atr"].append(a[t, j])
    out = {k: np.concatenate(v) if v else np.empty(0) for k, v in cols.items()}
    order = np.lexsort((-out["strength"], out["t"]))
    return EntryTable(**{k: v[order] for k, v in out.items()})


def _bool(x: np.ndarray) -> np.ndarray:
    return np.nan_to_num(np.asarray(x, dtype=float), nan=0.0) > 0.5


# ==========================================================================
# 1. Trend Rider (4h)
# ==========================================================================

def trend_rider(ctx: Ctx, P) -> BotSignals:
    tf = int(P("tf_hours"))
    end, O, H, L, C, V = ctx.bars(tf)
    n_in, n_out = int(P("entry_bars")), int(P("exit_bars"))
    hi, lo = rolling_max(H, n_in, shift=1), rolling_min(L, n_in, shift=1)
    ma = sma(C, int(P("ma_bars")))
    vavg = shift(sma(V, 20), 1)
    a4 = atr(H, L, C, 14)
    out_lo, out_hi = rolling_min(L, n_out, shift=1), rolling_max(H, n_out, shift=1)
    # Longs pay funding when the crowd is long; skip the most crowded ones.
    fmax = P("funding_max_pctile")
    fp = ctx.funding_pctile(270)[end]
    rank = ctx.rank[end]
    long_top = P("long_top")
    rel = ctx.rel_btc_30d[end] if P("short_weaker_than_btc") > 0 else None
    with np.errstate(all="ignore"):
        vol_ok = V > vavg * P("vol_mult")
        long_ = (C > hi) & (C > ma) & vol_ok
        short = (C < lo) & (C < ma) & vol_ok
        if fmax < 1.0:
            long_ &= ~(fp >= fmax)
            short &= ~(fp <= 1.0 - fmax)
        if long_top > 0:
            long_ &= rank <= long_top
        if rel is not None:              # alts losing to BTC keep bleeding
            short &= rel < 0
        if P("sides") < 0:
            long_ &= False
        elif P("sides") > 0:
            short &= False
        vr = _clip01((V / vavg - 1.0) / 1.0)
        bo_l = _clip01(((C - hi) / a4) / 1.0)
        bo_s = _clip01(((lo - C) / a4) / 1.0)
        x_long, x_short = C < out_lo, C > out_hi
    k = P("stop_atr")
    hr = lambda x: ctx.hourly(x, tf, ffill=False)
    a_h = ctx.hourly(a4, tf, ffill=True)
    trend = ctx.coin_daily_trend
    st_l = (hr(vr) + hr(bo_l) + (trend > 0)) / 3.0
    st_s = (hr(vr) + hr(bo_s) + (trend < 0)) / 3.0
    Ch, Ah = hr(C), hr(a4)
    ent = _table(ctx, [
        (_bool(hr(long_.astype(float))), 1, Ch - k * Ah, None, st_l, Ah),
        (_bool(hr(short.astype(float))), -1, Ch + k * Ah, None, st_s, Ah)])
    return BotSignals("trend_rider", ent,
                      exit_long=_bool(hr(x_long.astype(float))),
                      exit_short=_bool(hr(x_short.astype(float))),
                      trail_atr=a_h, trail_mult=P("trail_atr"))


# ==========================================================================
# 2. Dip Buyer (1h) + Rip Seller mirror
# ==========================================================================

def dip_buyer(ctx: Ctx, P) -> BotSignals:
    c, h, l, a = ctx.c, ctx.h, ctx.l, ctx.atr
    ma_long, ma_mid = sma(c, int(P("ma_bars"))), sma(c, 20)
    r = rsi(c, 14)
    look = int(P("lookback"))
    rmin, rmax = rolling_min(r, look, shift=1), rolling_max(r, look, shift=1)
    with np.errstate(all="ignore"):
        long_ = ((c > ma_long) & (rmin < P("rsi_low")) & (c > shift(h, 1))
                 & (c < ma_mid))
        short = ((c < ma_long) & (rmax > 100 - P("rsi_low")) & (c < shift(l, 1))
                 & (c > ma_mid))
        dip_low, rip_high = rolling_min(l, 6), rolling_max(h, 6)
        stop_l = np.fmax(dip_low - 0.1 * a, c - P("max_stop_atr") * a)
        stop_s = np.fmin(rip_high + 0.1 * a, c + P("max_stop_atr") * a)
        st_l = (_clip01((P("rsi_low") - rmin) / 15) + _clip01((c / ma_long - 1) / 0.1)
                + _clip01((c - shift(h, 1)) / a)) / 3
        st_s = (_clip01((rmax - (100 - P("rsi_low"))) / 15)
                + _clip01((1 - c / ma_long) / 0.1) + _clip01((shift(l, 1) - c) / a)) / 3
        x_long = (r > P("exit_rsi")) | (c >= ma_mid)
        x_short = (r < 100 - P("exit_rsi")) | (c <= ma_mid)
    ent = _table(ctx, [(long_, 1, stop_l, None, st_l, a),
                       (short, -1, stop_s, None, st_s, a)])
    return BotSignals("dip_buyer", ent, exit_long=x_long, exit_short=x_short,
                      time_stop=int(P("time_stop")))


# ==========================================================================
# 3. Funding Hunter (1h, perps)
# ==========================================================================

def funding_hunter(ctx: Ctx, P) -> BotSignals:
    c, h, l, a = ctx.c, ctx.h, ctx.l, ctx.atr
    fr = ctx.funding_rate
    pct = ctx.funding_pctile(int(P("history_events")))
    near = P("near_extreme")
    hi30, lo30 = rolling_max(h, 720), rolling_min(l, 720)
    with np.errstate(all="ignore"):
        crowd_long = c >= hi30 * (1 - near)      # stand-in for "OI at a 30-day high"
        crowd_short = c <= lo30 * (1 + near)
        short = ((pct >= P("pctile")) & (fr >= P("min_rate")) & crowd_long
                 & (c < shift(c, 1)))
        long_ = ((pct <= 1 - P("pctile")) & (fr <= -P("min_rate")) & crowd_short
                 & (c > shift(c, 1)))
        stop_s = np.fmin(rolling_max(h, 12) + 0.1 * a, c + P("max_stop_atr") * a)
        stop_l = np.fmax(rolling_min(l, 12) - 0.1 * a, c - P("max_stop_atr") * a)
        tgt_s = c - P("target_r") * (stop_s - c)
        tgt_l = c + P("target_r") * (c - stop_l)
        st_s = (_clip01((pct - P("pctile")) / (1 - P("pctile")))
                + _clip01(fr / (5 * P("min_rate")))) / 2
        st_l = (_clip01(((1 - P("pctile")) - pct) / (1 - P("pctile")))
                + _clip01(-fr / (5 * P("min_rate")))) / 2
        x_short = pct < P("normal_pctile")
        x_long = pct > 1 - P("normal_pctile")
    ent = _table(ctx, [(long_, 1, stop_l, tgt_l, st_l, a),
                       (short, -1, stop_s, tgt_s, st_s, a)])
    return BotSignals("funding_hunter", ent, exit_long=x_long,
                      exit_short=x_short, time_stop=int(P("time_stop")))


# ==========================================================================
# 4. Squeeze Breaker (1h)
# ==========================================================================

def squeeze_breaker(ctx: Ctx, P) -> BotSignals:
    c, h, l, a, qv = ctx.c, ctx.h, ctx.l, ctx.atr, ctx.qv
    mid, up, lo, w = bollinger(c, 20, 2.0)
    wmin = rolling_min(w, int(P("squeeze_bars")))
    with np.errstate(all="ignore"):
        sq = (w <= wmin * (1 + P("squeeze_tol"))).astype(float)
        sq[np.isnan(wmin)] = np.nan
        recent = rolling_max(sq, int(P("recent_bars")), shift=1) > 0.5
        vavg = shift(sma(qv, 20), 1)
        vol_ok = qv > P("vol_mult") * vavg
        long_ = recent & (c > up) & vol_ok
        short = recent & (c < lo) & vol_ok
        rng_lo, rng_hi = rolling_min(l, 12), rolling_max(h, 12)
        stop_l = np.fmax(rng_lo - 0.1 * a, c - P("max_stop_atr") * a)
        stop_s = np.fmin(rng_hi + 0.1 * a, c + P("max_stop_atr") * a)
        tgt_l = c + P("target_r") * (c - stop_l)
        tgt_s = c - P("target_r") * (stop_s - c)
        vr = _clip01((qv / vavg - P("vol_mult")) / 1.5)
        st_l = (vr + _clip01((c - up) / a)) / 2
        st_s = (vr + _clip01((lo - c) / a)) / 2
        x_long, x_short = c < mid, c > mid
    ent = _table(ctx, [(long_, 1, stop_l, tgt_l, st_l, a),
                       (short, -1, stop_s, tgt_s, st_s, a)])
    return BotSignals("squeeze_breaker", ent, exit_long=x_long,
                      exit_short=x_short, trail_atr=a,
                      trail_mult=P("trail_atr"), trail_after_r=1.0,
                      time_stop=int(P("time_stop")))


# ==========================================================================
# 5. Rotator (daily, weekly rebalance)
# ==========================================================================

def rotator(ctx: Ctx, P) -> BotSignals:
    end, O, H, L, C, V = ctx.bars(24)
    T = ctx.T
    look = int(P("lookback_days"))
    with np.errstate(all="ignore"):
        ret = C / shift(C, look) - 1.0
    ad = atr(H, L, C, 14)
    top_u = int(P("universe_top"))
    rank_v = ctx.rank[end]                     # liquidity rank at each day's close
    elig = (rank_v <= top_u) & np.isfinite(ret)
    import pandas as pd
    r_top = pd.DataFrame(np.where(elig, ret, np.nan)).rank(
        axis=1, ascending=False, method="first").to_numpy()
    r_bot = pd.DataFrame(np.where(elig, ret, np.nan)).rank(
        axis=1, ascending=True, method="first").to_numpy()
    btc_ok = ctx.regime.btc_above_100d[end][:, None]
    monday = (ctx.weekday[end] == 0)[:, None]
    hold, drop = P("hold"), P("drop_rank")
    with np.errstate(all="ignore"):
        long_ = monday & btc_ok & (r_top <= hold)
        short = monday & ~btc_ok & (r_bot <= hold) & (P("short_leg") > 0)
        x_long = ~(r_top <= drop) | ~btc_ok
        x_short = ~(r_bot <= drop) | btc_ok
    k = P("stop_atr")
    hr = lambda x: ctx.hourly(np.asarray(x, float), 24, ffill=False)
    Ch, Ah = hr(C), hr(ad)
    st_l = _clip01(1 - (hr(r_top) - 1) / max(hold, 1))
    st_s = _clip01(1 - (hr(r_bot) - 1) / max(hold, 1))
    ent = _table(ctx, [(_bool(hr(long_)), 1, Ch - k * Ah, None, st_l, Ah),
                       (_bool(hr(short)), -1, Ch + k * Ah, None, st_s, Ah)])
    return BotSignals("rotator", ent, exit_long=_bool(hr(x_long)),
                      exit_short=_bool(hr(x_short)))


# ==========================================================================
# 6. Breakout Scout (1h) - the Market Scout rule
# ==========================================================================

def breakout_scout(ctx: Ctx, P) -> BotSignals:
    c, h, l, a, qv = ctx.c, ctx.h, ctx.l, ctx.atr, ctx.qv
    n = int(P("bars"))
    hi, lo = rolling_max(h, n, shift=1), rolling_max(-l, n, shift=1) * -1
    med = rolling_median(qv, n, shift=1)
    with np.errstate(all="ignore"):
        vol_ok = qv >= P("vol_mult") * med
        long_ = (c > hi) & vol_ok
        short = (c < lo) & vol_ok
        m = P("min_stop_atr") * a
        stop_l = np.fmin(l, c - m)        # the signal bar's low
        stop_s = np.fmax(h, c + m)
        tgt_l = c + P("target_r") * (c - stop_l)
        tgt_s = c - P("target_r") * (stop_s - c)
        vr = _clip01((qv / med - P("vol_mult")) / 2.0)
        rng = (h - l)
        st_l = (vr + _clip01((c - l) / rng)) / 2
        st_s = (vr + _clip01((h - c) / rng)) / 2
    ent = _table(ctx, [(long_, 1, stop_l, tgt_l, st_l, a),
                       (short, -1, stop_s, tgt_s, st_s, a)])
    return BotSignals("breakout_scout", ent, time_stop=int(P("time_stop")))


# ==========================================================================
# 7. Wick Catcher (1h) - liquidation-wick buys
# ==========================================================================

def wick_catcher(ctx: Ctx, P) -> BotSignals:
    o, c, h, l, a, qv = ctx.o, ctx.c, ctx.h, ctx.l, ctx.atr, ctx.qv
    ap = shift(a, 1)
    with np.errstate(all="ignore"):
        rng = h - l
        lower = np.fmin(o, c) - l
        upper = h - np.fmax(o, c)
        vavg = shift(sma(qv, 20), 1)
        big = (rng >= P("range_atr") * ap) & (qv >= P("vol_mult") * vavg)
        long_ = big & (lower >= P("wick_frac") * rng)
        short = big & (upper >= P("wick_frac") * rng)
        stop_l = l - 0.2 * ap
        stop_s = h + 0.2 * ap
        tgt_l = c + P("target_r") * (c - stop_l)
        tgt_s = c - P("target_r") * (stop_s - c)
        st_l = (_clip01((lower / rng - P("wick_frac")) / 0.3)
                + _clip01((qv / vavg - P("vol_mult")) / 5)) / 2
        st_s = (_clip01((upper / rng - P("wick_frac")) / 0.3)
                + _clip01((qv / vavg - P("vol_mult")) / 5)) / 2
    ent = _table(ctx, [(long_, 1, stop_l, tgt_l, st_l, ap),
                       (short, -1, stop_s, tgt_s, st_s, ap)])
    return BotSignals("wick_catcher", ent, time_stop=int(P("time_stop")))


# ==========================================================================
# the cards
# ==========================================================================

def _per_mode(c: int, b: int, t: int) -> dict[str, int]:
    return {"cautious": c, "balanced": b, "trenches": t}


ALL_MODES = ["cautious", "balanced", "trenches"]

BOTS: dict[str, BotSpec] = {
    "trend_rider": BotSpec(
        "trend_rider", "Trend Rider", "4h", "Hedge Fund prompt, bot 1",
        who_pays="Late buyers and slow reactions keep trends running; "
                 "in downtrends, forced sellers and liquidations.",
        weak_spot="Sideways weeks bring many small stop-outs. That is normal; "
                  "the big trends pay for them.",
        kill_if="Its trades stop following through: 3 months of negative R "
                "while BTC trends.",
        defaults={"tf_hours": 4, "entry_bars": 20, "exit_bars": 10,
                  "ma_bars": 200, "vol_mult": 1.0, "stop_atr": 2.0,
                  "trail_atr": 3.0, "funding_max_pctile": 0.8,
                  "long_top": 10, "short_weaker_than_btc": 0,
                  "sides": 0},
        # Switchboard from the 2020-03..2024-09 study (shorts: range +0.33R,
        # trend_down +0.21R, trend_up -0.03R, high_vol -0.07R; longs:
        # trend_up +0.12R, range +0.07R, high_vol -0.15R).
        card={"risk_pct": 0.01, "modes": ALL_MODES, "status": "champion",
              "max_positions": _per_mode(4, 8, 12),
              "universe_top": _per_mode(20, 30, 30),
              "regime": {"trend_up": [1, 0], "range": [0.5, 1],
                         "trend_down": [0, 1], "high_vol": [0, 0]}},
        fn=trend_rider),
    "dip_buyer": BotSpec(
        "dip_buyer", "Dip Buyer (+ Rip Seller)", "1h",
        "Hedge Fund prompt, bot 2 (short mirror: EXTENSION)",
        who_pays="Panic sellers in a healthy trend; in a downtrend, "
                 "short-covering rips that fade.",
        weak_spot="A dip that becomes a crash. The 200-bar filter and a hard "
                  "stop keep that loss small.",
        kill_if="Win rate under 45% over 60 trades: dips are no longer "
                "being bought.",
        defaults={"ma_bars": 200, "rsi_low": 30, "lookback": 4,
                  "exit_rsi": 60, "max_stop_atr": 2.0, "time_stop": 48},
        card={"risk_pct": 0.0075, "modes": [], "status": "graveyard",
              "evidence": "-0.13R/trade over 2,445 trades, negative before costs",
              "max_positions": _per_mode(2, 3, 4),
              "universe_top": _per_mode(10, 20, 30),
              "regime": {"trend_up": [1, 0], "range": [0.5, 0.5],
                         "trend_down": [0, 0.5], "high_vol": [0, 0]}},
        fn=dip_buyer),
    "funding_hunter": BotSpec(
        "funding_hunter", "Funding Hunter", "1h", "Hedge Fund prompt, bot 3",
        who_pays="Over-leveraged traders paying extreme funding to stay "
                 "crowded on one side.",
        weak_spot="Crowds can stay crowded for days. It waits for the price "
                  "to turn and never fades funding alone.",
        kill_if="Extreme funding stops reverting: 40 trades with negative R.",
        defaults={"history_events": 270, "pctile": 0.95, "min_rate": 0.0002,
                  "near_extreme": 0.05, "max_stop_atr": 2.5, "target_r": 2.0,
                  "normal_pctile": 0.6, "time_stop": 96},
        card={"risk_pct": 0.0075, "modes": [], "status": "graveyard",
              "evidence": "-0.06R/trade over 2,559 trades",
              "max_positions": _per_mode(2, 3, 4),
              "universe_top": _per_mode(20, 25, 30),
              "regime": {"trend_up": [1, 1], "range": [1, 1],
                         "trend_down": [1, 1], "high_vol": [0.5, 0.5]}},
        fn=funding_hunter),
    "squeeze_breaker": BotSpec(
        "squeeze_breaker", "Squeeze Breaker", "1h", "Hedge Fund prompt, bot 4",
        who_pays="Range traders caught when calm turns to expansion.",
        weak_spot="Fake breakouts that snap back. The volume filter cuts "
                  "most of them.",
        kill_if="More than 70% of breakouts close back inside within 3 bars.",
        defaults={"squeeze_bars": 120, "squeeze_tol": 0.05, "recent_bars": 6,
                  "vol_mult": 1.5, "max_stop_atr": 3.0, "target_r": 2.5,
                  "trail_atr": 2.0, "time_stop": 72},
        card={"risk_pct": 0.0075, "modes": [], "status": "graveyard",
              "evidence": "-0.06R/trade over 7,454 trades",
              "max_positions": _per_mode(2, 3, 4),
              "universe_top": _per_mode(20, 25, 30),
              "regime": {"trend_up": [1, 1], "range": [1, 1],
                         "trend_down": [0.5, 0.5], "high_vol": [0, 0]}},
        fn=squeeze_breaker),
    "rotator": BotSpec(
        "rotator", "Rotator", "1d", "Hedge Fund prompt, bot 5 (short leg: EXTENSION)",
        who_pays="Flows that keep chasing the strongest coins.",
        weak_spot="Sharp reversals in the leaders. The BTC filter and "
                  "per-coin stops limit the damage.",
        kill_if="Leaders stop leading: 12 weekly rebalances with negative R.",
        defaults={"lookback_days": 30, "hold": 3, "drop_rank": 6,
                  "stop_atr": 3.0, "universe_top": 30, "short_leg": 0},
        card={"risk_pct": 0.01, "modes": ALL_MODES, "status": "champion",
              "max_positions": _per_mode(3, 3, 5),
              "universe_top": _per_mode(30, 30, 30),
              "regime": {"trend_up": [1, 0], "range": [0, 0],
                         "trend_down": [0, 1], "high_vol": [0.5, 0.5]}},
        fn=rotator),
    "breakout_scout": BotSpec(
        "breakout_scout", "Breakout Scout", "1h", "Market Scout prompt "
        "(shorts: EXTENSION)",
        who_pays="Traders who sold the range top and must buy back when "
                 "volume confirms the break.",
        weak_spot="Costs: a 2R target on a one-bar stop is a small move; "
                  "fees eat a large share of it.",
        kill_if="Expectancy after costs below 0 over 100 trades.",
        defaults={"bars": 20, "vol_mult": 1.5, "min_stop_atr": 0.5,
                  "target_r": 2.0, "time_stop": 12},
        card={"risk_pct": 0.0025, "modes": [], "status": "graveyard",
              "evidence": "-0.16R/trade over 30,291 trades, negative before costs",
              "max_positions": _per_mode(2, 3, 5),
              "universe_top": _per_mode(20, 25, 30),
              "regime": {"trend_up": [1, 0.5], "range": [0.5, 0.5],
                         "trend_down": [0.5, 1], "high_vol": [0.5, 0.5]}},
        fn=breakout_scout),
    "wick_catcher": BotSpec(
        "wick_catcher", "Wick Catcher", "1h", "Hedge Fund prompt, challenger "
        "bench: liquidation-wick buys",
        who_pays="Forced liquidations that dump below fair value in minutes "
                 "and get bought back.",
        weak_spot="The first wick of a real crash. The stop sits under the "
                  "wick, so the loss is known in advance.",
        kill_if="Wicks stop recovering: 40 trades with negative R.",
        defaults={"range_atr": 3.0, "wick_frac": 0.6, "vol_mult": 3.0,
                  "target_r": 2.0, "time_stop": 24},
        card={"risk_pct": 0.005, "modes": [], "status": "graveyard",
              "evidence": "about 0R/trade over 1,721 trades: no edge after costs",
              "max_positions": _per_mode(2, 2, 3),
              "universe_top": _per_mode(20, 25, 30),
              "regime": {"trend_up": [1, 0], "range": [1, 0.5],
                         "trend_down": [0.5, 1], "high_vol": [0.5, 0.5]}},
        fn=wick_catcher),
}


def build_signals(ctx: Ctx, cfg) -> dict[str, BotSignals]:
    """Run every enabled bot over the panel."""
    out: dict[str, BotSignals] = {}
    for name, spec in BOTS.items():
        b = cfg.bots.get(name)
        if not b or not b.enabled:
            continue
        P = (lambda bot: (lambda k: float(cfg.param(bot, k))))(name)
        out[name] = spec.fn(ctx, P)
    return out
