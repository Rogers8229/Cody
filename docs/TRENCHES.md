# Trenches: Cody's desk for liquid crypto (no memecoins, no arbitrage)

**What it is.** A multi-bot trading desk for the top 30 most-traded coins
(memecoins and stablecoins are refused in code). It trades every day, takes
both sides on perpetual futures, sizes every trade from its stop, and runs
behind a hard risk layer that no bot or model can override. Every quarter it
re-picks its own settings from a fixed menu, using only the past two years.

**What it did.** On real Binance data, after fees, slippage and real funding:

| test | result | BTC buy & hold |
|---|---|---|
| **Walk-forward, unseen quarters only** (2022-03 to 2026-11) | **+97%** total, +15.4%/yr, worst drop 42%, Sharpe 0.56 | +38%, worst drop 67%, Sharpe 0.38 |
| of which 2022-03 to 2024-09 | +102%, +31%/yr, worst drop 28% | +47% |
| of which 2024-10 to 2026-11 | **-2.4%**, worst drop 42% | -5.9%, worst drop 53% |
| Current champion desk, full history (2020-03 to 2026-11) | $10,000 to $82,720, +36.8%/yr, worst drop 35%, 2,918 trades | $10,000 to $69,791, worst drop 77% |

**Verdict: paper trading only.** The edge is real and robust on 2020-2024
(it beats random entries 100% of the time and survives double costs and
every nearby setting), but in 2025-2026 it was weak and the desk went
roughly flat with a 42% drawdown. Nothing here justifies real money until
the paper trader has 30+ trades per bot that look like the backtest. That
decision is yours, not the program's.

**Backtests are not promises.** Every number below is a simulation on past
data. Real trading adds things a simulation only approximates.

---

## 1. The strategy, rule by rule

### Market and data
- **Coins:** each day, the 30 most-traded coins by trailing 30-day volume,
  out of 122 candidates. Coins enter when they get liquid and leave when they
  fade or are delisted. Memecoins (DOGE, PEPE, WIF, ...) and stablecoins are
  refused even if added to the config by hand.
- **Data:** Binance USD-M perpetuals, 1-hour candles and funding,
  January 2020 to November 2026, from Binance's public archive. Every file is
  checked against Binance's published SHA-256. Dead coins (LUNA, FTT, MATIC, ...)
  stay in, so the test is not flattered by survivors. Gaps stay gaps; a missing
  price is never guessed. Holes in Binance's monthly files were patched from
  its daily files (only ICP still misses 122 hours). See `data/binance_um/sources.md`.
- **Timing:** decisions use closed candles only and fill at the next candle's
  open. A test recomputes every signal on data cut off at a past moment and
  checks nothing changes (no lookahead).

### The regime switchboard (BTC's daily chart, closed days only)
- **trend up:** price above a rising 50-day average
- **trend down:** price below a falling 50-day average
- **range:** anything else, or 4+ crosses of the average in 20 days
- **high volatility:** the day's range is more than 2x its 30-day norm
- **crisis:** BTC -6% in 4 hours or -10% in 24 hours pauses new trades for
  12 hours. Open trades keep their stops.

### The bots that trade (champions)

**Trend Rider** (4-hour candles), both sides
- **Short** when a 4h candle closes below the lowest low of the previous 20,
  below its 200-candle average, on volume above its 20-candle average. Skip if
  funding is in its bottom 20% of the last 90 days (shorts already crowded).
- **Long**: the mirror image, only on the 10 most-traded coins, and skip if
  funding is in its top 20% (longs crowded and paying to stay in).
- **Stop:** 2x the 4h ATR from entry. **Exit:** a close beyond the last 10
  candles' extreme, or a trailing stop 3.75x ATR behind the best price
  (3x in the base desk; the walk-forward currently picks 3.75x).
- **Who pays:** late buyers and slow reactions in trends; in downtrends,
  forced sellers. Altcoins bleed in clean trends far more than they rise in them.
- **Evidence (2020-03 to 2024-09, alone):** shorts +0.14R a trade, t = 5.2,
  profitable in 4 of 5 years; longs +0.08R, t = 1.7.

**Rotator** (daily, weekly rebalance), long only
- Every Monday 00:00 UTC, hold the 3 coins with the best 30-day return among
  the top 30, **only while BTC is above its 100-day average**.
- **Exit** when a coin falls out of the top 6 or BTC drops below its average.
  **Stop** 3x daily ATR.
- **Who pays:** flows that keep chasing the strongest coins.
- **Evidence:** +0.24R a trade, t = 2.2; every lookback tried (14, 30, 60 days)
  was profitable.

### The graveyard (tested, lost, not traded)
Run exactly as written in the prompts, on 2020-03 to 2024-09:

| bot | source prompt | trades | avg per trade | why it is benched |
|---|---|---:|---:|---|
| Breakout Scout (1h 20-bar breakout, 2R target) | Market Scout | 30,291 | -0.16R | loses even before fees: 1h breakouts snap back |
| Dip Buyer (RSI < 30 above the 200 average) | Hedge Fund bot 2 | 2,445 | -0.13R | loses even before fees |
| Squeeze Breaker (Bollinger squeeze breakout) | Hedge Fund bot 4 | 7,454 | -0.06R | fees eat the small edge |
| Funding Hunter (fade extreme funding) | Hedge Fund bot 3 | 2,559 | -0.06R | crowds stayed crowded |
| Wick Catcher (liquidation-wick buys) | Hedge Fund challenger bench | 1,721 | about 0R | no edge after costs |

The whole desk as the prompts wrote it lost **-73%** over that period
(16,333 trades, fees of $4,455 on a $10,000 account). A benched bot can come
back: run it on paper beside the champions and promote it only if it beats
them for two weeks (the Strategy Lab's evolution loop).

### Why it does not reject every coin
Two kinds of rules, on purpose:
- **Safety gates reject:** bad data, kill switch, daily loss limit, crisis
  pause, shorts on a spot venue, coin already held, desk or bot full, a
  position under $10.
- **Quality never rejects; it sizes.** Setup grade A/B/C = 1.0x/0.8x/0.6x.
  The learning loop adds 0.25x to 1.5x. Caps (heat, leverage, correlation)
  shrink a trade to what fits instead of skipping it.

### Sizing
`size = equity x risk% / (distance to stop + round-trip costs)`, then capped.
Example: $10,000, 1% risk, entry $100, stop $94, costs 0.2% round trip:
`$100 / ($6 + $0.20) = 16.13 units = $1,612.90`, which loses $100.00 at the
stop. On a $100 account the same trade is $16, close to the $10 minimum order,
so a small account holds only a few positions at once.

### Hard limits (Trenches mode; plain code, `src/cody/trenches/risk.py`)
| limit | value |
|---|---|
| risk per trade | 1% of equity, never more |
| total open risk ("heat") | 8% |
| same-side risk in BTC-correlated coins | 5% |
| open positions | 15 |
| leverage | 2x (1x on spot) |
| daily loss | -4%: no new trades until the next UTC day |
| kill switch | -20% from the peak: no new trades; stops stay. Paper trading waits for you (`windows\resume-after-kill.bat`), then trades at half size until a new high. Backtests stand in for your review with a 30-day pause |
| chase gate | skip the fill if price ran 0.75 ATR past the signal |

### The learning loop
- A scoreboard per **bot x regime x side**. Each cell's average R is shrunk
  toward zero until it has 20+ trades and slowly forgets old trades.
- **Size follows evidence:** 0.25x for a losing cell (it keeps trading small,
  so it can show it recovered), up to 1.5x for a winning one.
- **Evidence beats the map** (in the "override" desks): a cell the
  switchboard turned off trades full size after 30+ trades averaging
  above +0.05R, and an "on" cell drops to probe size below -0.05R.
- **Bench:** 40+ trades with a t-statistic below -2 sits out 30 days.
- **Post-mortem label on every loss:** A normal, B execution (lost much more
  than 1R), C wrong regime, D broken edge. Only B, C and D call for a change.
- The paper trader starts with the backtest's scoreboard
  (`config/trenches_learner.json`), not from zero.

### The self-tweaking part: walk-forward champion
Every quarter the desk scores 12 pre-declared versions of itself on the
previous 24 months and trades the best one for the next 3 months. The menu
(`src/cody/trenches/walkforward.py`): base; evidence-overrides-map; short only
coins weaker than BTC; shorts in every regime; no longs; entry 15/25 candles;
trailing stop 2.25/3.75 ATR; and combinations.

| quarter | desk picked | its 24-month Sharpe | result |
|---|---|---:|---:|
| 2022-03 | override entry15 | 1.62 | +12.7% |
| 2022-06 | override trail3.75 | 1.65 | +17.3% |
| 2022-09 | override trail3.75 | 1.64 | -0.9% |
| 2022-12 | override trail3.75 | 1.63 | +37.6% |
| 2023-03 | override trail3.75 | 1.52 | -9.0% |
| 2023-06 | override trail3.75 | 1.49 | -3.8% |
| 2023-09 | override trail3.75 | 1.35 | +11.4% |
| 2023-12 | no_longs+weaker+override | 1.39 | -8.8% |
| 2024-03 | override trail3.75 | 1.07 | -1.2% |
| 2024-06 | shorts_everywhere+weaker | 0.87 | +28.7% |
| 2024-09 | shorts_everywhere+weaker | 0.93 | -12.5% |
| 2024-12 | no_longs+weaker+override | 0.83 | +24.3% |
| 2025-03 | shorts_everywhere+weaker | 1.10 | +15.3% |
| 2025-06 | shorts_everywhere+weaker | 1.37 | -14.7% |
| 2025-09 | override entry25 | 0.98 | +16.2% |
| 2025-12 | override | 0.95 | +8.6% |
| 2026-03 | override | 0.93 | -14.9% |
| 2026-06 | no_longs+weaker+override | 0.74 | -6.3% |
| 2026-09 | override trail3.75 | 0.53 | -10.2% |

**Desk for December 2026 to February 2027:** `override trail3.75`
(`config/trenches_champion.json`). The falling 24-month Sharpe in the
right-hand column is the clearest warning sign on this page.

### The aggression dial
| | cautious | balanced | **trenches** (default) |
|---|---|---|---|
| risk scale | 0.5x | 0.75x | 1x |
| positions | 6 | 10 | 15 |
| heat / correlated heat | 4% / 2.5% | 6% / 4% | 8% / 5% |
| daily loss / kill switch | -2% / -10% | -3% / -15% | -4% / -20% |
| probe trades in off regimes | no | no | yes |
| 2020-03 to 2024-09 | +7.7%/yr, worst drop 12.5% | +21.7%/yr, 23.6% | +38.1%/yr, 31.0% |
| 2024-10 to 2026-11 | -7.2% | -21.8% | -6.3% |

Aggression here means trading more coins with more positions open at once.
It never means a bigger bet per trade: no trade risks more than 1%, because
an account that blows up stops learning.

### Venue
Perpetual futures with shorts are where the edge is. **Spot (long only):**
$10,000 became $16,013 over 2020-2026 (+7.2%/yr), flat since 2024-10.
Costs matter: the backtest assumes 0.05% taker fees plus 0.05-0.10% slippage
per side. Kraken spot charges about 0.25-0.40% per side at the lowest tier,
which would cut deeply into these results. Check your own fee page.

---

## 2. The proving ground (every test from the Hedge Fund prompt)

`python -m cody trenches prove --desk "override trail3.75"`; full table in
`outputs/trenches/proving_ground.md`.

| test | Trend Rider | Rotator |
|---|---|---|
| 1 reason: who pays | written down | written down |
| 2 still profitable at 2x costs | **pass** (+0.09R) | **pass** (+0.22R) |
| 3 out of sample (2024-10 onward) | fail: +0.04R, t 0.9 | fail: +0.07R, t 0.7 |
| 4 robustness: nearby settings | **pass** (12 of 12 profitable) | **pass** (8 of 8) |
| 5 luck check: t-stat and deflated Sharpe after 58 variants | fail: t 5.2, but deflated Sharpe 0.74 < 0.9 | fail: t 2.2, deflated Sharpe 0.58 |
| 6 beats random entries with the same exits | **pass** (100% of 10 runs) | **pass** (100%) |
| 7 no lookahead | **pass** (tests/test_trenches.py) | **pass** |
| 8 30+ paper trades close to the backtest | pending | pending |

Every variant I tried is logged in `outputs/trenches/research_log.jsonl`
(58 counted), so the luck check is honest about how many shots were taken.

---

## 3. The overnight question: $100 in, $2,000 profit by morning?

That is +2,000% in 24 hours. Replayed on all 2,465 real nights since March 2020
(hourly highs and lows, fees, liquidation; `python -m cody trenches moonshot`):

| how | leverage | nights it worked | nights wiped out | average morning balance from $100 |
|---|---:|---:|---:|---:|
| all-in BTC long | 125x | 3 (0.12%) | 87% | $51 |
| BTC in yesterday's direction | 125x | 4 (0.16%) | 89% | $45 |
| all-in BTC long | 50x | 1 (0.04%) | 50% | $90 |
| best coin, picked after the fact (impossible) | 125x | 312 (12.7%) | 27% | $722 |

The desk's own best day in seven years was +24.8%: $24.76 on $100. At its
average day (+0.106%), making $2,000 a day takes an account of about $1.9 million.
The honest path to bigger numbers is time and capital, not leverage.

---

## 4. Run it on your PC (Windows, no Docker)

1. Install Python 3.11+ from python.org (tick "Add python.exe to PATH").
2. Double-click `windows\start-trenches.bat`. The first run installs numpy,
   pandas and pyyaml into `.venv-trenches` and loads prices (about 5 minutes),
   then it updates every hour. Leave the window open; keep the PC awake.
3. `windows\brief.bat` prints the morning brief. The journal is in
   `paper_trenches\journal`.
4. If the kill switch trips, the brief says so and the desk stops opening
   trades (open trades keep their stops) until you double-click
   `windows\resume-after-kill.bat` and type YES.

Pretend money, real Kraken prices, no account, no keys. There is no code in the
program that can place a real order (a test checks for it). Kraken spot prices
stand in for perpetual futures, so shorts are simulated and no funding is
charged. Options: `--equity 100`, `--backfill-days 10`, `--venue spot`.

A real run on 2026-12-11, opened with 10 days replayed on real candles during
the December selloff (BTC $59.5k to $46.7k): 10 closed trades, 60% winners,
+0.61R average, $1,000 to $1,056.19, six shorts open. Ten trades prove nothing;
the verdict needs 30+.

Other commands (with the data downloaded: `python -m cody trenches fetch`):

    python -m cody trenches backtest [--desk NAME] [--mode cautious|balanced|trenches] [--venue spot]
    python -m cody trenches walkforward      # re-picks the desk; writes champion.json
    python -m cody trenches prove --desk NAME
    python -m cody trenches moonshot

---

## 5. What I took from your prompts, and what I left out

| strength | from | where it lives |
|---|---|---|
| five bot cards, regime switchboard, capital/risk split | One Person AI Hedge Fund | `bots.py`, `regime.py`, `config.py` |
| proving ground: 8 tests, 2x costs, walk-forward, Monte Carlo, deflated Sharpe, random-entry baseline | Hedge Fund, +EV Desk, Strategy Lab | `evaluate.py` |
| champion, challengers, graveyard, evolution loop | Adaptive Strategy Lab | `walkforward.py`, graveyard cards |
| post-mortem types A/B/C/D, drift and bench rules | Hedge Fund | `learn.py` |
| shrink estimates toward the base rate, no verdict under 30 trades | +EV Desk, FOMO copilot | `learn.py` |
| risk in plain code that no model can override | Gemini desk, Fable prompt | `risk.py` |
| decide on bar N, trade on bar N+1; no lookahead; t-stat bar; count every attempt | Gemini research desk | `engine.py`, `research_log.jsonl` |
| a model's memory of history is lookahead: LLM decisions only on post-cutoff data | Fable prompt | no LLM in the order path at all |
| 20-bar breakout with volume, stop at the signal bar, stop-first on ambiguous bars | Market Scout | `breakout_scout` (graveyard), engine fill rules |
| re-check right before the fill, chase gate | FOMO desk executor | engine step 3 |
| MODE: PAPER first line, morning brief, worst news first, numbers only | many | `paper.py`, `report.py` |
| real data only, sources logged, checksums, gaps never guessed, keep dead coins | Strategy Lab, Hedge Fund data rules | `data.py` |
| verdict card: answer first, confidence, what would flip it | godmode prompts | this document |

Left out, on purpose:
- **Jailbreak prompts** (VXNQR, MRFX, NEON): nothing about trading.
- **Referral and affiliate links** (FOMO `/r/...`, VEST code SIMPLE) and
  product plugs (AgenKit, "Jev" at console.typesafe.ai): nothing depends on them.
- **Memecoin-only rules** (rug checks, bundles, whale wallets): this desk is
  for everything except memecoins; those live in Cody's other desk.
- **Arbitrage** (the Price-Gap Lab), as you asked.
- **Untested magic numbers** ("140 wallets", "sell 40% at 1.6x"): every number
  here was tested or is labelled a hypothesis.
- **"Close everything at -12%":** the kill switch stops new trades and keeps
  the stops instead of selling at the worst moment.

---

## 6. What could I be wrong about?

- **The edge is decaying.** The champion's 24-month Sharpe fell from 1.65
  (2022) to 0.53 (2026), and the unseen 2024-10 onward stretch was flat.
  Altcoin shorts may be crowded now.
- **Some choices were made on the data used to judge them.** The switchboard,
  the long-side filters and the menu were chosen on 2020-2024. The walk-forward
  result is the honest number; the "champion, full history" number is not.
- **Kill-switch settings swing results a lot** (from -13% to +19% on
  2024-2026 between nearby settings). The edge is small next to path luck.
- **Execution:** real fills during crashes, shorting limits, exchange outages
  and your actual fee tier are approximated, not tested.
- **Perps access:** the edge needs shorts. If your exchange or country does
  not allow perpetual futures, the spot result (+7%/yr) is the relevant one.

## 7. Where the evidence lives
- `outputs/trenches/walkforward.md`, `proving_ground.md`, `moonshot.md`,
  `backtest_*/scorecard.md` (written by the commands above; not committed)
- `outputs/trenches/research_log.jsonl`: every variant tried
- `src/cody/trenches/`: the code; `tests/test_trenches.py` and
  `tests/test_trenches_rules.py`: 50 tests, one or more per risk and
  learning rule. Each rule was checked by breaking it on purpose (20 code
  changes, from deleting the daily loss gate to letting the engine trade a
  rejected order); every break made a test fail.
