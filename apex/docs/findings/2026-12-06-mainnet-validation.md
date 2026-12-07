# Mainnet validation, 2026-12-06

Before writing the Solana adapter, every program layout it depends on was checked
against live mainnet data rather than taken from memory or documentation. This file
records what was found. The samples behind it are committed in
`rust/crates/apex-solana/tests/fixtures/mainnet/`; the on-chain IDLs in
`rust/crates/apex-solana/idl/`. `scripts/solana/onchain_probe.py` reproduces the checks.

## Sources

- Public mainnet RPC (HTTP + WebSocket), via the sandbox egress proxy.
- Anchor IDLs read from their on-chain IDL accounts (Pump.fun, PumpSwap, Pump fee
  program). Raydium CPMM has no on-chain IDL; its layout was checked on real transactions.
- A 45-second `logsSubscribe` capture of four programs at `processed` commitment.
- Jito's block engine and bundle APIs were **not reachable** from the sandbox (HTTP 403
  from the egress proxy), so nothing about Jito was validated live.

## Findings

| # | Finding | Evidence | Consequence for the adapter |
|---|---------|----------|------------------------------|
| 1 | Mainnet carries **version-1 transactions** | `getTransaction` fails with -32015 unless `maxSupportedTransactionVersion: 1` | Every transaction read passes version 1 |
| 2 | Pump.fun's deployed program is **ahead of its published IDL** | Live `BuyV3`, `SellV3`, `BuyExactQuoteInV3` (discriminators `07051dc4f5176550`, `1c92de7726c469d5`) are not in the IDL; event `742b4dbd117a482b` is unknown | Decoders read the documented prefix and ignore trailing bytes; IDL conformance tests pin what we rely on |
| 3 | Events and accounts carry **undocumented trailing bytes** | TradeEvent +24 (4,357/4,357 samples), CreateEvent +1 (51/51), Global +17, BondingCurve 206 bytes (+81 reserved); PumpSwap Buy/SellEvent +57, CreatePoolEvent +10 | Same as above; a decode failure (not a tail) is the break signal |
| 4 | Legacy `buy`, `sell`, `buy_exact_sol_in` **still execute** | 704 `Buy`, 669 `Sell`, 67 `BuyExactSolIn` in the capture | Direct path builds these (account lists from the IDL) |
| 5 | **Curve math reproduces on-chain amounts exactly** for SOL-quoted, non-mayhem curves | exact-token `buy`: 25/25; `sell`: exact on sampled trades; exact-in variants report `cost(tokens)+1` (64/64) | Local quoting is exact for these curves |
| 6 | **Fees round up**; schedule is flat today | FeeConfig: protocol 95 bps + creator 30 bps, one tier at 0; ceil rounding matched 89/89 trades; curve `creator_fee_bps = 0` means "use the tier" | Fee model reads FeeConfig + curve; rounding is ceil |
| 7 | **Mayhem-mode curves do not follow the standard curve** | math mismatches on mayhem trades; some mayhem trades pay 0 fees | No local quoting for mayhem curves: quote by simulation or route via Jupiter |
| 8 | Some curves are **quoted in non-SOL mints** | `quote_mint` = PUMP token and others; Global whitelists USDC | Direct path only for SOL-quoted curves (`quote_mint` = default pubkey) |
| 9 | **Most new mints are Token-2022** (`create_v2`) | all 51 creates in the capture | Token program chosen per mint (from CreateEvent / mint owner) |
| 10 | **Graduation goes to PumpSwap**, not Raydium | `migrate_v2` (disc `bbcb121fceedfe29`) logs Pump's `CompletePumpAmmMigrationEvent` + PumpSwap's `CreatePoolEvent` | Graduation signal comes from those two events |
| 11 | The feed is **noisy and duplicated** | ~1,240 notifications/s across 4 programs; 71% of Pump.fun-mentioning txs failed; ~50% of notifications delivered twice (13,487 of 14,840 signatures, same slot) | Drop failed txs and repeat signatures before decoding; semantic idempotency keys (mint / pool) on the bus |
| 12 | **Event spoofing is possible** without stack attribution | `logsSubscribe` returns any tx that *mentions* the program | `Program data:` lines are attributed via the runtime's invoke/exit lines |
| 13 | **Raydium pool creation is rare** and needs a tx fetch | 0 inits in 45 s; v4 `initialize2` positions: amm 4, lp 7, coin 8, pc 9, market 16; CPMM `initialize`: pool 3, mint0 4, mint1 5, lp 6 | Raydium detection = log match + `getTransaction` resolve (adds latency) |
| 14 | Throughput per program | Pump.fun ~650/s, PumpSwap ~550/s, Raydium v4 ~32/s, CPMM ~6/s | Ingestion must be allocation-conscious |

## Corrections to the v2 master prompt

- "Pump.fun → Raydium": graduations now migrate to PumpSwap (finding 10).
- "Jupiter v6": v6 is the on-chain aggregator program. The HTTP API this sandbox can
  reach is the Swap API at `lite-api.jup.ag/swap/v1`; the adapter's base URL is configurable.
- "Solana sell simulation against a forked/preview state": `simulateTransaction` runs
  against the RPC node's current bank; no fork is needed. A buy and a sell in one
  simulated transaction proves the round trip.
- "Mempool monitoring via Jito ShredStream": Solana has no public mempool; ShredStream
  delivers shreds (early block data), not pending transactions.
- "Cetus" is a Sui/Aptos venue, not Solana.
