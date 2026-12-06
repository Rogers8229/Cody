# grok_desk

The 8-file paper-trading desk from @x_cha1n's article "Grok Bot for Solana Memecoins"
(full text in `../x_cha1n_grok_bot_article.md`), with its bugs fixed, looser settings, a bigger
coin feed and a daily loss limit. Paper only: no wallet, no keys.

## Run

```
pip install requests openai pydantic
export XAI_API_KEY="xai-..."
python desk.py      # leave running
python ledger.py    # today's realized P&L, vetoes by agent, court passes, exits by reason
python -m pytest test_fixes.py   # offline tests for the fixes
```

In a Claude cloud session with the key saved as a network secret for `api.x.ai`, set the
variable to a placeholder instead (`XAI_API_KEY=proxy-injected python desk.py`): the proxy adds the real key.

## Fixes vs the article

1. **LP lock was always empty, so every coin was vetoed.** Rugcheck has no top-level
   `lpLockedPct`; it is per pool under `markets[].lp`. Now read from there, weighted by pool USD size.
2. **The liquidity pool counted as the #1 holder.** It often holds 30–80% of supply, so almost
   every coin failed "top 10 < 30%". Pool accounts (market pubkeys, pool vaults, accounts Rugcheck
   labels `AMM`) are now excluded from top-10 and insider counts.
3. **Coins under 20 minutes old were vetoed forever.** They were marked "judged" before the age
   check. Now they keep being watched and are judged once they pass the minimum age.
4. **The exit guard waited for Grok.** Scan, Grok calls and exits all ran in one loop, so a
   ~100-second Grok call meant no exit checks for ~100 seconds. The guard now runs on its own
   thread every 15 seconds; a lock guards the open positions and the ledger file. It also no
   longer divides by zero when a pool's entry liquidity reads $0.
5. **A pool with no USD price crashed that coin's scan** (`KeyError 'priceUsd'`, every scan).
   Pools without a price are now ignored.

## Additions

- **Bigger feed.** DexScreener profiles plus GeckoTerminal's new and trending Solana pools (free,
  no key). GeckoTerminal pools are pre-filtered on their own numbers ($5k+ reserve, no older than
  the 7-day max age), so pump.fun bonding curves and old tokens cost no lookups. GeckoTerminal is
  polled every 2 minutes, since its free API rate-limits. One feed failing doesn't stop the others.
- **Daily loss limit.** Once realized paper losses for the UTC day reach $20 (`DAILY_LOSS_LIMIT_USD`),
  nothing new is judged until 00:00 UTC and a `HALT` row goes in the ledger. The guard keeps managing
  open positions. It reads the ledger, so a restart mid-day still knows.

## Settings: aggressive

`config.py` and the Court prompt are looser than the article: smaller pools ($10k, was $40k),
younger coins (10 min, was 20), more holder concentration (top 10 up to 40%, dev up to 5%),
up to 5 open positions, wider stop (-25%) and a later first take-profit (+100%). Court now
also buys "unclear" narratives while buyers lead, and KOL clusters (never paid or bot shilling).
The article's numbers are kept in the `article:` comments in `config.py`.

Not loosened: mint and freeze authority must be revoked, Rugcheck danger flags still veto
(except "Low Liquidity" and "Top 10 holders high ownership", which only repeat our own checks),
the LP must be locked, and the guard still exits when liquidity is pulled.

## Known limits (not fixed)

- `seen` grows for as long as the process runs.
- The daily loss limit counts realized losses only, not open positions that are down.
- The 42-trade, $101 → $7,007 table in the article is not produced by this code: it trades large
  memecoins long and short at 4x, which this desk cannot do.
