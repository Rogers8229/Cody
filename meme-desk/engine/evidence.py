"""Lane A evidence per the quant exam. Every number here is labelled BACKTEST.

- No lookahead: signals on closed bars; entry is a limit order filled on a LATER bar.
- Walk-forward: 180-day train window picks params from each setup's grid by train PF (the train window is used),
  the next unseen 60-day window is tested, then roll 60 days.
- Costs: Alpaca tier-1 taker fee each side + half-spread from live quotes; every test at 1x and 2x.
- 1,000 Monte Carlo reshuffles of OOS trade order (worst-5% drawdown) and 20 random start dates.
- Baselines per test window: hold Lane A coins equal-weight, hold SOL. Both return and max drawdown.
- Survivorship: Alpaca only serves coins it lists today; delisted meme coins are MISSING from this test.
"""
from __future__ import annotations

import datetime as dt
import json
import random
from pathlib import Path
from statistics import mean, median

from . import regime as rg
from .signals import SETUPS, SIGNAL_FN, Costs, find_retest, simulate_trade
from .util import parse_ts

TRAIN_DAYS, TEST_DAYS = 180, 60
REGIME_VARIANTS = ["none", "freefall", "nervous_half", "sma30", "all"]


def load_bars(path: Path) -> list[dict]:
    rows = json.loads(Path(path).read_text())
    return [{"t": r["t"], "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]), "c": float(r["c"]),
             "v": float(r["v"])} for r in rows]


def pf(rs):
    g = sum(r for r in rs if r > 0)
    l = -sum(r for r in rs if r < 0)
    return float("inf") if l == 0 and g > 0 else (g / l if l > 0 else 0.0)


def trades_for(bars, setup, params, costs, max_bars=12, tol=0.003, time_bars=168):
    fn = SIGNAL_FN[setup]
    out = []
    i = 0
    busy_until = -1
    while i < len(bars) - 2:
        if i <= busy_until:
            i += 1
            continue
        lvl = fn(bars, i, params)
        if lvl is None:
            i += 1
            continue
        status, r, stop = find_retest(bars, i, lvl, max_bars, tol)
        if status != "retest":
            i = (r or i) + 1
            continue
        tr = simulate_trade(bars, r, lvl, stop, costs, time_bars=time_bars)
        if tr is None:
            i = r + 1
            continue
        tr["signal_t"] = bars[i]["t"]
        out.append(tr)
        busy_until = tr["exit_idx"]
        i = tr["exit_idx"] + 1
    return out


def regime_lookup(btc):
    """Per bar: (confirmed regime label, close above SMA of last 30 completed daily closes). No lookahead."""
    times = [b["t"] for b in btc]
    closes = [b["c"] for b in btc]
    labs = rg.confirmed_labels(rg.raw_labels(closes))
    out = {}
    done_days: list[float] = []
    cur_day, cur_close = None, None
    for i, t in enumerate(times):
        d = t[:10]
        if cur_day is not None and d != cur_day:
            done_days.append(cur_close)
        cur_day, cur_close = d, closes[i]
        sma = (closes[i] > sum(done_days[-30:]) / 30.0) if len(done_days) >= 30 else None
        out[t] = (labs[i], sma)
    return out


def _last_hour_of(t: str, tf: int) -> str:
    """The regime is read on the LAST hourly bar inside a tf-hour signal bar (known when that bar closes)."""
    if tf == 1:
        return t
    return (parse_ts(t) + dt.timedelta(hours=tf - 1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def apply_regime(trades, reg, variant, tf=1):
    kept = []
    for tr in trades:
        lab, sma = reg.get(_last_hour_of(tr["signal_t"], tf), (None, None))
        w = 1.0
        if variant in ("freefall", "all") and lab == "FREE_FALL":
            continue
        if variant in ("sma30", "all") and sma is False:
            continue
        if variant in ("nervous_half", "all") and lab == "NERVOUS":
            w = 0.5
        if lab is None and variant != "none":
            continue  # warm-up: regime unknown -> no trade when a regime rule is on
        kept.append(dict(tr, w=w))
    return kept


def equity_path(rs_w, risk=0.005):
    eq, peak, dd = 1.0, 1.0, 0.0
    for r, w in rs_w:
        eq *= 1 + risk * w * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    return eq - 1, dd


def hold_stats(series_list, t0, t1):
    rets, dds = [], []
    for bars in series_list:
        seg = [b["c"] for b in bars if t0 <= b["t"] < t1]
        if len(seg) < 24:
            continue
        rets.append(seg[-1] / seg[0] - 1)
        peak, dd = seg[0], 0.0
        for c in seg:
            peak = max(peak, c)
            dd = max(dd, 1 - c / peak)
        dds.append(dd)
    if not rets:
        return None
    return mean(rets), mean(dds)


def to_hours(bars: list[dict], hours: int) -> list[dict]:
    """Aggregate hourly bars into completed `hours`-hour bars aligned to UTC midnight (no partial last bar)."""
    if hours == 1:
        return bars
    out, cur, key = [], None, None
    for b in bars:
        h = int(b["t"][11:13])
        k = b["t"][:11] + f"{h - h % hours:02d}"
        if k != key:
            if cur and cur["_n"] == hours:
                out.append({k2: v for k2, v in cur.items() if k2 != "_n"})
            key = k
            cur = {"t": k + ":00:00Z", "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"], "_n": 1}
        else:
            cur["h"], cur["l"] = max(cur["h"], b["h"]), min(cur["l"], b["l"])
            cur["c"], cur["v"], cur["_n"] = b["c"], cur["v"] + b["v"], cur["_n"] + 1
    if cur and cur["_n"] == hours:
        out.append({k2: v for k2, v in cur.items() if k2 != "_n"})
    return out


def run(data_dir: str, symbols: list[str], half_spreads: dict[str, float], fee: float = 0.0025,
        seed: int = 7, min_ev: float = 0.10, fee_entry: float = 0.0015, timeframes=(1, 4)) -> dict:
    """fee = taker fee (exits); fee_entry = maker fee (the resting limit entry). Both doubled in the 2x test."""
    hourly = {s: load_bars(Path(data_dir) / f"{s.replace('/', '_')}.json") for s in symbols}
    out = None
    for tf in timeframes:
        part = _run_tf({s: to_hours(b, tf) for s, b in hourly.items()}, data_dir, symbols, half_spreads, fee,
                       fee_entry, seed, min_ev, tf)
        if out is None:
            out = part
        else:
            out["results"] += part["results"]
    out["timeframes_hours"] = list(timeframes)
    out["fees"] = {"entry_maker": fee_entry, "exit_taker": fee}
    return out


def _run_tf(data, data_dir, symbols, half_spreads, fee, fee_entry, seed, min_ev, tf) -> dict:
    btc = load_bars(Path(data_dir) / "BTC_USD.json")
    sol = load_bars(Path(data_dir) / "SOL_USD.json")
    reg = regime_lookup(btc)
    start = min(parse_ts(b[0]["t"]) for b in data.values())
    end = max(parse_ts(b[-1]["t"]) for b in data.values())
    windows = []
    t = start + dt.timedelta(days=TRAIN_DAYS)
    while t + dt.timedelta(days=TEST_DAYS) <= end:
        windows.append((t - dt.timedelta(days=TRAIN_DAYS), t, t + dt.timedelta(days=TEST_DAYS)))
        t += dt.timedelta(days=TEST_DAYS)
    fmt = lambda x: x.strftime("%Y-%m-%dT%H:%M:%SZ")
    results = []
    rnd = random.Random(seed)
    for setup_name, setup in SETUPS.items():
        all_trades = {}
        for mult in (1, 2):
            for pi, params in enumerate(setup.grid):
                ts = []
                for s, bars in data.items():
                    c = Costs(fee=fee * mult, slip=half_spreads.get(s, 0.003) * mult, fee_entry=fee_entry * mult)
                    for tr in trades_for(bars, setup_name, params, c, time_bars=max(1, 168 // tf)):
                        ts.append(dict(tr, symbol=s))
                all_trades[(mult, pi)] = sorted(ts, key=lambda x: x["t"])
        for variant in REGIME_VARIANTS:
            name = setup_name if tf == 1 else f"{setup_name}_{tf}h"
            row = {"setup": name, "base_setup": setup_name, "timeframe_hours": tf, "version": setup.version,
                   "regime_rule": variant, "label": "BACKTEST"}
            for mult in (1, 2):
                oos, wins_vs_hold, per_window = [], 0, []
                for (a, b, c) in windows:
                    best_pi, best_pf = 0, -1.0
                    for pi in range(len(setup.grid)):
                        tr = [x for x in apply_regime(all_trades[(mult, pi)], reg, variant, tf)
                              if fmt(a) <= x["t"] < fmt(b)]
                        if len(tr) >= 10 and pf([x["r"] * x["w"] for x in tr]) > best_pf:
                            best_pi, best_pf = pi, pf([x["r"] * x["w"] for x in tr])
                    test = [x for x in apply_regime(all_trades[(mult, best_pi)], reg, variant, tf)
                            if fmt(b) <= x["t"] < fmt(c)]
                    oos += test
                    sret, sdd = equity_path([(x["r"], x["w"]) for x in test])
                    hc = hold_stats(list(data.values()), fmt(b), fmt(c))
                    hs = hold_stats([sol], fmt(b), fmt(c))
                    beat = bool(hc and hs and sret > hc[0] and sret > hs[0] and sdd < hc[1] and sdd < hs[1])
                    wins_vs_hold += beat
                    per_window.append({"test_from": fmt(b)[:10], "params": setup.grid[best_pi], "n": len(test),
                                       "ret": round(sret, 4), "dd": round(sdd, 4),
                                       "hold_coins_ret": round(hc[0], 4) if hc else None,
                                       "hold_sol_ret": round(hs[0], 4) if hs else None, "beat_both": beat})
                rs = [x["r"] * x["w"] for x in oos]
                key = f"x{mult}"
                row[key] = {
                    "n": len(rs), "win": round(sum(r > 0 for r in rs) / len(rs), 3) if rs else 0.0,
                    "pf": round(pf(rs), 3) if rs else 0.0, "ev_r": round(mean(rs), 3) if rs else 0.0,
                    "median_r": round(median(rs), 3) if rs else 0.0, "worst_r": round(min(rs), 3) if rs else 0.0,
                    "mae_med": round(median(x["mae_r"] for x in oos), 3) if oos else 0.0,
                    "mfe_med": round(median(x["mfe_r"] for x in oos), 3) if oos else 0.0,
                    "windows": len(windows), "beat_hold_windows": wins_vs_hold,
                }
                if mult == 2:
                    row["per_window"] = per_window
                    dds = []
                    for _ in range(1000):
                        sh = rs[:]
                        rnd.shuffle(sh)
                        dds.append(equity_path([(r, 1.0) for r in sh])[1])
                    dds.sort()
                    row["mc_worst5_dd"] = round(dds[int(0.95 * len(dds)) - 1], 4) if rs else 0.0
                    starts = []
                    for _ in range(20):
                        k = rnd.randrange(0, max(1, len(oos)))
                        sub = rs[k:]
                        starts.append(round(pf(sub), 3) if sub else 0.0)
                    row["random_start_pf"] = {"min": min(starts), "median": median(starts), "max": max(starts)}
            x2 = row["x2"]
            reasons = []
            if not x2["pf"] > 1.3:
                reasons.append(f"OOS PF {x2['pf']} <= 1.3")
            if x2["n"] < 40:
                reasons.append(f"OOS trades {x2['n']} < 40")
            if x2["ev_r"] < min_ev:
                reasons.append(f"EV {x2['ev_r']}R < {min_ev}R at 2x costs")
            if x2["beat_hold_windows"] * 2 <= x2["windows"]:
                reasons.append(f"beat both holds in {x2['beat_hold_windows']}/{x2['windows']} windows")
            row["status"] = "PASS" if not reasons else "REJECT"
            row["why"] = reasons
            results.append(row)
    return {"label": "BACKTEST", "symbols": symbols, "half_spreads": half_spreads, "fee_per_side": fee,
            "windows": len(windows), "train_days": TRAIN_DAYS, "test_days": TEST_DAYS,
            "missing": "delisted meme coins (Alpaca serves listed coins only); BONK/WIF history starts 2026-02, "
                       "PEPE/TRUMP 2025-01 on Alpaca", "results": results}


def strategy_book(result: dict) -> dict:
    """Per setup: PASS if any regime variant passes; that variant becomes the live rule."""
    book = {}
    for row in result["results"]:
        cur = book.get(row["setup"])
        entry = {"status": row["status"], "regime_rule": row["regime_rule"], "version": row["version"],
                 "base_setup": row.get("base_setup", row["setup"]), "timeframe_hours": row.get("timeframe_hours", 1),
                 "params": (row.get("per_window") or [{}])[-1].get("params"),
                 "label": "BACKTEST", "n": row["x2"]["n"], "median_r": row["x2"]["median_r"],
                 "worst_r": row["x2"]["worst_r"], "ev_2x": row["x2"]["ev_r"], "oos_pf": row["x2"]["pf"],
                 "t1_rate": row["x2"]["win"], "mc_worst5_dd": row.get("mc_worst5_dd"),
                 "mae_med": row["x2"]["mae_med"], "mfe_med": row["x2"]["mfe_med"], "why": row["why"]}
        if row["status"] == "PASS" and (cur is None or cur["status"] != "PASS" or row["x2"]["ev_r"] > cur["ev_2x"]):
            book[row["setup"]] = entry
        elif cur is None or (cur["status"] != "PASS" and row["x2"]["ev_r"] > cur["ev_2x"]):
            book[row["setup"]] = entry
    return book


def seed_book_if_empty() -> dict:
    """At first start, load the newest committed Lane A evidence (data/evidence_laneA_*.json) into the DB."""
    from . import db
    from .util import code_root
    book = db.get_state("strategy_book")
    if book:
        return book
    files = sorted((code_root() / "data").glob("evidence_laneA_*.json"))
    if not files:
        return {}
    book = strategy_book(json.loads(files[-1].read_text()))
    db.set_state("strategy_book", book)
    return book
