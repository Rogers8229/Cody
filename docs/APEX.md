# APEX-MICRO — the $150 desk

APEX-MICRO is the "$150 micro-cap meme coin desk" prompt turned into code on top
of Cody. It analyzes Solana and Base tokens using six agents, sizes positions
from a $150 bankroll, and manages exits with the Judge. **It only paper trades.**
Nothing in `src/cody/apex/` holds a key, signs a transaction or calls a DEX router.

```bash
# one token: memo + JSON decision matrix
PYTHONPATH=src python -m cody apex analyze <mint> --chain solana
PYTHONPATH=src python -m cody apex analyze <0x...> --chain base

# add Oracle inputs you collected yourself (no social feed is wired in)
PYTHONPATH=src python -m cody apex analyze <mint> --sentiment my_read.json

# open a paper position if the decision is BUY, then manage it
PYTHONPATH=src python -m cody apex analyze <mint> --record
PYTHONPATH=src python -m cody apex review

# rank what DexScreener is surfacing right now
PYTHONPATH=src python -m cody apex scan --limit 8

# save a token's data, replay it offline later
PYTHONPATH=src python -m cody apex snapshot <mint> --out snaps/x.json
PYTHONPATH=src python -m cody apex analyze --snapshot snaps/x.json
```

Settings are in `config/apex.yaml`. Unknown keys are rejected. The paper ledger
is `outputs/apex_ledger.json`.

A sentiment file can hold any of: `x_mentions_1h`, `mention_velocity`,
`influencer_tier` (1 = 100k+ followers, 2 = 10k–100k), `top_influencers`,
`narrative`, `narrative_alignment` (0–1), `sentiment_polarity`,
`unique_wallets_15m`, `whale_buys_5m`.

## Where the data comes from

| agent | source | what it really measures |
|-------|--------|-------------------------|
| Scout | DexScreener | 5m volume vs. the hour's 5m pace; market cap band. **Unique wallets are not public on DexScreener**: the default is 5-minute buys × 3, labelled as a proxy. Supply the real number in a sentiment file if you have it. |
| Forensicist (SOL) | RugCheck | mint/freeze authority, Token-2022 extensions (transfer hook, permanent delegate, pausable, fees), liquidity-weighted LP burned/locked share, top 10 excluding pools and lockers, insider networks, risk flags |
| Forensicist (Base) | GoPlus + honeypot.is | honeypot and buy/sell simulation, taxes, mintable, owner powers, LP burn/lock, holders, deployer's earlier honeypots |
| Oracle | **none** | No X/Telegram/Discord feed is connected. Without a sentiment file the Oracle reports NO DATA, and by default does not block a trade (`oracle.require_trigger: false`). |
| Quant | GeckoTerminal 1m candles | RSI 1m/5m, buy share, price-up-on-falling-volume, Monte Carlo |
| Judge | DexScreener (on `review`) | price, leader-asset 5m move (WIF on Solana, BRETT on Base), fresh rug score |

A check that cannot be verified counts as failed. If RugCheck is down, every
token is REJECTED, not bought.

## Backtest

```bash
# real 1-minute candles: ~60 young Solana pools + WIF (about 15-25 minutes,
# GeckoTerminal rate-limits hard; resumable, cached in outputs/apex_data/)
PYTHONPATH=src python -m cody apex collect

# replay them through the six agents and the Judge, three rule variants,
# plus a calibration check of the Quant's win probability
PYTHONPATH=src python -m cody apex backtest

# the same engine on Cody's synthetic market instead
PYTHONPATH=src python -m cody apex backtest --synthetic --days 30
```

Results go to `outputs/apex_backtest/<real|synthetic>/`: `report.md`,
`report.json`, `trades_<variant>.csv`, `equity_<variant>.csv`.

**How the replay works.** Every minute, for every token: a BUY decided at the
previous candle's close fills at this candle's open, plus expected price
impact and $0.50 gas. The Judge then runs over the candle, assuming the
worst order inside it: open, low, high, close. Stops fill at the stop level,
or at the open if the price gapped through it. Take-profits fill at their
level, and a stop and a take-profit in the same candle count as a stop.
After that, the Scout checks the close, and if it fires, the full
`analyze()` runs: the same code as `cody apex analyze`.

**What a replay cannot know, and assumes instead:**

| missing history | assumption |
|-----------------|------------|
| buyer counts | Scout's buyer condition off (velocity only) |
| contract and holder forensics | every token passed the gates with rug risk 10: Tier 2 at best, never Tier 1 |
| social data | none (the Oracle does not block by default anyway) |
| pool depth over time | today's depth, scaled as √price (constant-product pool) |

So the real-data backtest tests **timing and exits** (Scout, Quant, Executor,
Judge). It does not test the Forensicist. A real desk would also lose trades
to rugs the gates miss, and would skip some winners the gates reject.

**Sample bias.** GeckoTerminal only lists pools by *current* activity (its
new-pools feed reaches back about 3 minutes on Solana). The sample is "the
most-traded pools created 2–72 hours before collection". Tokens that died
quietly are missing. That flatters a long-only strategy, so treat real-data
results as an upper bound.

**Variants.** `as-written` is the prompt's rules. `tier3` lowers the floor to
75%, opening Tier 3's 75–84% band. `no-quant` drops the floor so that every
Scout trigger that passes the gates buys (at Tier 3 below 85%). This shows
whether the Quant's filter adds anything over the Scout alone.

**Calibration.** At sampled minutes, the report compares the Quant's
P(+50% before −20% within 60 minutes) with what the next 60 closes actually
did. Brier skill above 0 means the Quant beats always predicting the base
rate. Below 0 means it is worse than knowing nothing.

### Results: 6 December 2026 run

Data: the 60 most-traded Solana pools created 2–72 hours before 21:20 UTC on
6 Dec 2026, first 48 hours of each: 49,243 token-minutes between 4 and 6 Dec,
with WIF as the leader asset. Synthetic: Cody's market, seed 7, 30 days, 360
tokens.

| variant | trades | win rate | P&L, $0.50 gas (prompt) | P&L, $0.05 gas | max drawdown ($0.50) |
|---------|-------:|---------:|------------------------:|---------------:|---------------------:|
| as-written | 0 | – | $0.00 | $0.00 | 0% |
| tier3 | 0 | – | $0.00 | $0.00 | 0% |
| no-quant | 46 | 35% | **−$41.54** (−27.7%) | +$7.21 (50 trades) | 34.7% |
| any variant, synthetic | 0 | – | $0.00 | $0.00 | 0% |

- **The rules as written never trade.** The Scout fired 416 times, and every
  time the Quant said less than 75%. In 4,420 sampled minutes the Quant never
  went above 75%; its highest band, 50–75%, came up 30 times.
- **The Quant is overconfident.** Across those samples it predicted 10.2% on
  average, and the event happened 5.3% of the time. Its Brier skill is −0.17:
  worse than always predicting the base rate. At Scout triggers it is −0.30.
  It does rank roughly in order (higher predictions come true more often), but
  its numbers are about twice too high.
- **Without the filter, fees decide the sign.** 34 of 46 trades hit the stop,
  7 of them inside the minute they were bought. At the prompt's $0.50 per
  transaction, fees were about $53, more than the whole loss. Per trade:
  −$0.90 at $0.50 gas (t = −1.3), +$0.14 at $0.05 gas (t = +0.2). Neither is
  distinguishable from zero, and that is before the sample bias above, which
  flatters these numbers.
- **Synthetic market:** no trades. No synthetic pump's volume gets past +130%
  of its own pace. The only surges past +150% are 8 of the 68 rugs, at the
  moment they collapse, when the market cap has already fallen out of the
  $20k–$2M band.

Calibration on real candles (all sampled minutes):

| Quant said | samples | it happened | stop came first |
|-----------:|--------:|------------:|----------------:|
| 0–1% | 2,571 | 0.9% | 3.6% |
| 1–5% | 311 | 5.1% | 21.9% |
| 5–15% | 351 | 10.5% | 39.3% |
| 15–30% | 385 | 9.6% | 38.4% |
| 30–50% | 772 | 14.5% | 29.3% |
| 50–75% | 30 | 36.7% | 53.3% |
| 75%+ | 0 | – | – |

Reproduce: `cody apex collect`, then `cody apex backtest` (add `--gas 0.05`
for the second P&L column). A new collection samples different pools, so the
numbers will move. The pattern is what to check.

## What "Win Probability" means here

The Quant fits per-minute volatility and trend from the last ~2 hours of
1-minute candles. It then simulates 3,000 fat-tailed paths over 60 minutes and
counts how often price reaches **+50% (TP1) before −20% (the stop)**. Recent
trend is kept at 25% strength, because momentum fades.

Without a strong trend, the chance of hitting +50% before −20% is about
ln(1/0.8) / (ln 1.5 + ln(1/0.8)) ≈ **36%**. That is a property of the
barriers, not of the model. To get an honest 85%, a coin must be trending hard
with low noise. **Expect APEX-MICRO to say PASS on almost everything.** In
the first live scan (6 Dec 2026, 8 Solana micro-caps), win probabilities ran
from 0% to 49%. Two tokens were rejected outright: one had an insider network
holding 18.5% of supply, and in the other the top 10 holders had 33%. Nothing
was bought. That is the system working. The prompt's 85% floor is a promise
that very few real setups can keep. The backtest below found none in 49,243
token-minutes.

## Contradictions in the prompt, and how the code settles them

| prompt says | conflict | code does |
|-------------|----------|-----------|
| "Win_Probability < 85% → do not trade" and Tier 3 = 75–84% and "70–90% allocate 10–15%" | The 75–84% band and the 70% rule can never fire under an 85% floor | Floor is `bankroll.min_win_probability: 85`. Tier 3 still fires for setups at 85%+ whose rug risk is 15–20 (too risky for Tier 2's < 15). Its 75–84% band only opens if you lower the floor to 75. Directive 2's sizing ("up to 30%…") is the same as the tier table; the table wins. |
| Rug Risk > 20 → REJECT; Tier 3 allows rug risk < 25 | 20–25 is both allowed and rejected | Reject above 20. |
| Example: BUY at 82% win probability, stop −24%, TP2 +100% | Breaks its own 85% floor, −20% stop and +200% TP2 | Rules win over the example. |
| "If slippage + gas > 5% → ABORT" with 5–15% slippage tolerance | Tolerance alone is ≥ 5%, so every trade would abort | The 5% rule is applied to **expected** cost: constant-product price impact + one transaction's gas. Tolerance is the worst fill accepted. |
| TP1 "sell 50% to recoup principal" | Selling 50% at +50% returns 75% of principal; recouping it needs 66.7% | Sells 50% as written (`tp1_sell_frac`). Set 0.667 for a true free ride. |
| TP3 +1000% "trailing stop activated" | Rule 5 already arms the trail at +100% | TP3 is logged; the trail is already running. |
| "Time decay: no 2x in 4 hours" | Meaning unclear | Exit 100% if the price **never** reached 2× in the first 4 hours. |
| "Update internal heuristics" after a stop | Retuning after each loss on a handful of trades is curve fitting | `review` writes a post-mortem to `ledger.lessons`. Nothing auto-tunes. |
| "Simulate a live feed / do not wait for input" | A language model that invents a feed invents numbers | All numbers come from the feeds above, with sources and gaps listed in the JSON. |
| $65 reserve | — | Kept as 43.3% of the sizing base. A tier is skipped, not shrunk, if it would eat into the reserve. |

## Bankroll rules as coded

- Tiers are a % of $150 until the bankroll reaches $300. From $300 they are a % of the live bankroll.
- Below $100, survival mode: Tier 1 only, at most $10.
- Size never depends on the last trade (same no-martingale test as Cody's Gambler).

## Before you put real money near this

1. Paper trade for weeks with `--record` and `review`. `review` only applies
   exits when you run it, so run it on a schedule (cron every 1–5 minutes). A
   −20% stop checked hourly is not a −20% stop.
2. At $15–$45 sizes, Solana fees are cents but Base gas and MEV are not. The
   $0.50 per-transaction figure is a worst-case assumption, not a measurement.
3. LP burned and mint revoked do not stop the most common micro-cap loss:
   holders dumping. The top-10 and insider gates help, but they are not proof.
4. Live execution is not built. If you add it, it belongs behind Cody's
   `live` guard (`--confirm`, `dry_run`, `max_order_usd`), not in this module.
