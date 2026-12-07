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
  signals.py             the Gambler rule + contract gate, written once
  integrations/          backtesting.py, vectorbt and freqtrade bridges
  night/                 the night desk: Bull, Bear (9 layers), Judge, on live data
  report.py              self-contained dark HTML dashboard + JSON + CSV
  cli.py                 backtest / fmea / doctor / crosscheck / sweep / live / night
freqtrade_user_data/     the Gambler as a freqtrade strategy + paper config
config/sweep.yaml        the settings `cody sweep` tests
tests/                   tests, each failure mode in the FMEA sheet names one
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

## Checking Cody with outside engines

A backtest that only agrees with itself proves little. The Gambler's entry rule
now lives in one place, `src/cody/signals.py`, and three outside tools import
it from there instead of copying it:

| tool | what it is used for | command |
|------|---------------------|---------|
| [backtesting.py](https://github.com/kernc/backtesting.py) | re-run the Gambler with a different engine and different fill logic | `cody crosscheck` |
| [vectorbt](https://github.com/polakowo/vectorbt) | test hundreds of Gambler settings at once, then re-test the winners on unseen markets | `cody sweep` |
| [freqtrade](https://github.com/freqtrade/freqtrade) | paper trade the Gambler on a real exchange | `freqtrade trade ...` |

```bash
pip install -e '.[lab]'            # pandas, numpy, backtesting.py, vectorbt
PYTHONPATH=src python -m cody crosscheck --seeds 7 11 23
PYTHONPATH=src python -m cody sweep --grid config/sweep.yaml --test-seeds 101 202 303
```

### `cody crosscheck`: do two engines agree?

It runs the same rule, on the same market, in backtesting.py. Costs are a flat
spread plus commission instead of Cody's price-impact model, and each token
gets its own cash, so the portfolio-level breakers are not applied. It prints
two backtesting.py results: one that fills at the signal price (as Cody does),
and one that fills a bar later.

Across ten markets (seeds 1–10, 30 days, the Gambler's $4,000 slice):

| engine | mean P/L | losing markets |
|--------|---------:|---------------:|
| Cody simulator | +$553 | 0 / 10 |
| vectorbt (same rule) | +$484 | 0 / 10 |
| backtesting.py, fill at signal | +$273 | 0 / 10 |
| backtesting.py, **fill one minute later** | **+$75** | **2 / 10** |

The trade counts match within a few trades on every market. The engines agree
on the direction of the result; how much they make depends on fill
assumptions. The lesson is in the last row: **one minute of latency removes
about 85% of the Gambler's edge.** Its edge is speed, and that is what a
real venue takes away first.

### `cody sweep`: tune without fooling yourself

Run 648 settings on one market and one of them will look brilliant by luck. So
the sweep works in two steps:

1. **In sample (vectorbt):** every combination in `config/sweep.yaml` is run
   on one "train" market. This takes about a minute.
2. **Out of sample (Cody):** the top settings, and today's defaults, are
   re-run in Cody's full simulator (gates, breakers, price impact) on markets
   the sweep never saw. The verdict only calls a setting better if it beats
   the defaults on *every* test market.

The sweep refuses a test seed that is also the train seed. The vectorbt step
simplifies on purpose: it uses fixed position sizes and no breakers, and it
turns Cody's stop and trailing stop into one trailing stop. Step 2 has none of
these simplifications.

`cody sweep` writes `outputs/sweep.json` with the top 50 settings, the
out-of-sample results for each finalist and the defaults, and the verdict.

**Result of the default sweep** (648 settings, train seed 7, test seeds
101–505, the Gambler's $4,000 slice, 30 days):

| settings | Cody sim, mean of 5 test markets | losing test markets | fill one minute later (backtesting.py) |
|----------|---------------------:|-----:|-----:|
| defaults (trail 20%, take profit 60%) | +$371 | 1 / 5 | −$52 mean, 4 / 5 losing |
| sweep winner (trail **10%**, take profit **100%**, looser entry) | +$1,466 | 0 / 5 | +$768 mean, 0 / 5 losing |

The winner beat the defaults on every test market, and it still made money
with the one-minute delay. **The defaults were not changed anyway.** The test
markets come from the same simulator as the training market, so this check
protects against luck but not against the simulator being wrong. The
simulator's prices climb in smooth ramps with only ±2% noise, which is the
ideal setting for a tight 10% trailing stop. Real memecoin candles swing far
more and would shake a 10% trail out of good trades. Paper trade both settings
side by side before you believe either.

### freqtrade: paper trading on a real exchange

`freqtrade_user_data/strategies/CodyGambler.py` is the Gambler as a freqtrade
strategy. Entry rule, sizing and exits are imported from Cody:

| Cody | freqtrade |
|------|-----------|
| `signals.gambler_entry` | `populate_entry_trend` (launch-age check off) |
| `fixed_fraction_size` (no martingale) | `custom_stake_amount` |
| stop + trailing stop that arms in profit | `custom_stoploss` (same rule) |
| take profit / max hold | `minimal_roi` / `custom_exit` |
| exposure gate | `confirm_trade_entry` |
| loss-streak / drawdown / daily-loss breakers | `StoplossGuard` + two `MaxDrawdown` protections |
| contract gate | not applicable to exchange listings: pick liquid pairs |

An exchange gives candles, not pool data, so `cody/integrations/ohlcv_features.py`
builds stand-ins with the same meaning and scale. Buy pressure is where candles
closed inside their range. Volume surge is the last 5 minutes of volume against
the 24-hour average. Liquidity is 24-hour volume.

```bash
pip install freqtrade
pip install -e /path/to/Cody          # into the same environment
freqtrade trade \
  --userdir freqtrade_user_data \
  --config freqtrade_user_data/config.paper.json
```

To paper trade the sweep winner alongside the defaults, run a second bot
with `CODY_CONFIG=config/gambler-sweep-winner.yaml` and its own
`--db-url sqlite:///tradesv3.winner.sqlite`.

`config.paper.json` has `dry_run: true` and no API keys. A test fails if
either changes. Leave it in paper mode for weeks and compare its trades with
what the backtest promised. Expect the latency gap from the table above to
show up.

---

## The night desk: the bot from the Block0 article

`cody night` is the overnight bot described in the "Pump.fun Didn't Kill the
Snipers" article and the "Grok Bot" post before it: one bot makes the case
for buying (the **Bull**), one tries to kill it (the **Bear**, nine layers,
veto is final), and a third decides and sizes (the **Judge**). It runs on
**live Solana prices with a paper balance**. Nothing in `src/cody/night/` can
sign a transaction or move real money.

| the article says | the code does | file |
|---|---|---|
| "Scanner: only follows a coin if a tracked wallet buys it first" | follows `night.tracked_wallets`; with none set it scans new and trending pools by volume and momentum, and says so in the log | `session.py`, `live.py` |
| "Volume: waits until the 1 minute volume is at least 2x the average" | last finished minute vs the average minute since the pool opened, from 1-minute candles | `desk.py` `volume_spike` |
| "Rug check: dev holds too much, liquidity is thin, or the contract looks copied" | Bear layers 1-8: contract, liquidity, holders, dev bag, dev sold, copycat, decoys, sellable | `desk.py` |
| "9. BLOCK0 CHECK ... FAIL if the total is above [X]% ... one transaction to many wallets ... unverified" | reads the creation block and the next 3 from the chain, traces who funded the early buyers, fails on any of the three | `block0.py` |
| "Sizer: 40 to 60 percent of the balance per trade" | 40-60% of free cash, scaled by the Bull's score; never by the last result | `desk.py` `judge` |
| "Tokens created after December 4 get max half the normal position cap for their first 2 weeks" | half cap (30%) for new tokens from Dec 4 to Dec 18, 2026 | `desk.py` `in_paranoid_window` |
| "Executor: only buys after the other agents agree" | the paper book only accepts a Judge BUY, fills at the next price check, cancels if the price ran 15% first | `book.py`, `session.py` |
| "Stop guard: -12%" / "Take profit: sells into the pump" | sell all at -12%; sell half at 2x and trail the rest by 25%; rug guard on a draining pool | `book.py` |
| "Logger: one line per trade" | `trades.log`, plus every decision with all nine layers in `decisions.jsonl` | `session.py` |
| "Watch for decoys: three similar tickers from linked wallets in a day" | a third launch in 24 hours from the same creator or the same funder fails | `desk.py` layer 7 |

Data comes from free public sources: DexScreener (prices), GeckoTerminal (new
pools and 1-minute candles), RugCheck (holders, authorities, copycat flag) and
the public Solana RPC (block 0). Anything that cannot be checked fails as
**unverified**, so a data outage means no buys, never a guess.

### Running it

On a PC with Docker Desktop (the Windows package): double-click
`paper\night.bat` before bed. Or with Python 3.11+:

```bash
PYTHONPATH=src python -m cody night                    # $50 paper, sells all at 07:00
PYTHONPATH=src python -m cody night --balance 34 --until 06:30
PYTHONPATH=src python -m cody night --wallet <address> --wallet <address>
PYTHONPATH=src python -m cody night --minutes 20        # a short test run
```

Each night writes a folder `outputs/night/<date>/` with `report.html` and
`report.txt` (the morning report), `trades.log` (one line per trade, with
why), `decisions.jsonl` (every Bull, Bear and Judge call), `night.log`,
`state.json` and `tape.jsonl.gz`. If the computer restarts, run the same
command again and it picks the night back up. Keep the PC from sleeping.

The article's author would not share their [X]; set yours in
`config/default.yaml` (`night.block0_max_linked_pct`, 10% by default).

### Testing it honestly: record and replay

Free data sources cannot give an honest historical backtest: today's rug
reports already know which coins rugged, and old candles exist only for coins
that survived. So every live night is recorded to `tape.jsonl.gz`, and

```bash
PYTHONPATH=src python -m cody night-replay outputs/night/<date>/tape.jsonl.gz
PYTHONPATH=src python -m cody night-replay outputs/night/<date>/tape.jsonl.gz --with my-settings.yaml
```

reruns that night, first with the settings the live run used (the tape
records them), then as a what-if with yours. A replay serves each answer only at or
after the moment it was recorded, and a coin the live run never checked
fails as unverified. With unchanged settings a replay makes exactly the
trades the live night made; a test holds it to that.

### The first live run (Dec 7, 2026, 90 minutes, midday UTC)

$50 of paper money. The bot looked at 366 coins and deep-checked 104; the
Bull made a case four times:

| coin | call | the next hour |
|------|------|---------------|
| Smug | **bought** $15 (half cap, paranoid window) | fell 49%, then ran to +133%; the stop guard had sold at -14% |
| QBTC | Bear veto: 8 insider wallets | flat (+3%) |
| Marcello | Bear veto: top 10 wallets hold 41% | +54%, then **-97%**: a rug |
| LAURA | Bear veto: DEVSOLD (the dev bought 79% at launch, sold it all) | +49% |

Result: $47.47 (-5.1%). The veto that mattered saved a 97% rug; another
missed a 49% run; the one trade was stopped out before a recovery. One run
proves nothing either way. Replaying the recorded tape with the live
settings reproduced all 104 decisions and the trade exactly.

Running it live also found five bugs that tests on made-up data could not:
GeckoTerminal's newest candles arrive late and half-filled (the Bull read
them as quiet minutes); busy coins had too many transactions to page back
to block 0 (now read through the pump.fun bonding curve); a creator who
bought out the whole curve was mistaken for the curve; a full watchlist
admitted no new coins; and short test runs stopped buying before they
started.

### What to expect

The posts show their best nights. Paper trading shows yours. Fees and
slippage cost about 4% of each round trip, the stop guard fills at whatever
price the next check sees (a rug gaps straight through -12%), and most
nights the Bear says no to almost everything. Judge the bot on weeks of
paper nights, not on one, and not on anyone's screenshots.

## Live trading

`cody live` is a guarded stub. It refuses to run without `--confirm` and refuses
when `live.dry_run` is true. Wiring a real venue (Jupiter / Raydium / an on-chain
router) means implementing the `Executor` protocol and the feed adapters in
`src/cody/live/`. The risk engine, sizing, and breakers are already in the loop;
only the transport is missing. Do not point it at real money until the FMEA sheet
is boring.
