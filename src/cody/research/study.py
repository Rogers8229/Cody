"""In-sample selection, out-of-sample verdict.

1. Fetch real daily bars (ccxt, cached to disk).
2. TRAIN window: run every rule setting on every coin.
3. Pick ONE setting per rule family by its median train Sharpe across coins
   (one setting for all coins: picking per coin would overfit).
4. TEST window: run only the picked settings. These are the numbers that count.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ..desk.data import Bar, fetch_ccxt
from .rules import Result, Rule, buy_and_hold, rule_grid, run_rule

DEFAULT_COINS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT",
                 "ADA/USDT", "DOGE/USDT", "LINK/USDT", "AVAX/USDT", "LTC/USDT"]


def load_bars(symbol: str, since: str, cache_dir: Path, exchange: str,
              public_api_url: str) -> list[Bar]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / (symbol.replace("/", "_") + f"_{since}.json")
    today = datetime.now(timezone.utc).date().isoformat()
    if f.exists():
        d = json.loads(f.read_text())
        if d.get("fetched") == today:
            return [Bar(datetime.fromisoformat(b[0]), *b[1:]) for b in d["bars"]]
    md = fetch_ccxt(exchange, symbol, "1d", 1000, public_api_url, since)
    f.write_text(json.dumps({"fetched": today, "source": "ccxt " + exchange,
                             "bars": [[b.ts.isoformat(), b.open, b.high, b.low,
                                       b.close, b.volume] for b in md.bars]}))
    return md.bars


def _index_on_or_after(bars: list[Bar], day: str) -> int:
    for i, b in enumerate(bars):
        if b.ts.date().isoformat() >= day:
            return i
    raise ValueError(f"no bars on or after {day}")


def run_study(coins: list[str], since: str, split: str, train_start: str,
              cache_dir: Path, exchange: str = "binance",
              public_api_url: str = "", fee_bps: float = 10,
              slippage_bps: float = 5) -> dict:
    data, skipped = {}, {}
    for sym in coins:
        try:
            bars = load_bars(sym, since, cache_dir, exchange, public_api_url)
            i0 = _index_on_or_after(bars, train_start)
            if i0 < 200:
                raise ValueError(f"only {i0} warm-up bars before {train_start}")
            data[sym] = bars
        except Exception as exc:
            skipped[sym] = f"{type(exc).__name__}: {exc}"

    grid = rule_grid()
    hold = buy_and_hold()

    def windows(bars):
        i0 = _index_on_or_after(bars, train_start)
        isplit = _index_on_or_after(bars, split)
        return (i0, isplit - 1), (isplit, len(bars) - 1)

    def run(rule: Rule, sym: str, which: int) -> Result:
        bars = data[sym]
        a, b = windows(bars)[which]
        return run_rule(rule, bars, sym, a, b, fee_bps, slippage_bps)

    # ---- train: everything
    train = {r.name: [run(r, s, 0) for s in data] for r in grid}
    train_hold = [run(hold, s, 0) for s in data]

    # ---- pick one setting per family, by median train Sharpe across coins
    picks: dict[str, Rule] = {}
    for r in grid:
        score = statistics.median(x.sharpe for x in train[r.name])
        best = picks.get(r.family)
        if best is None or score > statistics.median(
                x.sharpe for x in train[best.name]):
            picks[r.family] = r

    # ---- test: only the picks
    test = {r.family: [run(r, s, 1) for s in data] for r in picks.values()}
    test_hold = [run(hold, s, 1) for s in data]

    def summary(rows: list[Result], hold_rows: list[Result]) -> dict:
        beat = sum(r.total_return > h.total_return for r, h in zip(rows, hold_rows))
        return {
            "median_return": statistics.median(r.total_return for r in rows),
            "median_cagr": statistics.median(r.cagr for r in rows),
            "median_sharpe": statistics.median(r.sharpe for r in rows),
            "median_max_dd": statistics.median(r.max_drawdown for r in rows),
            "profitable_coins": sum(r.total_return > 0 for r in rows),
            "beat_hold_coins": beat, "coins": len(rows),
            "median_trades": statistics.median(r.trades for r in rows),
        }

    families = {}
    for fam, rule in picks.items():
        families[fam] = {
            "picked": rule.name, "describe": rule.describe,
            "train": summary(train[rule.name], train_hold),
            "test": summary(test[fam], test_hold),
            "test_by_coin": [r.row() for r in test[fam]],
        }
    any_bars = next(iter(data.values()))
    tr, te = windows(any_bars)
    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exchange": exchange, "coins": list(data), "skipped": skipped,
        "train_window": [any_bars[tr[0]].ts.date().isoformat(),
                         any_bars[tr[1]].ts.date().isoformat()],
        "test_window": [any_bars[te[0]].ts.date().isoformat(),
                        any_bars[te[1]].ts.date().isoformat()],
        "costs": {"fee_bps": fee_bps, "slippage_bps": slippage_bps,
                  "fill": "next day's open"},
        "settings_tried": len(grid),
        "hold": {"train": summary(train_hold, train_hold),
                 "test": summary(test_hold, test_hold),
                 "test_by_coin": [r.row() for r in test_hold]},
        "families": families,
        "all_train": {k: [r.row() for r in v] for k, v in train.items()},
    }


def format_report(res: dict) -> str:
    def pct(x):
        return f"{x * 100:+.1f}%"
    lines = [
        f"Rule study — {len(res['coins'])} coins on {res['exchange']}, daily bars",
        f"train {res['train_window'][0]} → {res['train_window'][1]}  |  "
        f"test {res['test_window'][0]} → {res['test_window'][1]}",
        f"costs: {res['costs']['fee_bps']} bps fee + {res['costs']['slippage_bps']}"
        f" bps slippage per side, filled at {res['costs']['fill']}",
        f"{res['settings_tried']} settings tried; one per family picked on TRAIN only",
        "",
        f"{'rule (picked setting)':34} {'TEST med ret':>12} {'CAGR':>7} "
        f"{'Sharpe':>6} {'maxDD':>6} {'profit':>7} {'>hold':>6}  | train Sharpe",
        "-" * 104,
    ]
    rows = sorted(res["families"].items(),
                  key=lambda kv: -kv[1]["test"]["median_sharpe"])
    h = res["hold"]
    for fam, f in [("hold", {"picked": "hold()", "train": h["train"],
                             "test": h["test"]})] + rows:
        t = f["test"]
        lines.append(
            f"{f['picked']:34} {pct(t['median_return']):>12} "
            f"{pct(t['median_cagr']):>7} {t['median_sharpe']:6.2f} "
            f"{t['median_max_dd']:6.0%} {t['profitable_coins']:>3}/{t['coins']:<3} "
            f"{t['beat_hold_coins']:>3}/{t['coins']:<2}  | {f['train']['median_sharpe']:.2f}")
    if res["skipped"]:
        lines.append("skipped: " + "; ".join(f"{k} ({v[:60]})"
                                             for k, v in res["skipped"].items()))
    return "\n".join(lines)
