"""Market regime on CLOSED hourly bars only.

Exact rule (v1, tested by QUANT with and without):
- vol24 = stdev of the last 24 hourly log returns; pct = its percentile among the rolling vol24 values of the
  previous 365 days (8,760 bars, needs >= 720 bars of history).
- FREE FALL: 24-bar return <= -5% AND pct >= 90%.
- NERVOUS: vol24 >= 1.5 x vol24 of 24 bars earlier, or pct >= 75%.
- CALM: efficiency ratio over 48 bars (|net move| / sum of |moves|) >= 0.30.
- RANGING: otherwise.
A change is confirmed only after 3 consecutive bars agree.
Trend filter: last close above the simple average of the last 30 completed UTC daily closes.
"""
from __future__ import annotations

import bisect
import math
from statistics import pstdev

LABELS = ("CALM", "RANGING", "NERVOUS", "FREE_FALL")
MIN_BARS = 720


def _vol(rets: list[float]) -> float:
    return pstdev(rets) if len(rets) >= 2 else 0.0


def raw_labels(closes: list[float]) -> list[str | None]:
    n = len(closes)
    lr = [0.0] + [math.log(closes[i] / closes[i - 1]) if closes[i - 1] > 0 and closes[i] > 0 else 0.0
                  for i in range(1, n)]
    vol24 = [None] * n
    for i in range(24, n):
        vol24[i] = _vol(lr[i - 23:i + 1])
    out: list[str | None] = [None] * n
    hist: list[float] = []      # sorted rolling window of past vol24 values
    window: list[float] = []
    absmove = [0.0] * n         # prefix sums of |close[j] - close[j-1]|: O(1) efficiency ratio per bar
    for j in range(1, n):
        absmove[j] = absmove[j - 1] + abs(closes[j] - closes[j - 1])
    for i in range(n):
        v = vol24[i]
        if v is None:
            continue
        if i >= MIN_BARS and len(hist) >= MIN_BARS - 48:
            pct = bisect.bisect_left(hist, v) / len(hist)
            ret24 = closes[i] / closes[i - 24] - 1.0
            prev = vol24[i - 24] if i >= 48 else None
            moves = absmove[i] - absmove[i - 48]
            er = abs(closes[i] - closes[i - 48]) / moves if moves > 0 else 0.0
            if ret24 <= -0.05 and pct >= 0.90:
                out[i] = "FREE_FALL"
            elif (prev and v >= 1.5 * prev) or pct >= 0.75:
                out[i] = "NERVOUS"
            elif er >= 0.30:
                out[i] = "CALM"
            else:
                out[i] = "RANGING"
        bisect.insort(hist, v)
        window.append(v)
        if len(window) > 8760:
            old = window.pop(0)
            del hist[bisect.bisect_left(hist, old)]
    return out


def confirmed_labels(raw: list[str | None], confirm: int = 3) -> list[str | None]:
    out: list[str | None] = []
    cur = None
    run_label, run_len = None, 0
    for lab in raw:
        if lab is None:
            out.append(cur)
            continue
        if lab == run_label:
            run_len += 1
        else:
            run_label, run_len = lab, 1
        if run_len >= confirm and lab != cur:
            cur = lab
        out.append(cur)
    return out


def above_sma30d(times: list[str], closes: list[float], upto: int) -> bool | None:
    """Close at index `upto` above the mean of the last 30 COMPLETED UTC daily closes (no lookahead)."""
    day_close: dict[str, float] = {}
    order: list[str] = []
    cur_day = times[upto][:10]
    for i in range(upto + 1):
        d = times[i][:10]
        if d == cur_day:
            break
        if d not in day_close:
            order.append(d)
        day_close[d] = closes[i]
    if len(order) < 30:
        return None
    sma = sum(day_close[d] for d in order[-30:]) / 30.0
    return closes[upto] > sma


def classify(times: list[str], closes: list[float]) -> dict:
    if len(closes) < MIN_BARS + 24:
        return {"regime": None, "above_sma30d": None, "reason": f"warm-up: {len(closes)} bars < {MIN_BARS + 24}"}
    lab = confirmed_labels(raw_labels(closes))[-1]
    return {"regime": lab, "above_sma30d": above_sma30d(times, closes, len(closes) - 1), "reason": "ok"}
