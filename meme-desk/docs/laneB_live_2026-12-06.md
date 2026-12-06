# Lane B: live runs from the build sandbox, 2026-12-06 (SHADOW, read-only)

## 1. Thirty minutes live (10:04–10:33 UTC), first Lane B version

Launch feed: RugCheck `stats/new_tokens`, polled every 60 s. 30 ticks, 0 errors.

| Outcome | Launches |
|---|---|
| Seen | 300 |
| Too young to judge when the run ended (the 15-minute pair-age gate) | 214 |
| Pool liquidity under the $50,000 floor (best seen: $30,501) | 70 |
| No DEX pair yet | 16 |
| Passed every gate | 0 |
| Shadow trades | 0 |

Why so few were checked: a launch must be 15 minutes old before the gates run, so a 30-minute window can only judge
launches from its first half. Most pump.fun launches still trade on the bonding curve, where DexScreener reports $0
pool liquidity, so they fail the $50k floor until they graduate.

## 2. Re-check of the same 300 launches with the optimized Lane B (about 45–75 minutes after launch)

| Step | Result |
|---|---|
| Batched pre-screen (DexScreener, 30 tokens per call) | 299 launches in 10.0 s (10 calls instead of ~300) |
| Survivors with ≥ $50k pool liquidity | 2 |
| Deep check (RugCheck report + on-chain mint + Jupiter round trip + paid placements + SOL regime) | both gated |
| `AzeZM89F…` | LP lock/burn unproven; **sell round-trip impact 99.99%** (you can buy but not sell: honeypot-like); SOL below its 30-day average |
| `EUhia1F6…` | LP lock/burn unproven; SOL below its 30-day average |

Bug this run found and fixed: the Jupiter quote was fetched first, so after the slower checks it was 14 s old at gate
time and failed the 10-second freshness gate. The quote is now fetched last.

## What this means

Nothing worth trading. Every rejection has its reason in `gate_results`. Lane B stays SHADOW until a setup has ≥ 30
shadow trades that pass the quant exam AND you enable paper trading for it on Telegram.
