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
that very few real setups can keep.

## Contradictions in the prompt, and how the code settles them

| prompt says | conflict | code does |
|-------------|----------|-----------|
| "Win_Probability < 85% → do not trade" and Tier 3 = 75–84% and "70–90% allocate 10–15%" | Tier 3 and the 70% rule can never fire under an 85% floor | Floor is `bankroll.min_win_probability: 85`. Tier 3 only exists if you lower it to 75. Directive 2's sizing ("up to 30%…") is the same as the tier table; the table wins. |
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
