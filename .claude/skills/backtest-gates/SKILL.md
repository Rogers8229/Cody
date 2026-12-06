---
name: backtest-gates
description: Runs the seven validation gates on a strategy file and writes a verdict. Use before any strategy enters the registry.
---
1. Run the strategy only through research/backtest.py.
2. Compute every statistic in Table IV, taking N
   from the journal's count of trials to date.
3. Write journal/<id>.json with each gate, its value,
   and PASS or FAIL. Approve only if all seven pass.

## Table IV: seven gates every strategy must pass

Run them in this order. Do not skip or reorder a gate.

| Gate           | Test                     | Pass rule           |
|----------------|--------------------------|---------------------|
| No look-ahead  | Fill at next bar's open  | Shift test passes   |
| Sample size    | Round-trip trades        | 100 or more         |
| Costs          | Fees and slippage x2     | Still profitable    |
| Unseen data    | Last 30% held out        | Sharpe >= 0.5       |
| Walk-forward   | Six rolling windows      | Profitable in 5 of 6|
| Significance   | t-statistic, eq. (2)     | t > 3.0             |
| Selection bias | Deflated Sharpe, eq. (4) | DSR >= 0.95         |

## Formulas

- Annualized Sharpe, eq. (1): `SR = sqrt(252) * mean(r) / std(r)` on daily strategy returns.
- t-statistic, eq. (2): `t = SR * sqrt(Y)`, where Y is years of data.
- Deflated Sharpe, eq. (4): use `deflated_sharpe(daily, n_trials, sr_var)` in
  research/backtest.py. `n_trials` is N, the count of every hypothesis ever
  tested, passed or failed, read from journal/. Never estimate N; count it.

## Verdict record

journal/<id>.json follows the handoff format of Listing 4, plus one entry per gate:

```json
{"id": "H-0412", "author": "validator", "inputs": ["strategies/H-0412.py"],
 "gates": [{"gate": "no-look-ahead", "value": "pass", "result": "PASS"}],
 "verdict": "REJECT", "failed_gate": "walk-forward",
 "n_trials_to_date": 1873, "ts": "2026-12-06T03:12Z"}
```
