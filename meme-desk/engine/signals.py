"""Lane A setups and the retest rule, written once and shared by the backtest and the live Engine.

All functions read CLOSED bars only. A signal on bar i is known after bar i closes; any entry happens later.

RETEST RULE (exact, v1): after a signal with breakout level L on bar i, watch bars i+1 .. i+max_bars.
  - pullback: a bar whose low <= L x (1 + 1%)   (price came back to the level)
  - holds:    that bar's low >= L x (1 - tol) AND its close > L
  - fails:    any watched bar closing below L x (1 - tol) -> candidate dropped (no trade)
The first bar that pulls back and holds is the retest bar r. Entry: a limit order at close[r], placed after r
closes, valid for `fill_wait` bars; filled only if a later bar trades at or below it (never chase).
Stop: min(low of bars i..r) x (1 - 0.2%), nudged off round numbers. T1 = entry + 2R, T2 = entry + 3.5R.
Invalidation: a close below L x (1 - 1%) exits at the next bar's open.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import mean, pstdev


@dataclass
class Setup:
    name: str
    version: str
    grid: list[dict]
    default: dict
    lanes: tuple = ("A",)
    notes: str = ""
    extra: dict = field(default_factory=dict)


def breakout_signal(bars, i, p):
    n = p["lookback"]
    if i < max(n, 20):
        return None
    prior = bars[i - n:i]
    hi = max(b["h"] for b in prior)
    vavg = mean(b["v"] for b in prior)
    if bars[i]["c"] > hi and vavg > 0 and bars[i]["v"] >= p["vol_mult"] * vavg:
        return hi
    return None


def squeeze_signal(bars, i, p):
    if i < 120:
        return None
    rng = lambda seg: max(b["h"] for b in seg) - min(b["l"] for b in seg)
    prior = bars[i - 20:i]
    r20 = rng(prior)
    avg = mean(rng(bars[j - 20:j]) for j in range(i - 100, i, 5))
    if avg > 0 and r20 < p["ratio"] * avg:
        hi = max(b["h"] for b in prior)
        if bars[i]["c"] > hi:
            return hi
    return None


def momentum_signal(bars, i, p):
    if i < 110:
        return None
    r4 = lambda j: bars[j]["c"] / bars[j - 4]["c"] - 1.0 if bars[j - 4]["c"] > 0 else 0.0
    hist = [r4(j) for j in range(i - 100, i)]
    sd = pstdev(hist)
    if sd <= 0:
        return None
    z = (r4(i) - mean(hist)) / sd
    if z > p["z"]:
        return max(b["h"] for b in bars[i - 8:i - 3])  # the high before the 4h burst = the level to retest
    return None


SETUPS = {
    "breakout_retest": Setup("breakout_retest", "1",
                             [{"lookback": 20, "vol_mult": 2.0}, {"lookback": 30, "vol_mult": 2.0},
                              {"lookback": 20, "vol_mult": 2.5}, {"lookback": 30, "vol_mult": 2.5}],
                             {"lookback": 20, "vol_mult": 2.0}),
    "squeeze_expansion": Setup("squeeze_expansion", "1", [{"ratio": 0.4}, {"ratio": 0.3}], {"ratio": 0.4}),
    "momentum": Setup("momentum", "1", [{"z": 2.0}, {"z": 2.5}], {"z": 2.0}),
}
SIGNAL_FN = {"breakout_retest": breakout_signal, "squeeze_expansion": squeeze_signal, "momentum": momentum_signal}


def _off_round(x: float) -> float:
    """Nudge a stop below an obvious round number (stops sit at structure, not at round numbers)."""
    if x <= 0:
        return x
    mag = 10 ** math.floor(math.log10(x))
    for step in (mag, mag / 2, mag / 10):
        if abs(x / step - round(x / step)) < 1e-9:
            return x * 0.999
    return x


def find_retest(bars, i, level, max_bars=12, tol=0.003):
    """Returns ('retest', r, stop) | ('failed', j, None) | ('waiting', None, None)."""
    for j in range(i + 1, min(len(bars), i + 1 + max_bars)):
        b = bars[j]
        if b["c"] < level * (1 - tol):
            return "failed", j, None
        if b["l"] <= level * 1.01 and b["l"] >= level * (1 - tol) and b["c"] > level:
            stop = min(x["l"] for x in bars[i:j + 1]) * 0.998
            stop = min(stop, level * (1 - tol) * 0.999)
            return "retest", j, _off_round(stop)
    if len(bars) >= i + 1 + max_bars:
        return "failed", i + max_bars, None
    return "waiting", None, None


@dataclass
class Costs:
    fee: float               # exit fee per side (taker: stops, targets, time exits), fraction of notional
    slip: float              # per side, fraction of price (half-spread + impact)
    fee_entry: float = -1.0  # entry fee: the resting limit fills as a maker. -1 = same as `fee`

    @property
    def entry_fee(self) -> float:
        return self.fee if self.fee_entry < 0 else self.fee_entry


def simulate_trade(bars, r, level, stop, costs: Costs, fill_wait=2, t1_r=2.0, t2_r=3.5, trail_r=1.5,
                   time_bars=168):
    """Simulate one long from the retest bar r. Conservative: if stop and target touch in the same bar, stop first.
    Returns None if the limit never filled (missed), else a dict with R (after costs), MAE/MFE in R, exit reason."""
    limit = bars[r]["c"]
    entry_idx = None
    for j in range(r + 1, min(len(bars), r + 1 + fill_wait)):
        if bars[j]["l"] <= limit:
            entry_idx = j
            break
    if entry_idx is None:
        return None
    entry = limit * (1 + costs.slip)
    risk = entry - stop
    if risk <= 0:
        return None
    t1, t2 = entry + t1_r * risk, entry + t2_r * risk
    inv = level * 0.99
    qty_left = 1.0
    pnl = -costs.entry_fee * entry  # entry fee per unit (maker: the limit order rested)
    cur_stop = stop
    t1_done = False
    hi = entry
    mae, mfe = 0.0, 0.0
    exit_reason = "open"
    k = entry_idx
    pending_inv = False
    for k in range(entry_idx, min(len(bars), entry_idx + time_bars)):
        b = bars[k]
        if pending_inv:
            px = b["o"] * (1 - costs.slip)
            pnl += qty_left * (px - entry) - costs.fee * px * qty_left
            qty_left = 0
            exit_reason = "invalidation"
            break
        lo_r = (b["l"] - entry) / risk
        hi_r = (b["h"] - entry) / risk
        mae, mfe = min(mae, lo_r), max(mfe, hi_r)
        if b["l"] <= cur_stop:
            px = min(cur_stop, b["o"]) * (1 - costs.slip)   # a gap fills at the first price beyond the stop
            pnl += qty_left * (px - entry) - costs.fee * px * qty_left
            qty_left = 0
            exit_reason = "stop" if not t1_done else "stop_after_t1"
            break
        if not t1_done and b["h"] >= t1:
            px = t1 * (1 - costs.slip)
            pnl += 0.5 * (px - entry) - costs.fee * px * 0.5
            qty_left = 0.5
            t1_done = True
            cur_stop = max(cur_stop, entry)
        if t1_done and b["h"] >= t2:
            px = t2 * (1 - costs.slip)
            pnl += qty_left * (px - entry) - costs.fee * px * qty_left
            qty_left = 0
            exit_reason = "t2"
            break
        hi = max(hi, b["h"])
        if t1_done:
            cur_stop = max(cur_stop, hi - trail_r * risk)
        if b["c"] < inv:
            pending_inv = True
    if qty_left > 0:
        px = bars[k]["c"] * (1 - costs.slip)
        pnl += qty_left * (px - entry) - costs.fee * px * qty_left
        exit_reason = "time" if exit_reason == "open" else exit_reason
    return {"entry_idx": entry_idx, "exit_idx": k, "entry": entry, "stop": stop, "r": pnl / risk,
            "mae_r": mae, "mfe_r": mfe, "exit": exit_reason, "t": bars[entry_idx]["t"]}
