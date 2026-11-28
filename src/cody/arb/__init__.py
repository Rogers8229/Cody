"""The Arber — profit locked in at entry, not predicted.

Bookmakers disagree. When the best available prices on every outcome of the
same market imply less than 100% total probability, staking each outcome in
proportion to its implied probability returns the same payout whichever
outcome wins, and that payout is larger than the total staked. No forecast is
involved, so there is nothing to be wrong about. What *can* go wrong is
execution: a price that moves before the second leg is placed, a bet that is
voided, an account that gets limited. The gates in ``surebet`` exist for those.
"""
