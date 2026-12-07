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
  report.py              self-contained dark HTML dashboard + JSON + CSV
  cli.py                 backtest / fmea / doctor / crosscheck / sweep / karate / live
  karate/                the Karate bot, a volatility scalper (see below)
    config.py            flat config, refuses a grid step that cannot pay fees
    grid.py              ATR as a % of price, fee-floored step, order rounding
    engine.py            one engine for backtest, paper and live (ccxt API)
    paper.py             pretend exchange: real or replayed prices, fake money
    backtest.py          replay candles in 12-hour sessions
    data.py              Binance public candles, CSV, synthetic market
    cli.py               doctor / backtest / paper / live
freqtrade_user_data/     the Gambler as a freqtrade strategy + paper config
config/sweep.yaml        the settings `cody sweep` tests
config/karate*.yaml      the Karate bot on Binance (default) or Kraken
tests/                   73 tests, each mapped to a failure mode or invariant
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

### Bot Four — the Karate bot (a volatility scalper)

Quick strikes, a guard that never drops, and the discipline to bow out. It
started as a pasted grid-scalper script: $100 on SOL/USDT for 12 hours, aiming
for 10x. The Karate bot is that idea rebuilt to Cody's standard. It runs on its
own, not inside the desk simulator.

* **Strike.** Five limit buys laddered under the price, one grid step apart.
  Every buy that fills becomes a *lot* with its own limit sell one step above
  what it paid. Only the unfilled buys follow the price.
* **Guard.** The step follows volatility (2 x the 1-minute ATR, as a % of
  price), clamped to 0.30%–0.50%. It is never thinner than two exchange fees
  plus a 0.10% edge, and the config refuses to load if it could be. A lot
  2% under its entry is sold at market, and buying pauses for 15 minutes.
* **Bow out.** At 10% under the peak it cancels every order, sells every lot
  and stops. Ctrl+C and the end of a session also cancel and sell.

It dies three ways: in a downtrend (it buys every dip on the way down), on
fees (a step too thin for the fee schedule loses on every "win"), and on
operations (orders left on the book, a test run that hits a real account).
`cody fmea` lists its eleven failure modes, each with the test that guards it.

**What changed from the pasted script.** It would not have run as written,
and the parts that ran would have lost money in ways the log hid:

| the script | what goes wrong | the Karate bot |
|---|---|---|
| `config.exchange.set_sandbox_mode(True)` | crashes (the config has no exchange); too late anyway, after `load_markets` | sandbox switch before markets load (tested) |
| drawdown from the *free* balance | resting buys lock ~50% of the USDT, so loop 2 sees a 50% "drawdown" and halts | equity = cash + quote locked in its orders + coin |
| `STARTING_CAPITAL = 100` | only used in the log; orders were sized from the whole account | a hard budget |
| `new_orders[:MAX_OPEN_ORDERS]` | the first five entries are always buys; sells are never placed | every filled buy gets its own sell |
| cancel and re-centre every 5 s | sells land above the *new* price, which can be under what was paid | lots keep their sell; only unfilled buys move |
| ATR in dollars, x 10 | spacing depends on the coin's price (always maxed on BTC) | ATR / price |
| 0.1% grid spacing | under Binance's 0.2% round-trip fee: every win loses | step >= 2 fees + edge, enforced at load |
| stop loss, take profit, max position | defined, never used | per-lot stop; take profit = one step; position cap |
| buy fee taken in SOL | the sell of the full amount fails (insufficient funds) | sells the coin received; pools the remainder |
| API keys in the source | leak risk | environment variables only; keys in config are refused |
| Ctrl+C | leaves orders on the book | cancels its own orders (never yours) and sells |

**What it did on real prices.** `cody karate backtest --days 30` replays
Binance's 1-minute SOL/USDT candles as back-to-back 12-hour sessions, each a
fresh $100. Over 7 Nov – 7 Dec 2026 (59 sessions, SOL $90 -> $61, -32%):

| | |
|---|---|
| profitable sessions | 12 / 59 |
| return per session | median -0.77%, best +0.55%, worst -4.97% |
| 986 take-profits | +$18.66 (about +$0.02 each) |
| 242 stop-losses | -$58.41 (about -$0.24 each) |
| sessions where SOL rose | 22; the bot made money in 9 of them |
| fees | $26.83 |

That is the shape of grid scalping with $10 orders: one stop wipes out 7 to
22 wins, so it needs a win rate above about 90% just to break even. It
was a falling month, the worst case for a bot that buys dips, but even the
rising sessions mostly lost. `cody karate doctor` prints the same
arithmetic for any config. For 10x in 12 hours it needs about 30,000
winning round trips (42 a minute) and no stops. The best real session made
+0.55%.

**Can better settings save it?** No. A 24-setting sweep (stop 2/4/8%,
step 2x/4x ATR, max step 0.5/1%, edge 0.1/0.3%) was tuned on the first 15
days and checked on the last 15:

| settings | first 15 days (tuning) | last 15 days (unseen) |
|---|---|---|
| defaults: stop 2%, edge 0.1%, max step 0.5% | -0.77% a session, 5 / 29 up | -0.87% a session, 7 / 30 up |
| best on the first half: stop 8%, edge 0.3%, max step 1%, 4x ATR | -0.22% a session, 17 / 29 up | -0.31% a session, 16 / 30 up, worst -4.39% |

Wider stops and a bigger edge lose less, and that ordering held on the
unseen half. **No setting made money on average.** The defaults stay as
they are, for the same reason the Gambler's sweep winner did not replace its
defaults: one falling month says little about the next. Settings change how
much it loses, not whether. Paper trade before believing any of it.

**Running it.**

```bash
pip install -e '.[karate]'                  # adds ccxt, for paper and live only
cody karate doctor                          # the arithmetic, before any order
cody karate backtest --days 30              # real candles, no account needed
cody karate backtest --synthetic --days 3   # offline, deterministic
cody karate paper                           # real prices, pretend money, 12 hours
cody karate live --confirm                  # refuses unless configured (below)
```

`python -m cody karate ...` works the same. On Windows:
`py -m pip install -e .[karate]`, then `py -m cody karate doctor` and so on.
Paper and live write
`outputs/karate-*.json` and a trades CSV. Binance refuses some countries
(including the US). There, use `--config config/karate-kraken.yaml`. Kraken's
fees are higher, so its grid step starts at 0.60%, not 0.30%. Check your own fee
tier and set `fee_pct` to your maker fee.

**Live trading** needs all of these: `--confirm`, `dry_run: false` in the
config (or `--testnet` for the exchange's sandbox), and keys in the
`KARATE_API_KEY` / `KARATE_API_SECRET` environment variables. Use trade-only
keys with withdrawals disabled. The bot only touches orders whose client id
starts with its prefix, so your own orders are safe. Known limits: it keeps
no state on disk, so a crash mid-session leaves any coin it bought
unmanaged (the next start cancels the old orders, not the coin). Stops are
checked every 5 seconds, so a fast crash can fill below the stop.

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

## Live trading

`cody live` is a guarded stub. It refuses to run without `--confirm` and refuses
when `live.dry_run` is true. Wiring a real venue (Jupiter / Raydium / an on-chain
router) means implementing the `Executor` protocol and the feed adapters in
`src/cody/live/`. The risk engine, sizing, and breakers are already in the loop;
only the transport is missing. Do not point it at real money until the FMEA sheet
is boring.
