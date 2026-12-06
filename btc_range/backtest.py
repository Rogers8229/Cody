"""Buy near the bottom of the recent range, sell near the top, stop out if the range breaks lower.

Usage: python btc_range/backtest.py [settings.yaml] [prices.csv]

Signals use only candles that have already closed; trades fill at the next candle's open.
The stop is a resting order: it fills at the stop price, or at the open if price gaps below it.
"""
import csv
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).parent


def load(settings_path, prices_path):
    cfg = yaml.safe_load(Path(settings_path).read_text())
    with open(prices_path) as f:
        bars = [{"time": r["time"], **{k: float(r[k]) for k in ("open", "high", "low", "close")}}
                for r in csv.DictReader(f)]
    return cfg, bars


def run(cfg, bars):
    n, fee = cfg["lookback_candles"], cfg["fee_pct"] / 100
    cash, btc, trades, equity = cfg["budget_usd"], 0.0, [], []
    entry = None  # dict while holding: time, price, cost, stop
    pending = None  # "buy" / "sell" decided on the previous close

    for i, bar in enumerate(bars):
        # 1) fill the order decided at the previous candle's close
        if pending == "buy" and entry is None:
            spend = cash * cfg["position_pct"] / 100
            btc = spend * (1 - fee) / bar["open"]
            cash -= spend
            entry = {**entry_plan, "time": bar["time"], "price": bar["open"], "cost": spend}
        elif pending == "sell" and entry is not None:
            cash, btc = close_trade(trades, entry, bar["time"], bar["open"], btc, cash, fee, "target"), 0.0
            entry = None
        pending = None

        # 2) stop loss during this candle
        if entry is not None and bar["low"] <= entry["stop"]:
            price = min(bar["open"], entry["stop"])
            cash, btc = close_trade(trades, entry, bar["time"], price, btc, cash, fee, "stop"), 0.0
            entry = None

        equity.append(cash + btc * bar["close"])

        # 3) decide on this candle's close, using the range of the previous n candles
        if i < n:
            continue
        window = bars[i - n:i]
        lo, hi = min(b["low"] for b in window), max(b["high"] for b in window)
        width = hi - lo
        where = (bar["close"] - lo) / width * 100 if width else 50  # 0 = range low, 100 = range high
        if entry is None:
            if width / lo * 100 >= cfg["min_range_pct"] and 0 <= where <= cfg["buy_zone_pct"]:
                pending = "buy"
                entry_plan = {"stop": lo * (1 - cfg["stop_below_range_pct"] / 100)}
        elif where >= cfg["sell_zone_pct"]:
            pending = "sell"

    return trades, equity, entry


def close_trade(trades, entry, time, price, btc, cash, fee, reason):
    proceeds = btc * price * (1 - fee)
    trades.append({"entry_time": entry["time"], "entry": entry["price"], "exit_time": time,
                   "exit": price, "reason": reason, "pnl": proceeds - entry["cost"],
                   "pnl_pct": (proceeds / entry["cost"] - 1) * 100})
    return cash + proceeds


def summarize(cfg, bars, trades, equity, open_entry):
    start, end = cfg["budget_usd"], equity[-1]
    peak, max_dd = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / peak * 100)
    wins = [t for t in trades if t["pnl"] > 0]
    hold = start / bars[0]["open"] * bars[-1]["close"]
    print(f"Period:        {bars[0]['time']} -> {bars[-1]['time']} ({len(bars)} four-hour candles)")
    print(f"Budget:        ${start:,.0f}  ->  ${end:,.0f}  ({(end / start - 1) * 100:+.1f}%)")
    print(f"Buy and hold:  ${hold:,.0f}  ({(hold / start - 1) * 100:+.1f}%)")
    print(f"Trades:        {len(trades)}  (won {len(wins)}, "
          f"win rate {len(wins) / len(trades) * 100 if trades else 0:.0f}%)")
    print(f"  by target:   {sum(t['reason'] == 'target' for t in trades)}   "
          f"by stop: {sum(t['reason'] == 'stop' for t in trades)}")
    if trades:
        print(f"  avg win:     {sum(t['pnl_pct'] for t in wins) / max(len(wins), 1):+.1f}%   "
              f"avg loss: {sum(t['pnl_pct'] for t in trades if t['pnl'] <= 0) / max(len(trades) - len(wins), 1):+.1f}%")
    print(f"Worst drop from a peak: {max_dd:.1f}%")
    if open_entry:
        print(f"Still holding: bought {open_entry['time']} at ${open_entry['price']:,.0f}, stop ${open_entry['stop']:,.0f}")


if __name__ == "__main__":
    settings = sys.argv[1] if len(sys.argv) > 1 else HERE / "settings.yaml"
    prices = sys.argv[2] if len(sys.argv) > 2 else HERE / "btc_usd_4h.csv"
    cfg, bars = load(settings, prices)
    trades, equity, open_entry = run(cfg, bars)
    with (HERE / "trades.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["entry_time", "entry", "exit_time", "exit", "reason", "pnl", "pnl_pct"])
        w.writeheader()
        w.writerows({**t, "pnl": round(t["pnl"], 2), "pnl_pct": round(t["pnl_pct"], 2)} for t in trades)
    summarize(cfg, bars, trades, equity, open_entry)
