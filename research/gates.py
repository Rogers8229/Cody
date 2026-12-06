"""The seven gates of Table IV, computed the same way for every strategy.

Usage:  python -m research.gates strategies/<id>.py

Every run is a trial. It is appended to journal/trials.jsonl, and N for the
deflated Sharpe ratio is the number of lines in that file. The verdict for the
strategy is written to journal/<id>.json. This script never writes to
registry/: approving a strategy is the Validator's job.

A strategy file defines:
    ID          "H-0001"
    HYPOTHESIS  one sentence in plain English
    DATA        path of a bar file in data/ (date, open, high, low, close, volume)
    signal(bars) -> pd.Series of +1 / 0 / -1, one value per bar, set at the close
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from research.backtest import backtest, deflated_sharpe

ROOT = Path(__file__).resolve().parent.parent
TRADING_DAYS = 252

# Pass rules of Table IV.
MIN_ROUND_TRIPS = 100
COST_MULTIPLE = 2
HOLDOUT_FRAC = 0.30
HOLDOUT_MIN_SHARPE = 0.5
WF_WINDOWS = 6
WF_MIN_PROFITABLE = 5
MIN_T = 3.0
MIN_DSR = 0.95
FEE_BPS = 5
SLIP_BPS = 5


def load_bars(path: Path) -> pd.DataFrame:
    bars = pd.read_csv(path, index_col=0, parse_dates=True)
    bars.columns = [c.lower() for c in bars.columns]
    return bars.sort_index()


def load_strategy(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name in ("ID", "HYPOTHESIS", "DATA", "signal"):
        if not hasattr(mod, name):
            raise ValueError(f"{path} does not define {name}")
    return mod


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sharpe(daily: pd.Series) -> float:
    """Annualized Sharpe ratio, eq. (1)."""
    sd = daily.std()
    return float(np.sqrt(TRADING_DAYS) * daily.mean() / sd) if sd > 0 else 0.0


def total_return(daily: pd.Series) -> float:
    return float((1 + daily).prod() - 1)


def positions(signal: pd.Series) -> pd.Series:
    """The position held on each bar: the same rule as backtest()."""
    return signal.shift(1).fillna(0)


def round_trips(signal: pd.Series) -> int:
    """Count closed trades: every bar where an open position is closed or reversed."""
    pos = np.sign(positions(signal))
    prev = pos.shift(1).fillna(0)
    return int(((prev != 0) & (pos != prev)).sum())


def lookahead_test(strategy, bars: pd.DataFrame, n_cuts: int = 20) -> tuple[bool, str]:
    """Shift test: the signal at bar t must not change when bars after t are removed."""
    full = strategy.signal(bars).reindex(bars.index).fillna(0)
    bad = set(np.unique(full.values)) - {-1.0, 0.0, 1.0}
    if bad:
        return False, f"signal values outside -1/0/+1: {sorted(bad)[:3]}"
    start = min(TRADING_DAYS, len(bars) // 2)
    for k in np.unique(np.linspace(start, len(bars) - 1, n_cuts).astype(int)):
        part = strategy.signal(bars.iloc[:k]).reindex(bars.index[:k]).fillna(0)
        if not np.allclose(part.values, full.iloc[:k].values):
            first = bars.index[:k][~np.isclose(part.values, full.iloc[:k].values)][0]
            return False, f"signal on {first.date()} changes when later bars are removed"
    return True, f"signal unchanged at {n_cuts} cut points"


def read_trials(journal: Path) -> list[dict]:
    ledger = journal / "trials.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]


def selection_bias(daily: pd.Series, past_trials: list[dict]) -> tuple[float, int, float]:
    """Deflated Sharpe ratio, eq. (4), with N and the variance of Sharpe ratios from the journal."""
    sr_day = float(daily.mean() / daily.std())
    srs = [t["sr_daily"] for t in past_trials] + [sr_day]
    n = len(srs)
    if n < 2:
        # One trial: nothing to deflate, so SR0 = 0. Two trials with zero
        # variance gives exactly that through the same function.
        return float(deflated_sharpe(daily, 2, 0.0)), n, 0.0
    sr_var = float(np.var(srs, ddof=1))
    return float(deflated_sharpe(daily, n, sr_var)), n, sr_var


def gate(name: str, value, passed: bool, rule: str) -> dict:
    return {"gate": name, "value": value, "rule": rule, "result": "PASS" if passed else "FAIL"}


def run_gates(strategy_path: Path, journal: Path, author: str = "validator") -> dict:
    strategy_path = Path(strategy_path).resolve()
    journal = Path(journal)
    strategy = load_strategy(strategy_path)
    data_path = ROOT / strategy.DATA if not Path(strategy.DATA).is_absolute() else Path(strategy.DATA)
    bars = load_bars(data_path)
    sig = strategy.signal(bars).reindex(bars.index)

    daily = backtest(bars, sig, FEE_BPS, SLIP_BPS)
    daily_2x = backtest(bars, sig, FEE_BPS * COST_MULTIPLE, SLIP_BPS * COST_MULTIPLE)
    years = len(daily) / TRADING_DAYS
    sr = sharpe(daily)

    split = int(len(daily) * (1 - HOLDOUT_FRAC))
    held = daily.iloc[split:]
    windows = np.array_split(daily, WF_WINDOWS)
    wf = [total_return(w) for w in windows]
    t_stat = sr * np.sqrt(years)
    past = read_trials(journal)
    dsr, n_trials, sr_var = selection_bias(daily, past)
    la_ok, la_note = lookahead_test(strategy, bars)
    trips = round_trips(sig)

    gates = [
        gate("no-look-ahead", la_note, la_ok, "shift test passes"),
        gate("sample-size", trips, trips >= MIN_ROUND_TRIPS, f">= {MIN_ROUND_TRIPS} round trips"),
        gate("costs", round(total_return(daily_2x), 4), total_return(daily_2x) > 0,
             f"profitable at {COST_MULTIPLE}x fees and slippage"),
        gate("unseen-data", round(sharpe(held), 3), sharpe(held) >= HOLDOUT_MIN_SHARPE,
             f"Sharpe >= {HOLDOUT_MIN_SHARPE} on last {HOLDOUT_FRAC:.0%}"),
        gate("walk-forward", f"{sum(r > 0 for r in wf)} of {WF_WINDOWS}",
             sum(r > 0 for r in wf) >= WF_MIN_PROFITABLE,
             f"profitable in {WF_MIN_PROFITABLE} of {WF_WINDOWS} windows"),
        gate("significance", round(float(t_stat), 3), t_stat > MIN_T, f"t > {MIN_T}"),
        gate("selection-bias", round(dsr, 4), dsr >= MIN_DSR, f"DSR >= {MIN_DSR}"),
    ]
    failed = next((g["gate"] for g in gates if g["result"] == "FAIL"), None)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    verdict = {
        "id": strategy.ID,
        "author": author,
        "hypothesis": strategy.HYPOTHESIS,
        "inputs": [str(strategy.DATA), str(strategy_path.relative_to(ROOT))
                   if strategy_path.is_relative_to(ROOT) else str(strategy_path)],
        "hashes": {"data": sha256(data_path), "strategy": sha256(strategy_path)},
        "period": [str(daily.index[0].date()), str(daily.index[-1].date())],
        "cutoff_date": str(daily.index[split].date()),
        "stats": {
            "sharpe": round(sr, 3), "years": round(years, 2),
            "total_return": round(total_return(daily), 4),
            "total_return_2x_costs": round(total_return(daily_2x), 4),
            "walk_forward_returns": [round(r, 4) for r in wf],
            "sr_var": sr_var,
        },
        "gates": gates,
        "verdict": "APPROVE" if failed is None else "REJECT",
        "failed_gate": failed,
        "n_trials_to_date": n_trials,
        "ts": ts,
    }

    journal.mkdir(parents=True, exist_ok=True)
    (journal / f"{strategy.ID}.json").write_text(json.dumps(verdict, indent=2) + "\n")
    with (journal / "trials.jsonl").open("a") as f:
        f.write(json.dumps({"id": strategy.ID, "sr_daily": float(daily.mean() / daily.std()),
                            "verdict": verdict["verdict"], "ts": ts}) + "\n")
    return verdict


def format_verdict(v: dict) -> str:
    lines = [f"{v['id']}  {v['hypothesis']}",
             f"period {v['period'][0]} to {v['period'][1]}, cutoff {v['cutoff_date']}, "
             f"N = {v['n_trials_to_date']}", ""]
    for g in v["gates"]:
        lines.append(f"  {g['result']:4}  {g['gate']:15} {str(g['value']):45} {g['rule']}")
    lines += ["", f"verdict: {v['verdict']}" + (f" (first failed gate: {v['failed_gate']})"
                                                 if v["failed_gate"] else "")]
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Run the seven gates of Table IV on one strategy.")
    p.add_argument("strategy", type=Path)
    p.add_argument("--journal", type=Path, default=ROOT / "journal")
    p.add_argument("--author", default="validator")
    args = p.parse_args(argv)
    v = run_gates(args.strategy, args.journal, args.author)
    print(format_verdict(v))
    return 0 if v["verdict"] == "APPROVE" else 1


if __name__ == "__main__":
    sys.exit(main())
