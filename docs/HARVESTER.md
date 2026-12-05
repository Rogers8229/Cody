# The Harvester — a Kalshi bot that has to prove itself first

The Harvester is a prediction-market engine for [Kalshi](https://kalshi.com), a
CFTC-regulated exchange where every contract pays $1 or $0 and you trade
against other people, not the house. It does four things:

1. **Collects real history.** Every settled market (parlays excluded) with its
   hourly bid, ask, volume and intra-hour extremes, straight from Kalshi's public
   API. No account needed.
2. **Tests every simple rule on that history, after fees, out of sample.**
3. **Scans live markets** for whichever rules survived.
4. **Paper-trades them** in an append-only ledger settled by Kalshi's real results,
   so a rule earns a forward track record before any money goes in.

The bot only ever trades rules that passed step 2. If none pass, it says so and
does nothing. That is a feature.

---

## The study

### What a rule is

| dimension | values |
|---|---|
| window | 1–3h, 3–12h, 12–48h, 48–168h before the scheduled expiry |
| price of the contract bought | 2–10¢, 10–30¢, 30–70¢, 70–90¢, 90–98¢ |
| how you buy | **taker**: pay the ask and the taker fee. **maker**: rest a bid at the best bid, no fee on most series |
| category | Sports, Crypto, Financials, Commodities, Weather, Economics, Entertainment, Politics, Mentions, Other, or all |

A rule enters a market at the first hourly bar in its window where the gates
pass and the price is in its band, on the YES or the NO side, and holds to
settlement.

### The gates (each one rejects)

- spread wider than 10¢,
- fewer than 200 contracts traded *before* the entry bar,
- the market already closed,
- order smaller than 10 contracts after sizing (Kalshi rounds every order's fee
  up to the next cent, so tiny orders pay several times the quoted fee).

### Fees

`ceil_to_cent(0.07 × multiplier × contracts × P × (1 − P))` per taker order;
makers pay nothing except on `quadratic_with_maker_fees` series (rate 0.0175).
Fees are costed on 100-contract orders.

### How maker fills are modelled

A resting bid that never fills costs nothing, so the fill rule decides
everything. The study reports two bounds:

- **maker (pessimistic, the one rules are chosen on):** the bid fills only if
  the market later trades or offers *strictly through* it. You are then filled
  exactly when the price is moving against you, which is adverse selection,
  the way market makers actually lose money.
- **touch (optimistic, reported, never selected):** the bid fills if the market
  merely reaches it, as if you were always first in the queue.

The truth is between the two. A bid rests for 2 hours, then is cancelled and
re-posted at the new best bid.

### Look-ahead traps it avoids

- **Timing.** Kalshi's `close_time` on a settled market is when trading
  *actually* stopped, and many markets stop early *because* the event happened.
  Measuring "hours before close" from it hands the backtest the answer. The
  study measures from `expected_expiration_time`, fixed when the market is
  listed.
- **Liquidity.** Gates use only volume traded before entry, not the final total.
- **Rule choice.** Rules are chosen on the first 60% of the period (TRAIN) and
  scored only on the rest (TEST). With ~150 cells, a few always look good by
  luck: TEST is the referee.
- **Correlation.** Ten temperature strikes of one day are one bet, not ten.
  Errors are clustered by event; the portfolio caps trades per event.

### The crypto fair-value study

For "BTC/ETH/SOL/XRP above $K at time T" ladders, the study prices each
contract from Binance spot with a driftless lognormal and EWMA volatility,
corrects spot to Kalshi's settlement index using only *earlier* settlements,
and asks two questions on minute-level quotes:

1. Does the model forecast outcomes better than Kalshi's own mid price (Brier score)?
2. Does buying when Kalshi is cheaper than fair value by a margin make money
   after fees, with the margin chosen on TRAIN and scored on TEST?

---

## Running it

```bash
# 1. collect (≈ 1 hour for 60 days; resumable; four workers in parallel)
for o in 0 1 2 3; do
  python -m cody kalshi collect --db data/parts/k$o.sqlite --days 60 --stride 4 --offset $o &
done; wait

# 2. the study (writes the rules that held up out of sample into a bot config)
python -m cody kalshi study --db data/parts --bot-config config/kalshi_bot.json

# 3. crypto fair value
python -m cody kalshi crypto-collect
python -m cody kalshi crypto-study

# 4. live signals and paper trading (no account, no money)
python -m cody kalshi scan   --config config/kalshi_bot.json
python -m cody kalshi paper  --config config/kalshi_bot.json --loop --every-min 60
python -m cody kalshi status --config config/kalshi_bot.json
```

The paper bot settles every position from Kalshi's own result and rebuilds its
state from the ledger on each run, so it can be stopped and restarted freely.
Placing real orders is deliberately not wired in: Kalshi's trading API needs a
signed key, and it should only be added after the paper ledger has matched the
study for long enough to matter.
