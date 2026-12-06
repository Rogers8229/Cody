# Lane A venue cost test: 2026-12-06 (BACKTEST, research only)

Asked: would a cheaper US venue (Kraken or Coinbase) let a Lane A setup pass its exam? Owner approved the test only;
nothing was added to the live desk. Receipts: `data/research/venue_test_2026-12-06.json`,
`data/research/kraken_halfspreads_2026-12-06.json`. Price history: the same 2 years of Alpaca hourly bars for all runs.

## Costs (verified 2026-12-06)

| Venue, tier at our volume | Entry (maker) | Exit (taker) | $100 half-spread, avg of 6 coins | All-in round trip |
|---|---|---|---|---|
| Alpaca tier 1 | 0.15% | 0.25% | 0.181% | ~0.76% |
| Kraken Pro tier 1 ($0+ 30-day) | 0.40% | 0.80% | 0.113% | ~1.43% |
| Coinbase Advanced | not verified | not verified | not measured | NOT TESTED |

Kraken's books are tighter for DOGE, SHIB, PEPE and BONK, but its fees are about 3x Alpaca's. Coinbase's fee page
refused scripts from this sandbox, so no number was guessed.

## Results (the exam: walk-forward, 2x costs, Monte Carlo, beat holds in most of 15 windows)

- **Kraken tier 1: 0 of 30 PASS**, worse than Alpaca. Best: squeeze_expansion_4h PF 0.86 at 2x costs (Alpaca: 1.39).
- **Cost sweep, 4h setups, Alpaca costs x k:**

| k | PASS | Best setup | PF at 2x | Beat both holds | Blocker |
|---|---|---|---|---|---|
| 1.00 (today) | 0/15 | breakout_retest_4h, sma30 | 1.28 | 7/15 | PF, holds |
| 0.75 | 0/15 | breakout_retest_4h, sma30 | 1.50 | 7/15 | holds |
| 0.50 | 0/15 | breakout_retest_4h, sma30 | 1.69 | 7/15 | holds |
| 0.25 | 3/15 | breakout_retest_4h, all | 1.88 | 8/15 | none (bare minimum) |
| 0.00 | 4/15 | breakout_retest_4h, all | 2.29 | 8/15 | none (bare minimum) |

squeeze_expansion_4h has the best PF at every k but only 18 trades (< 40), so it never passes.

## Verdict

- No venue fixes Lane A. A setup first passes at about 0.19% all-in round trip (a quarter of Alpaca's). Even
  Kraken's $10M+/month tier (0.00% / 0.10%) plus its spreads is about 0.33%.
- Even at zero cost the best setup beats just holding in only 8 of 15 windows: the edge is thin, not just the costs.
- Keep Lane A on Alpaca, unchanged. The next lever is better setups, not a venue.
- Re-run on Grok Bot (never changes the strategy book):
  `desk --as QUANT backtest --data <bars dir> --research --spreads <venue half-spreads json> --fee-entry 0.004 --fee-exit 0.008 --timeframes 4`
