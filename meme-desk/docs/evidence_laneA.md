# Lane A evidence (BACKTEST, 2026-12-06)

Data: Alpaca hourly bars 2023-12-01..2026-12-06 (BONK/WIF from 2026-02, PEPE/TRUMP from 2025-01). Walk-forward: 180-day train picks params from each setup's grid, next 60-day window tested, rolled (15 windows on 1h). Costs: entry 0.15% maker (resting limit), exits 0.25% taker, plus half-spread from live quotes {'DOGE/USD': 0.00162, 'SHIB/USD': 0.00166, 'PEPE/USD': 0.00161, 'TRUMP/USD': 0.00145, 'BONK/USD': 0.00287, 'WIF/USD': 0.00166}; every test also at 2x costs. 1,000 Monte Carlo reshuffles, 20 random starts. PASS needs OOS PF > 1.3, >= 40 OOS trades, EV >= +0.10R at 2x costs, and beating both holds (Lane A coins equal-weight and SOL) on return AND drawdown in most windows.

Missing (survivorship): delisted meme coins (Alpaca serves listed coins only); BONK/WIF history starts 2026-02, PEPE/TRUMP 2025-01 on Alpaca.

**Result: 0 of 30 PASS. The desk opens no real Lane A trades.** Closest: breakout_retest 4h with the BTC-above-30-day-average rule (PF 1.28 at 2x, 47 trades).

| Setup | TF | Regime rule | OOS trades | Win | PF 1x | PF 2x | EV 2x (R) | MC worst-5% DD | Beat both holds | Status | Why |
|---|---|---|---|---|---|---|---|---|---|---|---|
| breakout_retest | 1h | none | 223 | 31% | 0.74 | 0.53 | -0.473 | 44.5% | 6/15 | REJECT | OOS PF 0.529 <= 1.3; EV -0.473R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 1h | freefall | 227 | 31% | 0.73 | 0.52 | -0.479 | 45.3% | 6/15 | REJECT | OOS PF 0.523 <= 1.3; EV -0.479R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 1h | nervous_half | 221 | 31% | 0.65 | 0.47 | -0.471 | 43.1% | 6/15 | REJECT | OOS PF 0.466 <= 1.3; EV -0.471R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 1h | sma30 | 138 | 36% | 0.96 | 0.65 | -0.329 | 25.8% | 6/15 | REJECT | OOS PF 0.646 <= 1.3; EV -0.329R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 1h | all | 138 | 35% | 0.87 | 0.56 | -0.364 | 25.9% | 6/15 | REJECT | OOS PF 0.561 <= 1.3; EV -0.364R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| squeeze_expansion | 1h | none | 150 | 29% | 0.60 | 0.40 | -0.661 | 41.5% | 6/15 | REJECT | OOS PF 0.402 <= 1.3; EV -0.661R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| squeeze_expansion | 1h | freefall | 150 | 29% | 0.60 | 0.40 | -0.661 | 41.5% | 6/15 | REJECT | OOS PF 0.402 <= 1.3; EV -0.661R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| squeeze_expansion | 1h | nervous_half | 154 | 29% | 0.53 | 0.35 | -0.674 | 42.3% | 6/15 | REJECT | OOS PF 0.349 <= 1.3; EV -0.674R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| squeeze_expansion | 1h | sma30 | 106 | 31% | 0.74 | 0.44 | -0.590 | 29.8% | 6/15 | REJECT | OOS PF 0.44 <= 1.3; EV -0.59R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| squeeze_expansion | 1h | all | 101 | 32% | 0.70 | 0.41 | -0.585 | 28.0% | 6/15 | REJECT | OOS PF 0.406 <= 1.3; EV -0.585R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| momentum | 1h | none | 388 | 33% | 0.69 | 0.49 | -0.527 | 66.2% | 6/15 | REJECT | OOS PF 0.489 <= 1.3; EV -0.527R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| momentum | 1h | freefall | 397 | 32% | 0.68 | 0.48 | -0.539 | 67.8% | 6/15 | REJECT | OOS PF 0.484 <= 1.3; EV -0.539R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| momentum | 1h | nervous_half | 400 | 33% | 0.69 | 0.49 | -0.425 | 59.3% | 6/15 | REJECT | OOS PF 0.491 <= 1.3; EV -0.425R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| momentum | 1h | sma30 | 226 | 34% | 0.74 | 0.57 | -0.435 | 42.4% | 6/15 | REJECT | OOS PF 0.568 <= 1.3; EV -0.435R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| momentum | 1h | all | 236 | 34% | 0.71 | 0.54 | -0.393 | 40.5% | 6/15 | REJECT | OOS PF 0.542 <= 1.3; EV -0.393R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 4h | none | 61 | 36% | 1.31 | 1.05 | +0.031 | 8.1% | 6/15 | REJECT | OOS PF 1.047 <= 1.3; EV 0.031R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 4h | freefall | 61 | 36% | 1.31 | 1.05 | +0.031 | 8.0% | 6/15 | REJECT | OOS PF 1.047 <= 1.3; EV 0.031R < 0.1R at 2x costs; beat both holds in 6/15 windows |
| breakout_retest | 4h | nervous_half | 61 | 36% | 1.28 | 1.02 | +0.011 | 6.7% | 7/15 | REJECT | OOS PF 1.021 <= 1.3; EV 0.011R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| breakout_retest | 4h | sma30 | 47 | 40% | 1.69 | 1.28 | +0.169 | 5.9% | 7/15 | REJECT | OOS PF 1.277 <= 1.3; beat both holds in 7/15 windows |
| breakout_retest | 4h | all | 47 | 40% | 1.66 | 1.24 | +0.113 | 5.1% | 7/15 | REJECT | OOS PF 1.236 <= 1.3; beat both holds in 7/15 windows |
| squeeze_expansion | 4h | none | 38 | 40% | 1.15 | 0.86 | -0.092 | 6.8% | 7/15 | REJECT | OOS PF 0.86 <= 1.3; OOS trades 38 < 40; EV -0.092R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| squeeze_expansion | 4h | freefall | 38 | 40% | 1.15 | 0.86 | -0.092 | 6.6% | 7/15 | REJECT | OOS PF 0.86 <= 1.3; OOS trades 38 < 40; EV -0.092R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| squeeze_expansion | 4h | nervous_half | 38 | 40% | 1.30 | 0.96 | -0.018 | 5.2% | 7/15 | REJECT | OOS PF 0.965 <= 1.3; OOS trades 38 < 40; EV -0.018R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| squeeze_expansion | 4h | sma30 | 18 | 50% | 1.88 | 1.39 | +0.212 | 3.3% | 7/15 | REJECT | OOS trades 18 < 40; beat both holds in 7/15 windows |
| squeeze_expansion | 4h | all | 18 | 50% | 2.38 | 1.78 | +0.311 | 2.5% | 7/15 | REJECT | OOS trades 18 < 40; beat both holds in 7/15 windows |
| momentum | 4h | none | 68 | 32% | 0.87 | 0.69 | -0.256 | 13.9% | 7/15 | REJECT | OOS PF 0.69 <= 1.3; EV -0.256R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| momentum | 4h | freefall | 68 | 32% | 0.87 | 0.69 | -0.256 | 13.8% | 7/15 | REJECT | OOS PF 0.69 <= 1.3; EV -0.256R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| momentum | 4h | nervous_half | 62 | 36% | 0.94 | 0.77 | -0.131 | 8.7% | 8/15 | REJECT | OOS PF 0.766 <= 1.3; EV -0.131R < 0.1R at 2x costs |
| momentum | 4h | sma30 | 51 | 28% | 0.67 | 0.52 | -0.458 | 14.5% | 7/15 | REJECT | OOS PF 0.52 <= 1.3; EV -0.458R < 0.1R at 2x costs; beat both holds in 7/15 windows |
| momentum | 4h | all | 51 | 28% | 0.61 | 0.48 | -0.399 | 12.3% | 7/15 | REJECT | OOS PF 0.482 <= 1.3; EV -0.399R < 0.1R at 2x costs; beat both holds in 7/15 windows |
