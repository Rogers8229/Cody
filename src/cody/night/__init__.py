"""The night desk: the bot from the "Pump.fun Didn't Kill the Snipers" article.

One bot finds the case for buying (the Bull). One bot tries to kill it (the
Bear, nine layers, veto is final). A third one decides and sizes (the Judge).
The Executor only acts on the Judge's decision. A stop guard sells at -12%,
take profit sells into the pump, and the logger writes one line per trade.

It runs on live Solana market data and trades a paper balance. Nothing in this
package can sign a transaction or move real money.
"""
