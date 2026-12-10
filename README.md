# Cody — a memecoin trading desk that knows how it dies

Cody is a working, test-covered implementation of the three-bot desk described in
the "Grok Bot" thread: **the Gambler**, **the House**, and **the Spy**. It also
ships **the Night Desk**: the eight-agent "night desk" prompt (SCOUT, GUARD,
WHALE, PULSE, SNIPER, BANKER, TRIP, BOSS) built as enforced code. It is not a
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
  report.py              self-contained dark HTML dashboard + JSON + CSV
  cli.py                 backtest / fmea / doctor / crosscheck / sweep / live
freqtrade_user_data/     the Gambler as a freqtrade strategy + paper config
config/sweep.yaml        the settings `cody sweep` tests
src/cody/nightdesk/      the eight-agent Night Desk (see below)
config/nightdesk.yaml    every number from the night-desk prompt
tests/                   119 tests, each mapped to a failure mode or invariant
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

## The Night Desk — eight agents, one controlled session

`cody night` builds the "eight-agent night desk" prompt as code. The BOSS
runs a trading session while the operator sleeps. The desk watches,
filters, sizes and exits on its own. It wakes the operator only when
something breaks.

The prompt's rules are written as code, not as instructions an LLM is asked
to follow. Every number in the prompt is in `config/nightdesk.yaml`, and
every rule has a test in `tests/test_nightdesk.py` that fails the build if
the rule stops holding.

```
src/cody/nightdesk/
  agents.py      the eight agents + the authority table that limits each one
  desk.py        the BOSS's loop: workflow, TRIP, exits, vault, kill switch
  world.py       simulated night: deployers, wallets, posts, two RPCs
  workspace.py   NIGHT_DESK: timestamped, append-only, refuses secrets
  report.py      the PLAYBOOK morning report
  config.py      typed, validated config
```

### The agents

| agent | does | may not |
|---|---|---|
| **SCOUT** | pings every new pair in its first 15 min; scores gap, liquidity, speed, whales, pulse; turns them into one distance; passes only pairs inside the green arc | trace, size, buy |
| **GUARD** | assumes a rug; traces the deployer 3 hops back (one ancestor in the graveyard = KILL); combines flags into P(rug), above 0.35 = KILL with one line why; buries killed deployers | size, buy |
| **WHALE** | tracks the 140 wallets with the best 30-day hit rate; raises or lowers confidence | approve (its output has no approve field) |
| **PULSE** | counts people, not posts; more than 4 posts per account = campaign = pulse zero | anything else |
| **SNIPER** | sizes by edge, `f* = (p·b − q) / b`, quarter Kelly, cap 6% of equity, max 4 open; negative edge = nothing | choose the token: `size()` takes a ticket and has no parameter that names a token |
| **BANKER** | sells 40% at 1.6x, 30% at 2.4x, 20% at 4x, trails the rest; hard stop −22%; moves every +$1,000 to the vault | buy |
| **TRIP** | races two RPCs; latency over 900 ms or data older than 2 s pauses entries | pause exits |
| **BOSS** | approves only complete tickets, re-checks the SNIPER's numbers, buys, runs the kill switch, writes the PLAYBOOK | sell (it closes everything through the BANKER) |

`Authority` enforces these limits: every action is checked against a fixed
capability table, and an agent that steps outside its role raises
`AuthorityError`.

### The workflow, enforced

Every token goes **SCOUT → GUARD → WHALE + PULSE → SNIPER → BANKER → BOSS**.
The BOSS approves a ticket only if it has evidence from all six stages, and
each stage must have been written by the agent that owns it. If any stage is
missing, the result is **NO TRADE**. Approved tickets fill on the *next*
minute's price, so the desk pays latency on every entry.

- **Kill switch.** If book + vault falls 12% below tonight's high, the BANKER
  closes everything and the BOSS writes a HALT. The desk then refuses to run
  until the operator restarts it (`cody night restart --operator NAME`).
- **Broken tools.** A data source that fails 3 times stops the run and writes
  an ALERT to the PLAYBOOK. It is never retried forever.

### NIGHT_DESK

```
NIGHT_DESK/LOTS  TRACES  GRAVEYARD  TICKETS  VAULT_LOG  PLAYBOOK
```

- Every file name starts with the decision's UTC time.
- Files are opened in exclusive-create mode, so an earlier decision cannot be
  overwritten.
- Every payload is scanned before it is written. Anything that looks like a
  private key, keypair file, seed phrase or one-time code refuses the write.
- A record's reviewer can never be its author.
- The graveyard and the SNIPER's track record persist in the folder across
  runs.

### Running it

```bash
PYTHONPATH=src python -m cody night run --nights 14            # simulated
PYTHONPATH=src python -m cody night run --nights 14 --signal 0 # no edge
PYTHONPATH=src python -m cody night status
PYTHONPATH=src python -m cody night restart --operator NAME
```

Exit codes: 0 clean, 2 refused (halted), 3 kill switch, 4 broken tool. A
cron job or supervisor can page the operator on anything but 0.

### What the simulation says

The world in `world.py` carries the data the prompt needs and Cody's base
market lacks: who funded each deployer, a roster of 420 wallets with skill,
posts with the accounts behind them, and two RPCs with outages, stale data
and congestion. Pumps are heavy-tailed (most fizzle, few run), and candles
swing ±6% a minute.

One setting decides everything: `session.signal_strength`. It is how much
skilled wallets and real posters crowd into the pumps that actually run.
That is the prompt's hidden assumption. If smart money and real crowds do
not lead price, SCOUT, WHALE and PULSE are reading noise.

**Results: 8 seeds × 14 nights, $10,000, default config**

| `signal_strength` | mean | median | worst | best | seeds up | kill-switch halts |
|---|---:|---:|---:|---:|---:|---:|
| 0.6 (default) | +11.8% | +8.2% | −2.5% | +40.7% | 6 / 8 | 1 |
| 0 (no edge) | −6.9% | −5.0% | −20.6% | +3.3% | 2 / 8 | 5 |

A halted run stops at the halt (no operator was set), so its number is
book + vault at that point. Reproduce with
`cody night run --nights 14 --seed N --signal S`.

How to read it:

- **With some signal, the desk makes money, but unevenly.** One seed in
  eight did a third of the work, and one in eight lost.
- **With no signal, it loses steadily, and five of eight runs hit the kill
  switch.** The SNIPER's track-record correction is deliberately slow (the
  priors count as 30 trades), and it did not stop the bleeding within 14
  nights. What limited the damage was the kill switch and the operator
  restart rule, not cleverness. No rule turns noise into an edge.

Three things the build showed that the prompt does not say:

1. **Counts measure age, not quality.** Raw "whales in" and "posts" grow as a
   pair gets older, so they rewarded buying late (5% win rate vs. 40% for
   entries in the first 3 minutes). WHALE, PULSE and those two SCOUT
   dimensions now use per-minute rates.
2. **The −22% stop never moves.** After the 1.6x rung sells 40%, the other
   60% still rides down to −22%. Many "first rung hit" trades still close
   red. The average loss is about −28%, not −22%: a 1-minute tick, slippage
   and fees all gap through the stop.
3. **Kelly needs p and b you can trust.** Out of the box the SNIPER's p was
   10–15 points too high. It now corrects p and b from its own closed trades
   (`TrackRecord`), shrunk toward the priors until it has a sample.

**These are simulated returns on a synthetic market.** The world is built so
the rules can be tested, not to predict anything. Real launches add MEV,
sniping bots that beat a 1-minute loop by seconds, and RPC failures the
model only approximates. Above all, nobody knows the real signal strength.

### Going live

Not wired, on purpose. A live desk needs feed adapters behind the same tool
methods `NightWorld` exposes: pair discovery, deployer funding traces, a
honeypot sell simulator, wallet PnL, social counts, two RPCs. It also needs
an `Executor` with a signer for the BOSS's buys and the BANKER's sells. The
key stays in the signer's environment. The workspace will refuse to store
it. Paper-trade it for weeks first, and compare the PLAYBOOK calibration
line against reality.

---

## Live trading

`cody live` is a guarded stub. It refuses to run without `--confirm` and refuses
when `live.dry_run` is true. Wiring a real venue (Jupiter / Raydium / an on-chain
router) means implementing the `Executor` protocol and the feed adapters in
`src/cody/live/`. The risk engine, sizing, and breakers are already in the loop;
only the transport is missing. Do not point it at real money until the FMEA sheet
is boring.
