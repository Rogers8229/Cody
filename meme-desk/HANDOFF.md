# HANDOFF: 2026-12-06 (release v0.1.1)

## Built
- **Engine** (`engine/`, 44 modules, ~7.5k lines, stdlib + PyYAML + jsonschema + anthropic, pinned):
  - Data and gates: feeds behind a host allowlist, every code gate (rug, size/liquidity, fresh, agree, late, regime,
    calendar, event, memory, exposure), scoring, the walk-forward/Monte Carlo evidence exam.
  - Trading path: the court (cases, votes, JUDGE, tickets), COUNSEL (Claude Opus 5.5, fail-closed), execution (MEME-
    tagged, partial fills, pending exits, no account-wide calls), exits/stops/targets/trailing/time stops,
    settle-after-downtime.
  - Safety: limits in the database, a permission matrix with the risk-direction rule, the kill switch (soft halts and
    hard kills), integrity hashes.
  - Reporting and ops: Telegram (owner-only commands, one-time codes), webhooks with a run cap and fail-closed
    behavior, reports (07:30 line, morning, close, weekly per spec), audit (reconcile, rules followed, votes, secrets),
    supervisor, tick mode, doctor, selftest, `desk` CLI.
- **Lane A**:
  - 1h and 4h setups (breakout-retest, squeeze, momentum), each with and without every regime rule.
  - Incremental Alpaca data fetching.
  - Maker fee on resting entries, taker on exits.
  - The live scan uses the walk-forward's latest parameters.
- **Lane B** (read-only): RugCheck launch feed with a free authority pre-filter, batched DexScreener pre-screen (30 per
  call), a deep check (RugCheck + on-chain mint + Jupiter round trip for our exact size + paid placements + SOL
  regime), the second-leg setup, smart-money clusters (vetted wallets, decoded on-chain), caller clusters (scored
  callers), the retest rule, SHADOW trades at real quotes, 24h + 7-day price paths, a per-setup evidence book, and a
  guarded paper path.
- **Grok Bot kit** (`grokbot/`): 15 founding messages, 5 rooms, 28 routines, 15 skills, webhooks.md, SETUP.md with 6
  drills. Also `GROKBOT_START.md` (the paste-in message) and `HANDOFF_CHECKLIST.md`.
- **Evidence**: `data/evidence_laneA_2026-12-06.json` and `docs/evidence_laneA.md`: 0 of 30 PASS.
- **Simulations**: `docs/sims/*.md`, 8 transcripts of Bot doubles calling the real CLI.
- **Live runs**: `docs/laneB_live_2026-12-06.md`.
- **v0.1.1**: Lane A venue cost test (`docs/venue_test_2026-12-06.md`, receipts in `data/research/`) and
  `desk backtest --research` (custom fees/spreads, never writes the strategy book; refused without --research).

## Tested (in the build sandbox)
- 119 tests pass, run fresh from the unpacked release zip:
  - Risk, the kill switch (daily reset at UTC midnight), gates, permissions and risk direction.
  - Limits in the database (editing the file changes nothing), MAX_PER_NARRATIVE, LOSS_STREAK, warm-up, integrity.
  - Isolation and secret scans, settle-after-downtime, idempotency, partial fills, pending exits, schema validation.
  - The SCRIBE number check, webhook failure counting as NO, the court rules, COUNSEL failing closed.
  - Lane B batching, clusters and caller scoring, plus kit lint and 8 simulations.
- On real data: the Lane A exam on 2 years of Alpaca bars, a live `desk tick` (Lane A + Lane B), `desk doctor` (all
  public feeds reachable, clock skew 0.1 s), 30 minutes of live Lane B, and a re-check of 300 live launches.
- Deploy path: release zip → unpack → `bootstrap.sh` → `selftest` ok. `integrity record` accepts the release and
  refuses an edited file.

## UNTESTED (could not run here)
- **Everything on Grok Bot**: Bot behavior, routines, webhooks, secret-card readability, whether background processes
  survive, Auto-review rules. It stays UNTESTED until OPS runs `desk selftest` there.
- **Alpaca Trading API** (paper orders, stop-limit, `/v2/positions/{SYMBOL}` symbol format, the account
  `crypto_status` field): the host is blocked from this sandbox. The Fake venue tests the logic.
- **Telegram Bot API** (blocked here), **COUNSEL** with a real key (the SDK call follows the docs; a fake client tests
  the logic), Helius, the keyed Jupiter endpoint.
- **Code paths not reached live**: GeckoTerminal OHLCV inside the pipeline (no launch survived to the setup step;
  the endpoint itself was verified with curl) and wallet decoding (`getSignaturesForAddress`/`getTransaction`; no
  vetted wallets yet).

## Known limits / not built
- No Lane A setup passes its exam, so the desk opens no real Lane A trades. Closest: breakout-retest 4h with BTC above
  its 30-day average (PF 1.28 at 2× costs, beat both holds in 7 of 15 windows).
- Survivorship: delisted meme coins are missing from Alpaca's history, so results are optimistic, and they still REJECT.
- `desk replay` replays Lane A only.
- No live trading path. That's by design: the live bridge is a separate build on your own machine.

## Next step
1. Follow `HANDOFF_CHECKLIST.md`, paste `GROKBOT_START.md` into CHIEF with the zip, and run the six drills.
2. Let the shadow log collect 30+ Lane B trades per setup; QUANT reports weekly.
3. Venue test (approved, done in v0.1.1, `docs/venue_test_2026-12-06.md`): Kraken costs ~2x Alpaca all-in; no venue
   fixes Lane A (even at zero cost the best setup beats holding in only 8/15 windows). Lane A stays on Alpaca. Next
   lever: new Lane A setups through the same exam. Coinbase: fees not verifiable from the sandbox, NOT TESTED.
