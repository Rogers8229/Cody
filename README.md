# Cody — engines that know how they die

Cody has two engines:

1. **The Arber** (new): a sports-betting arbitrage and bonus-conversion
   engine. Its profit is locked in by arithmetic when the bets are placed, so it
   does not depend on predicting anything. [Jump to it.](#engine-two--the-arber)
2. **The trading desk**: a memecoin desk (Gambler / House / Spy), described
   below. It is a risk-engineering reference implementation, and its returns
   are simulated.

---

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
  cli.py                 backtest / fmea / doctor / live (guarded) / arb
  arb/                   THE ARBER (sports arbitrage + bonus conversion)
    odds.py              decimal / American / fractional, commission netting
    feeds.py             The Odds API v4 adapter + snapshot loader
    surebet.py           market grouping, gates, rounded equal-payout staking
    matched.py           lay calculator (exchanges) + multi-book hedging (US)
    ledger.py            append-only record of placed bets and realized P&L
    kalshi.py            Kalshi game contracts: feed, matching, fees, arbs, hedges
    config.py            strict config for config/arb.yaml
config/arb.yaml          the Arber's limits
data/sample_odds.json    SYNTHETIC odds snapshot with real arbs and traps
data/sample_kalshi.json  SYNTHETIC Kalshi snapshot matching the same games
tests/                   131 tests, each mapped to a failure mode or invariant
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

# the Arber (see its section below)
PYTHONPATH=src python -m cody arb scan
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

## Live trading

`cody live` is a guarded stub. It refuses to run without `--confirm` and refuses
when `live.dry_run` is true. Wiring a real venue (Jupiter / Raydium / an on-chain
router) means implementing the `Executor` protocol and the feed adapters in
`src/cody/live/`. The risk engine, sizing, and breakers are already in the loop;
only the transport is missing. Do not point it at real money until the FMEA sheet
is boring.

---

## Engine two — the Arber

### Why this one makes money

Every bookmaker builds a margin into its prices, so on any one book the
implied probabilities of all outcomes add up to *more* than 100%. Books don't
agree with each other, though. When the **best** price on each outcome, taken
across different books, adds up to *less* than 100%, you can bet every outcome
and get paid more than you staked whichever one wins.

From the sample snapshot:

```
Chelsea @ Arsenal  [soccer_epl / h2h]          locked profit $14.80 on $500
  bet $198 on Arsenal  @ 2.60 at draftkings  -> pays $514.80
  bet $159 on Chelsea  @ 3.25 at betmgm      -> pays $516.75
  bet $143 on Draw     @ 3.60 at fanduel     -> pays $514.80
```

1/2.60 + 1/3.25 + 1/3.60 = 97.0%. That leaves a 3% edge that doesn't depend
on who wins.

The second source of income is **promotions**. A "bonus bet" or "free bet" is
worth cash once you hedge it. Back it on one outcome, then cover every other
outcome with real money (at a betting exchange, or at other sportsbooks). The
result is fixed before the game starts. A stake-not-returned bonus bet
typically converts at 65–80% of its face value. Sign-up and reload offers are
finite, but per hour of work they pay far more than arbs do.

### Setup

1. **Check it is legal where you are**, and that you are of age (21+ in most
   of the US). Winnings are taxable in many places, including the US; the
   ledger is your record.
2. Open and fund accounts at several sportsbooks. Arbs need money already
   sitting at each book. More books means more arbs.
3. Get a free API key at [the-odds-api.com](https://the-odds-api.com) and
   `export ODDS_API_KEY=...`. Each request uses credits (markets × regions),
   so scan a few sports rather than everything.
4. Set `scan.exclude_books` in `config/arb.yaml` to the books you *don't*
   have accounts with (or `scan.include_books` to the ones you do), and
   `feed.regions` to your region (`us`, `uk`, `eu`, `au`). Offshore books that
   are not licensed in any US state (Bovada, MyBookie, BetOnline, BetUS,
   LowVig and others) are always left out unless you set
   `scan.allow_offshore_books: true`.

### Commands

```bash
export PYTHONPATH=src            # or: pip install -e .  and use `cody` directly

# find arbs (uses data/sample_odds.json until you add --live)
python -m cody arb scan
python -m cody arb scan --live --sport basketball_nba --sport americanfootball_nfl --save data/last.json
python -m cody arb scan --live --bankroll 300 --json outputs/arbs.json --csv outputs/arbs.csv

# arb calculator for odds you see yourself (decimal, American or fractional)
python -m cody arb calc +112 -102 --stake 500 --round 1

# convert a promotion: best way to turn a $50 bonus bet into cash
python -m cody arb offer --live --amount 50 --book fanduel              # exchange lay or other books
python -m cody arb offer --live --amount 50 --book fanduel --via books  # US: hedge at other books only
python -m cody arb offer --live --amount 25 --type qualifying           # cheapest qualifying bet

# lay calculator (exchange)
python -m cody arb lay --type free_snr --stake 25 --back 5.0 --lay 5.2 --commission 0.02

# ledger: record what you actually placed, settle it, see real P&L
python -m cody arb scan --live --record 1     # writes the top arb to ledger/arbs.jsonl
python -m cody arb ledger show
python -m cody arb ledger settle --id P0001 --outcome "Arsenal"   # or --outcome void
```

### Kalshi

[Kalshi](https://kalshi.com) is a CFTC-regulated exchange. Each game has one
contract per team, and a contract pays $1 if that team wins. You trade against
other people, not the house, so Kalshi doesn't limit winning accounts. Reading
its prices needs no account, but placing trades needs a Kalshi account in a
state where Kalshi operates.

```bash
python -m cody arb kalshi scan                       # sample data
python -m cody arb kalshi scan --live --sport basketball_nba --sport icehockey_nhl
python -m cody arb kalshi hedge --live --amount 25 --book draftkings
python -m cody arb kalshi hedge --live --amount 25 --book fanduel --max-hedge 15
```

**Arbs.** The scan looks for two kinds:

- back one team at a sportsbook and buy the other team on Kalshi;
- buy both teams on Kalshi when the two asks add up to less than $1.

Stakes are whole contracts and whole dollars. The worst case includes Kalshi's
taker fee, `ceil(0.07 × multiplier × contracts × price × (1 − price))`, which
is largest at 50¢ (baseball's multiplier is 0.5).

**Hedging bonus bets.** The hedge command covers a sportsbook bonus bet with
Kalshi contracts and prints the best second-sportsbook hedge beside it, so you
can use whichever is better.

**Safety checks.** Each one rejects the opportunity:

| check | why |
|---|---|
| same league, both teams, and Kalshi's ticker date within 1 day of the game | Kalshi's "occurrence" time is not the kickoff, but the date in its ticker (`26NOV29`) is reliable. Two possible matches are rejected, never guessed. |
| `kalshi_price_mismatch` | If Kalshi and the licensed books disagree by more than 15 points on who is favoured, the teams are probably matched wrong. |
| `no_licensed_book_price` | Only offshore books price the game. |
| NFL ties | Kalshi settles a tie at $0.50 per contract; sportsbooks refund a two-way moneyline. The tie is an explicit outcome and counts toward an arb's worst case. |
| book depth | Never buys more contracts than the best ask offers. |
| `too_good_to_be_true`, `edge_too_thin`, `starts_too_soon`, `rounding_or_fees_kill_edge` | Same rules as the sportsbook scanner. |

**What the first live run found (2026-11-28).**

- Kalshi listed 292 games. Every NFL and NHL game the books priced matched a
  Kalshi game, and no game matched twice.
- **One arb** cleared every gate: Hornets at FanDuel against the Nets on
  Kalshi, $2.46 locked on $488 (0.5%).
- **Bonus hedging:**
  - near even money, a second sportsbook was slightly better, because
    Kalshi's fee peaks at 50¢;
  - with a long-underdog bonus and the hedge on the favourite, Kalshi was
    often clearly better. One example locked $18.09 against $14.77 at a
    sportsbook;
  - overall, Kalshi won on about a third of the bets.

**Not covered here.** Kalshi and a sportsbook can treat a postponed game
differently: Kalshi resolves at a "fair price" if the game doesn't start
within 48 hours, and sportsbooks usually void the bet. The engine doesn't
place Kalshi orders: it prints the exact order (`buy 113 YES on
KXNBAGAME-26NOV28PHIHOU-HOU @ $0.83`) for you to place.

### The gates, and how the Arber dies

The trading desk's rule applies here too: a gate **rejects** an opportunity. It
never just shrinks the stake. Every scan prints what each gate stopped.

| failure mode | what happens | gate / mitigation |
|---|---|---|
| **Missing outcome** | A book lists only Home/Away on a match that can draw, so the "arb" leaves the draw uncovered. | `incomplete_market`: books are grouped by their *exact* outcome set. A set that is a strict subset of another is rejected. Football 1X2 must include the draw. |
| **Mixed lines** | +4 at one book combined with −3.5 at another is two different bets. | Spreads/totals only combine at an identical line. |
| **Price moves before leg two** | You end up holding one side unhedged. | `stale_quote` (prices older than 3 min), `starts_too_soon` (15 min lead). The CLI tells you to place the shortest price first. |
| **Palpable error** | A book voids an obvious mistake, leaving your other leg naked. | `too_good_to_be_true`: anything over 8% is rejected, in the arb, lay and hedge scanners. |
| **Account limited** | Books cap winning players. Arbers get limited fastest. | `edge_too_thin` skips sub-0.5% arbs; whole-dollar stakes; `max_stake_per_book_usd`. |
| **Rounding** | Rounded stakes can wipe out a thin edge. | Every floor/ceil combination is checked for best *worst-case* profit. `rounding_kills_edge` otherwise. |
| **Exchange commission** | 5% of winnings turns a 1% arb negative. | Exchange prices are netted before the arb maths. |
| **Different settlement rules** | e.g. a tennis retirement or overtime counts at one book and not the other, so one leg is voided. | Not automatable: read both books' rules on any sport where this applies. Record voids in the ledger. |
| **Unlicensed book** | An offshore book refuses or delays a payout, and you have no regulator to go to. | Offshore books are excluded from every scanner by default (`allow_offshore_books: false`). |
| **Capital lock-up** | Money sits at books until games settle. | `ledger` shows money tied up per book. |

### The honest caveat

- The engine guarantees the **arithmetic**, not the **execution**. A locked
  profit is only real once every leg is placed at the quoted price and every
  leg stands.
- Arb margins are small: 1–3% per arb is typical, a few dollars to tens of
  dollars at these stakes. Promotions pay more but run out. Sooner or later,
  your accounts get limited.
- `data/sample_odds.json` is **synthetic**. It was built to exercise every
  gate. Its prices are not real quotes from the bookmakers named in it.
- The live adapter was run against The Odds API on 2026-11-28: 173 games
  across 9 US sportsbooks parsed cleanly. That run found no pre-game arbs. The
  28 raw candidates were all games already in progress, which the
  `starts_too_soon` gate rejected. Bonus-bet conversions were available at
  roughly 47% (near even money) to 72% (long underdogs).
