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
  desk/                  the five-agent desk (see below)
    rules.py             DeskRules (frozen) + RuleBook: one change per day
    agents.py            Finder, Auditor, Judge, Stager, Closer
    market.py            synthetic tape of ~1,500 new pairs/day
    engine.py            book, limits, daily stop, logs, 08:00/20:00 reports
  cli.py                 backtest / desk / fmea / doctor / live (guarded)
config/desk.yaml         the desk's rules, one value per prompt line
prompts/five-agent-desk.md  the prompt, setup, and line-to-code map
tests/                   65 tests, each mapped to a failure mode, invariant, or rule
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

## The five-agent desk

A second desk, built from a single prompt (`prompts/five-agent-desk.md`). A
coin moves left to right and any agent can kill it:

```
Finder (rules 1-2) -> Auditor (rules 3-4) -> Judge (80+) -> Stager (rules 5-6) -> Closer (rule 7, exits)
```

| Rule | Value | Agent |
|---|---|---|
| 1 | liquidity under $20,000: skip | Finder |
| 2 | older than 6 hours: skip | Finder |
| 3 | top 10 holders above 35%: kill | Auditor |
| 4 | dev above 5% or mint not renounced: kill | Auditor |
| 5 | size = 4% of the current book | Stager |
| 6 | stop -25%, set before entry, never moved down | Stager / Closer |
| 7 | dev sends tokens toward an exchange: sell everything | Closer |

Exits take 50% at +100% and 25% at +200%, then trail the rest 30% below
the peak. Limits are 6 open positions, 3 entries per hour and 3% max slippage.
A -10% day halts new entries until 00:00 UTC. The desk never averages down
and never re-enters a coin it was stopped out of. A $100 cap is never topped up.

Rules are a frozen dataclass. Only `RuleBook.amend` changes them, one per
day, logged with the old value. An optional time stop (`max_hold_s`) is the
one addition to the prompt. It is off by default, ready as a one-line change.

```bash
PYTHONPATH=src python -m cody desk                               # 9 days, $100
PYTHONPATH=src python -m cody desk --seed 3 --amend 9:trail_pct=0.25
PYTHONPATH=src python -m cody desk --amend 2:max_hold_s=86400    # try the time stop
```

Output in `outputs/desk/`: `desk_log.txt` (KILL / TRADE / EXIT / HALT /
RULE CHANGE lines), `reports.txt` (08:00 and 20:00, with the HONESTY line),
`trades.csv`, and `summary.json`.

```
d1 00:43  KILL  rule 3  top 10 hold 50%  $XIZWP
d1 01:06  KILL  judge  score 62 < 80  $JWUMWT
d1 20:00  REPORT  Balance $98.92. Trades 1, wins 0, losses 1. Top kills: rule 1 (686), rule 3 (32), rule 4 (10). HONESTY: Losses came from: rule 6 stop. Not a rule break.
```

### Paper mode: the same desk on live pairs

```bash
export SOLANA_RPC_URL="https://..."      # a keyed Solana endpoint (Helius, etc.)
PYTHONPATH=src python -m cody paper      # runs until Ctrl-C; --hours N to stop
```

The Finder reads new Solana tokens from DexScreener, and the Auditor reads
holders, mint authority and the pump.fun creator from the chain. The Closer
re-prices open positions every 30 s and polls the dev wallet's balance
(rule 7). It never signs anything. Positions are priced at the live pool price
with the backtest's slippage and fees. Everything appends to `paper/`
(`desk_log.txt`, `reports.txt`, `trades.csv`), and the book is saved to
`paper/state.json` every tick so a restart picks up where it stopped.

#### Leave it running for a week

```bash
cp .env.example .env          # put your Helius (or other) RPC key in it
scripts/install-mac.sh        # Mac: starts now and at every login
scripts/install-linux.sh      # Linux server: systemd user service
# Windows (PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1
PYTHONPATH=src python3 -m cody paper-status    # how is it doing?
```

`scripts/run-paper.sh` (or `run-paper.ps1`) builds a `.venv` on first run,
restarts the desk if it ever exits, and on a Mac keeps the machine awake
while it runs. Each installer takes `--remove` (`-Remove` on Windows) to
undo it. `.env` is ignored by git.

The Auditor's rule 3 counts linked wallets as one holder. Wallets whose token
accounts were paid for by the same funder are merged into one operator before
the 35% check, so splitting supply across many wallets doesn't pass. Any chain
read that fails is a kill ("if unsure, skip"), never a pass. The public Solana
node rate-limits the holder lookup, so a keyed endpoint is needed for the
Auditor to clear anything.

Discovery is the free tier's limit. DexScreener has no "every new pair" feed,
so the Finder reads the newest token profiles and community takeovers, a
subset of launches. Paid boosts are not used (that would be buying because it
trends).

The pair tape is synthetic, like the rest of the backtests here. It tests that
the rules hold, not what they earn.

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
