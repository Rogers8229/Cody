# grok_desk

The 8-file paper-trading desk from @x_cha1n's article "Grok Bot for Solana Memecoins"
(full text in `../x_cha1n_grok_bot_article.md`), with three bugs fixed. Paper only: no wallet, no keys.

## Run

```
pip install requests openai pydantic
export XAI_API_KEY="xai-..."
python desk.py      # leave running
python ledger.py    # vetoes by agent, court passes, exits by reason
python -m pytest test_fixes.py   # offline tests for the fixes
```

## Fixes vs the article

1. **LP lock was always empty, so every coin was vetoed.** Rugcheck has no top-level
   `lpLockedPct`; it is per pool under `markets[].lp`. Now read from there, weighted by pool USD size.
2. **The liquidity pool counted as the #1 holder.** It often holds 30–80% of supply, so almost
   every coin failed "top 10 < 30%". Pool accounts (market pubkeys, pool vaults, accounts Rugcheck
   labels `AMM`) are now excluded from top-10 and insider counts.
3. **Coins under 20 minutes old were vetoed forever.** They were marked "judged" before the age
   check. Now they keep being watched and are judged once they pass the minimum age.

## Known limits (not fixed)

- The feed (`token-profiles/latest`) only covers ~20–30 coins whose teams bought a DexScreener profile.
- `seen` grows for as long as the process runs.
- The 42-trade, $101 → $7,007 table in the article is not produced by this code: it trades large
  memecoins long and short at 4x, which this desk cannot do.
