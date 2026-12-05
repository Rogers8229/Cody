"""The Harvester: a Kalshi prediction-market engine.

Kalshi is a CFTC-regulated exchange. Every contract pays $1 or $0, and you
trade against other people, not the house. This package:

- reads Kalshi's public market data (no account needed),
- collects settled markets with their hourly bid/ask history into SQLite,
- measures, on that real history, whether prices are miscalibrated in a way
  that survives Kalshi's fees (the favourite-longshot study),
- scans live markets for the rules the study validated, and for
  mutually-exclusive baskets that pay out more than they cost,
- keeps a paper ledger so a rule is proven forward before money goes in.
"""
