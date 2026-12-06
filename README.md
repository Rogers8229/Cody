# Cody — a memecoin trading desk that knows how it dies

Cody is a working, test-covered implementation of the three-bot desk described in
the "Grok Bot" thread: **the Gambler**, **the House**, and **the Spy**. It is not a
promise of profit. It is a piece of risk engineering: every strategy is built
around an explicit failure-mode analysis, and the code refuses to trade when the
economics or the safety gates do not clear.

The headline idea from the thread, and the one this repo takes most seriously:

> Contract checks are **gates that reject the order**, not scores that lower it.

A score lets a bad token through with a smaller position. A gate sends it home.
Cody is built out of gates.

---

## What is in the box

```
config/default.yaml      one validated config, no hidden defaults
src/cody/
  models.py              tokens, signals, orders, fills, positions, failure modes
  config.py              typed config + strict validation (unknown keys rejected)
  portfolio.py           book, fixed-fraction sizing, locked-capital accounting
  risk.py                gates, circuit breakers, the FMEA registry
  execution.py           latency + base slippage + price-impact + taker fees
  wallets.py             leader-wallet tracking and ranking
  strategies/
    gambler.py           launch scanner + momentum, gates, fixed sizing
    house.py             fee-farm economics, honest break-even, never holds supply
    spy.py               wallet ranking, 15% chase gate, mirror exits, demotion
  backtest/
    market.py            deterministic synthetic memecoin market + CSV loader
    simulator.py         one event loop shared by backtest / paper / live
    metrics.py           Sharpe, Sortino, max DD, Calmar, profit factor, expectancy
  report.py              self-contained dark HTML dashboard + JSON + CSV
  cli.py                 backtest / fmea / doctor / live (guarded)
tests/                   39 tests, each mapped to a failure mode or invariant
```

Dependencies are deliberately thin: Python 3.11 standard library plus `PyYAML`
and `pytest`. No web3, no exchange SDK, no hidden magic.

---

## The three bots, and how each one dies

### Bot One — the Gambler

Scans fresh launches, checks the contract, and trades direction. It dies on a
streak of wrong reads sized up by previous wins — *martingale wearing a hoodie*.

Cody's Gambler cannot martingale, structurally. Position size comes from
`fixed_fraction_size(equity, risk_per_trade_pct, max_position_pct, liquidity_usd,
max_liquidity_frac)`. There is **no argument for the last trade result anywhere in
that signature**, and `tests/test_sizing.py` enforces it two ways: it checks that
size does not grow after wins, and it inspects the function signature to prove
there is no `last_pnl` parameter to abuse.

### Bot Two — the House

Launches tokens, collects a fee on every trade, and kills the dead ones. Its edge
is that volume exists; direction is irrelevant. It dies when launch costs outrun
fee income, or when it holds and sells its own supply and becomes the rug.

Cody's House enforces four things:

1. **Break-even before anything runs, computed honestly.** The gate uses the
   expected value of the *actual* launch distribution — not a nominal "expected
   volume" the sampler never delivers. Two independent gates must both hold:
   fee income ≥ 2× operating cost (the safety factor), and fee income ≥
   `min_edge_multiple` × expected seed loss (the business must be net positive
   after the seed risk it carries).
2. **It never holds or sells its own supply.** Income is fees only. A test asserts
   no `HOUSE` position ever appears in the book.
3. **Seed liquidity is capital, not free.** It is booked at face value in
   `locked_capital` at launch and the *realized* loss is booked at close. The loss
   is not front-loaded at launch, so the equity curve reflects economics rather
   than an accounting artifact.
4. **Concurrency is capped** (`max_open_launches`) so the desk can never
   over-commit its float to a pile of simultaneous seeds.

### Bot Three — the Spy

Tracks profitable wallets, ranks them, and mirrors their trades. It dies on
latency — copying the right wallet at the wrong price.

Cody's Spy ranks wallets by a score that requires a real sample (`trades >= 5`),
penalises drawdown, and demotes a wallet after three losing copies. Every copy is
checked against the **max-chase gate**: if price has already moved more than 15%
past the leader's entry, the copy is skipped and counted. Mirror exits fire first;
stop / take-profit / trailing / max-hold are backstops only.

---

## The engineering method: FMEA, gates, breakers, blast radius

**Failure Mode and Effects Analysis.** Every way the desk can lose money is logged
as a `FailureMode` with severity, likelihood, and detectability (each 1–10). The
risk-priority number is `RPN = severity × likelihood × detectability`, and the FMEA
sheet is sorted descending so the worst risks are always at the top. Run
`cody fmea` to print it.

**Gates vs. scores.** A gate returns a boolean reject in the order path. If any
gate fails, the order never reaches the book. There is no "partial credit" for a
honeypot.

**Circuit breakers.** These halt *new entries* and start a cooldown; they never
force-close a healthy position. Cody ships five:

- consecutive-loss breaker (fixed so it releases after its cooldown instead of
  deadlocking — a tripped breaker that can never trade again can never produce the
  win that would reset it),
- drawdown breaker,
- daily-loss breaker,
- feed-lag breaker,
- liquidity-drop breaker (a rug in progress).

**Blast radius.** Capital is partitioned per strategy. One bot blowing up cannot
reach another bot's book. The House's seed float is isolated the same way.

**Safety factor.** Nothing runs at its rated limit. The House requires fee income
to clear twice its operating cost before it will launch.

---

## Running it

```bash
pip install -r requirements.txt

# full backtest -> outputs/report.html, results.json, trades.csv
PYTHONPATH=src python -m cody --config config/default.yaml backtest --out outputs

# the failure-mode register, worst RPN first
PYTHONPATH=src python -m cody --config config/default.yaml fmea

# sanity-check the config and environment
PYTHONPATH=src python -m cody --config config/default.yaml doctor

# tests
python -m pytest -q
```

The backtest is fully deterministic for a given `seed`. The same seed always
produces the same equity curve, the same trades, and the same report.

### The report

`outputs/report.html` is a single self-contained file: inline SVG equity curves,
per-strategy attribution, the FMEA table, the rejection histogram (what the gates
actually stopped), and each strategy's internals. No external assets, no CDN.

---

## A worked example (seed 7, 30 days, $10,000)

| strategy | return | max DD | Sharpe | trades |
|----------|--------|--------|--------|--------|
| Gambler  | +9.7%  | 2.3%   | 5.1    | 53     |
| House    | +83.6% | 20.0%  | 5.3    | ~150 launches |
| Spy      | +48.4% | 1.7%   | 23.3   | 71     |
| **Desk** | **+40.0%** | **3.9%** | **11.3** | 124 |

The House's high return is not a fantasy number bolted on: it is ~150 small
launches each netting a few dollars, compounding on a small $2,000 book. It is
also the most fragile number in the table. Across five independent backtest seeds
the House returns between +84% and +289% with 10–20% drawdown — a wide band that
is exactly what a fee farm looks like when its edge is thin and its outcomes are
heavy-tailed.

---

## The honest caveat

**These are simulated returns on a synthetic market.** The synthetic market is
deterministic and deliberately heavy-tailed: most launches die, a few carry the
desk, rugs and honeypots exist, and execution has latency, slippage, impact, and
fees. That makes it a useful testbed for the *risk machinery*. It is **not** a
forecast.

Real memecoin trading adds things the simulator only approximates: MEV and
sandwiching, RPC failures and reorgs, liquidity that vanishes faster than the
breaker can react, contract exploits the static checks miss, and the small matter
that a strategy which works at $2,000 often does not work at $2,000,000. The
House's own failure mode — *volume drying up* — is the one most likely to turn a
green curve red in the real world.

Treat Cody as a reference implementation of the discipline in the thread: gates
that reject, breakers that halt, sizes that cannot martingale, and an FMEA that
names how it dies before it does.

---

## The six-repo desk (`cody desk`)

A second desk layered on top: a **desk manager** that gives six open-source
repos one job each, passes each stage's result to the next in one shared
record, and collapses the activity into one P&L line every morning.

| stage | repo | job | wired here? |
|-------|------|-----|-------------|
| debate | [TradingAgents](https://github.com/TauricResearch/TradingAgents) | bull conditions, bear failure points, assumptions, strongest objection | yes: v1 CLI, `tradingagents -p ... --json` (needs a model key) |
| second opinion | [ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) | independent investor views, disagreements kept | yes: v2 `aihf` agents' `predict()` via `tools/aihf_views.py`, in its own `.venv-aihf` (needs a model key + Financial Datasets key) |
| backtest | [freqtrade](https://github.com/freqtrade/freqtrade) | historical test with dates, market, settings recorded | yes: downloads candles, runs `backtesting` with `DeskSmaCross`, reads the export |
| connect | [ccxt](https://github.com/ccxt/ccxt) | market info + OHLCV, stamped with exchange and time | yes (public data, no keys; paged from `data.since`) |
| replay | [nautilus_trader](https://github.com/nautechsystems/nautilus_trader) | events in order, compared with the backtest | detect only |
| execution | [hummingbot](https://github.com/hummingbot/hummingbot) | approved strategies only; orders, fills, status logged | detect only — **paper book** |

Workflow per idea: collect → debate → investor views → backtest + replay →
review → execution. When a repo is not installed or configured, a small
deterministic **stand-in** runs so the flow can still be tested. Its result is
labelled `source: "cody stand-in"`, `status: "stand_in"`, and the missing setup
is listed beside it. A stand-in is never presented as the repo's output. Set
`allow_stand_ins: false` to make those stages wait instead.

Nothing reaches execution without the operator approving that idea id, and
execution is a paper book until hummingbot is wired. Exchange keys never enter
this desk.

```bash
PYTHONPATH=src python -m cody desk setup        # per-repo status + operator checklist
PYTHONPATH=src python -m cody desk test-run     # walk the sample idea through all stages
PYTHONPATH=src python -m cody desk run --symbol ETH/USDT --exchange binance \
    --thesis "..." --source "where the idea came from"
PYTHONPATH=src python -m cody desk run ... --approve <idea_id>   # route to (paper) execution
PYTHONPATH=src python -m cody desk report       # the one morning P&L line
```

The desk record (`outputs/desk/desk_record.json`) holds the repo links, task
queue, each idea once with its original sources, every stage's inputs and
outputs, the execution log, and every daily line with the components it was
built from. Settings live in `config/desk.yaml`.

### Real data

```bash
python3 -m venv .venv && .venv/bin/pip install freqtrade ccxt pyyaml pytest
PYTHONPATH=src .venv/bin/python -m cody desk run --symbol ETH/USDT
```

ccxt ignores `HTTPS_PROXY`, so the desk passes it explicitly. Behind a proxy,
freqtrade needs the same; put it in `freqtrade/user_data/proxy.local.json`
(git-ignored, listed in `freqtrade.extra_configs`), e.g.
`{"exchange": {"ccxt_sync_config": {"httpsProxy": "http://..."},
"ccxt_async_config": {"aiohttp_trust_env": true}}}`.
`data.public_api_url` points ccxt at Binance's public-data mirror.

First real-data result (Binance daily, 2022-02-20 → 2026-12-04, 0.1% fees,
20/50 SMA long-only, no tuning):

| | BTC/USDT | ETH/USDT |
|---|---|---|
| freqtrade (next-open fills) | +38.6%, 22 trades, 9W/13L | +34.1%, 18 trades, 8W/10L |
| desk reference (signal-close fills) | +32.8%, max DD 53.9% | +34.0%, max DD 47.1% |
| desk replay (next-open + 5 bps slippage) | +29.9%, max DD 54.3% | +31.6%, max DD 47.2% |
| buy and hold | +18.5% | −46.1% |

Profitable, and ahead of holding, but not significant: freqtrade's p-value is
0.61 (BTC) and 0.68 (ETH), and drawdowns run 40–54% marked to market
(freqtrade's own max-drawdown figure counts closed trades only, so it reads
lower). Treat it as a working pipeline, not an edge.

Note the market mismatch: TradingAgents and ai-hedge-fund research equities;
ccxt and hummingbot trade crypto. Map symbols in `tradingagents.ticker_map` or
pick markets both sides cover.

---

## Rule research (`cody research`)

Tests a fixed menu of 17 rule settings in 6 families (moving-average cross,
breakout, momentum, RSI dip, band dip, trend-with-volatility-filter) on 10
large coins. One setting per family is picked on the **train** window only
(median Sharpe across coins), then judged on a **test** window it never saw.
Orders fill at the next day's open with 10 bps fee + 5 bps slippage.

```bash
PYTHONPATH=src .venv/bin/python -m cody research            # defaults below
PYTHONPATH=src .venv/bin/python -m cody research --coins BTC/USDT,ETH/USDT --split 2025-01-01
```

First run (Binance daily; train 2021-06-01 → 2024-06-30, test 2024-07-01 →
2026-12-05; BTC ETH SOL BNB XRP ADA DOGE LINK AVAX LTC):

| rule (picked on train) | test median return | Sharpe | median max DD | coins profitable | beat holding |
|---|---|---|---|---|---|
| hold | −59% | −0.09 | 77% | 1/10 | — |
| calm_trend(50, 20) | +0.6% | 0.18 | 45% | 5/10 | 9/10 |
| breakout(20, 10) | −5.2% | 0.16 | 57% | 4/10 | 10/10 |
| momentum(30) | −11.6% | 0.16 | 68% | 4/10 | 9/10 |
| sma_cross(10, 30) | −13.9% | −0.01 | 56% | 4/10 | 8/10 |
| band_dip(20, 2.0) | −26.7% | −0.16 | 58% | 4/10 | 6/10 |
| rsi_dip(14, 30, 55) | −50.3% | −0.38 | 65% | 1/10 | 6/10 |

Verdict: **no rule made reliable money on unseen data.** Trend rules lost far
less than holding in a falling market (they sit in cash), but the best one
roughly broke even, profitable on half the coins. Buying dips lost badly.
Caveats: the coin list is today's survivors (dead coins are missing, which
flatters every rule), and one test window is one market regime.

---

## Live trading

`cody live` is a guarded stub. It refuses to run without `--confirm` and refuses
when `live.dry_run` is true. Wiring a real venue (Jupiter / Raydium / an on-chain
router) means implementing the `Executor` protocol and the feed adapters in
`src/cody/live/`. The risk engine, sizing, and breakers are already in the loop;
only the transport is missing. Do not point it at real money until the FMEA sheet
is boring.
