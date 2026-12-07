"""The Karate bot: a volatility-scaled grid scalper for one spot market.

Quick strikes, a guard that never drops, and the discipline to bow out:

* strike  - limit buys laddered under the price, one grid step apart. Every
            buy that fills becomes a lot with its own limit sell one step
            above its entry, so each round trip banks the step minus fees.
* guard   - the step follows volatility (ATR as a % of price) but is never
            thinner than two exchange fees plus an edge. A lot that falls
            stop_loss_pct under its entry is sold at market.
* bow out - a drawdown past max_drawdown_pct cancels every order, sells every
            lot and stops the bot.

Run it with ``python -m cody.karate --help`` (or ``cody karate --help``).
"""
