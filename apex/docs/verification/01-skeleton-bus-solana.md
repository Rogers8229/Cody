# Self-verification: skeleton, event bus, Solana adapter

Stage 1 of the build order. Run date 2026-12-06/07, Linux sandbox, 4 cores. All numbers
below come from the runs described; `scripts/test-all.sh` reproduces every offline and
broker result, and `make live-check` reproduces the mainnet ones.

## Test inventory

| Suite | Count | Needs | Result |
|---|---:|---|---|
| `apex-core` unit (envelope, ids, trace, signals, orders, config, profiles) | 18 | nothing | pass |
| `apex-bus` unit (codec, subjects, topology, dedup store) | 10 | nothing | pass |
| `apex-bus` conformance: 16 behaviours × memory / NATS / Redis + shared dedup store | 49 | `nats-server`, `redis-server` | pass, 3 consecutive runs |
| `apex-bus` golden wire format (Rust ↔ Python bytes) | 2 | nothing | pass |
| `apex-bus` live interop (Rust ↔ Python processes over each broker) | 2 | brokers + Python | pass, 20/20 each way |
| `apex-solana` unit (decoders, curve maths, instruction encodings, RPC/Jito/Jupiter clients on mock servers, log attribution) | 32 | nothing | pass |
| `apex-solana` IDL conformance (PDAs derived from the IDL's own seeds) | 2 | nothing | pass |
| `apex-solana` mainnet samples (15 events, accounts, notifications, transactions) | 8 | nothing | pass |
| `apex-solana` live mainnet (read-only) | 1 | network | round trip verified on 4 fresh launches; the full test (incl. the order path) passed on the final 2 runs |
| `apex-hotpath` config | 1 | nothing | pass |
| Python wire contract + bus conformance on 3 backends | 36 | brokers for 20 of them | pass |
| Postgres 16 schema: 19 rejection checks plus the allowed paths | 1 script | Postgres 16 | pass |
| ClickHouse schema and candle view (chdb, ClickHouse 26.11) | 1 script | `chdb` | pass |

## Module: skeleton

**Delivered.** Cargo workspace (4 crates), Python package, shared configs (`apex.toml`,
3 profiles, bus topology and Lua script shared by both languages), Postgres and
ClickHouse migrations, Docker Compose (NATS, Redis, Postgres, ClickHouse, Qdrant,
Prometheus, Grafana; hot path behind the `app` profile), Grafana dashboard, test runner.

**How tested.**
* Profiles are parsed into types and validated at startup. Tests pin the spec's values:
  Rug Score 80/50/20/0 → size 1.0/0.5/0.2/0.05 with stops 0.8/1.2/2.0, and the lottery
  tier's 60 s hold. Drawdown 10/20/30% → 0.7/0.4/0.25 with a 30-minute pause. Kelly
  fraction must be in (0, 1].
* Validation rejects a tier set that would veto any score and a Kelly fraction above 1.
* Postgres rules exercised one by one on a real server:
  * a duplicate `order_id` is rejected, and `ON CONFLICT DO NOTHING` is a no-op;
  * illegal state moves are rejected, and a final order is immutable;
  * signatures can only be appended;
  * a transaction signature can be booked only once;
  * only one open position per token per strategy;
  * the ledger and audit log refuse UPDATE, DELETE and TRUNCATE;
  * the kill switch stays one row and cannot be deleted, engaging it requires an unlock nonce, and releasing it requires that exact nonce;
  * only one active parameter set per profile.
* ClickHouse: the migration applies, and the 1-second candle view gives correct
  open/high/low/close, buy/sell volume, trade count and unique traders. Signals
  deduplicate by idempotency key.
* `docker compose config` validates with every profile. Compose refuses to start without
  the password variables, because no secret defaults are committed.
* Every metric the Grafana dashboard queries is emitted by the code (15/15). The 6 on
  the normal path appeared on a live `/metrics` scrape within 25 s. The other 9 are
  error and fallback counters, which only appear once they fire.

**Not verified.** `docker compose up` and the Dockerfile build: no Docker daemon in the
sandbox. The image tags in the Compose file are pinned but were not pulled.

## Module: event bus

**How tested.**
* The conformance suite runs unchanged on all three backends. Each test gets its own
  namespace (streams, subjects, groups) and tears it down afterwards. It covers:
  round trip, publisher dedup, redelivery after `ack_wait`, delayed nak, the
  `max_deliver` bound, term, competing consumers, independent groups, wildcard filters,
  crash and resume, deliver-new-only, dead-lettering, kind filtering, ordering,
  cancellation safety, and latency.
* The Python client runs the core of the same suite on the same servers.
* Wire contract: Rust and Python MessagePack encodings of the golden envelope are
  **byte-identical**, and each side decodes the other's file.
* Live interop: a Rust test spawns Python processes; 20/20 messages arrive each way on
  NATS and on Redis, and Python derives the same idempotency keys as Rust.

**Measured latency** (local brokers; the conformance figures were taken with 48 other
tests running at the same time):

| Backend | Publish ack p50 / p99 | Publish → receive p50 / p99 | Standalone `bus-check` p50 / p99 |
|---|---|---|---|
| NATS JetStream | 209 / 427 µs | 305 / 583 µs | 226 / 493 µs |
| Redis Streams | 172 / 409 µs | 261 µs / 2.0 ms | 204 / 983 µs |
| In-memory | 14 / 68 µs | 214 / 682 µs | – |

**Edge cases handled.**

| Case | Handling | Evidence |
|---|---|---|
| Consumer crash mid-message | unacked deliveries return after `ack_wait` with `delivered = 2` | `crash_and_resume` × 3 backends |
| Retry storm | `max_deliver` bounds attempts | `max_deliver_bounds_retries` |
| Duplicate publish (retries, redundant feeds) | broker dedup on the idempotency key inside the stream's window; publisher retries reuse the key | `publisher_dedup` |
| Duplicate side effects after redelivery | `process_once`: claim lease → handler → done, in Redis across processes | `redis_dedup_store_is_shared_across_processes` |
| Poison message | dead-lettered to `apex.dlq.<subject>` with the reason; the stream keeps flowing | `poison_goes_to_dlq` |
| Caller cancels `next()` (select / timeout) | Redis and NATS-Python read in background tasks; nothing is stranded | `cancelled_receives_lose_nothing` |
| NATS down at startup | optional Redis fallback (`fallback_to_redis`), loud log and a metric | config code path; not exercised against a dying NATS |

**Defects found by these tests and fixed.**
1. **Redis: cancelled reads stranded messages.** Cancelling `next()` mid-`XREADGROUP`
   lost the reply. The batch sat pending until `ack_wait` and was then counted as a
   redelivery. Reads moved to a background task.
2. **Redis: "new only" consumers dropped messages.** They started at a client-clock
   `now_ms-0` and missed messages published in the same millisecond. They now start at
   `$` for existing subjects and `0` for subjects discovered later.
3. **In-memory backend was O(n²).** It rescanned the whole dedup map on every operation
   (publish → receive p50 33 ms); now O(1) amortized (p50 0.06–0.2 ms).
4. **Python in-memory consumers starved each other.** A consumer that always had work
   never yielded; each delivery now yields once.
5. **Test harness: JetStream storage ran out.** It reserves each stream's `max_bytes` up
   front, so test streams are now capped and deleted after each test.

**Assumptions to validate in production.** Broker clusters with replicas > 1 were not
tested (single servers only). Every agent must use the same backend; the fallback
applies at startup only, by design.

## Module: Solana chain adapter

**How tested.**
* **Layouts: live checks first.** On-chain IDLs were fetched, and 45 s of live traffic
  was decoded with an independent IDL-driven decoder (`scripts/solana/onchain_probe.py`).
  The curve maths was replayed against real trades. The committed samples let the Rust
  decoders be compared field by field with that independent decoder.
* **Instruction encodings.**
  * Hand-encoded system, compute-budget, nonce and ATA instructions match the official
    crates byte for byte.
  * Pump.fun account lists match the IDL, with PDAs derived from the IDL's own seed
    definitions.
  * v0 transactions round-trip through `wincode`, and signatures verify.
* **Live, read-only, on four different fresh launches.** Each run:
  1. caught a launch through the real WebSocket feed;
  2. simulated buy-then-sell on its fresh curve;
  3. compared the local quote with the program's result;
  4. built, signed and simulated the real buy order;
  5. checked the dry-run broadcast → status path, a Jupiter quote, and holdings parsing of a real wallet.

| Live measurement | Result |
|---|---|
| Launch signal age (notification slot first seen → signal) | p50 2–5 ms in 5 of 6 runs (54 ms in one); max 15–292 ms |
| Round trip, 0.01 SOL | sell succeeded every time; 9,999,902 lamports in, 9,752,987 back: 246 bps, i.e. the two 1.25% fees |
| Local quote vs program | **0 base units of drift** in all four runs |
| Order build + sign (no RPC: curve cached by the feed) | 167–257 µs |
| Prepared buy executed in simulation | yes; 90,852–100,909 CU including ATA creation (limit configured: 150,000) |
| Round trip compute | 142,737–156,141 CU |
| End to end: notification → JetStream → Python consumer | p50 2.0 ms over 33 signals in 60 s (Raydium's resolve path: 466 ms) |

**Edge cases handled.**

| Case | Handling |
|---|---|
| Forks / "reorgs" | Solana does not reorganise finalized blocks; signals are tagged `processed` and a launch on a losing fork fails at simulation or landing (no curve). One cross-slot repeat was observed live; dedup absorbs it. Raydium pools resolve at `confirmed`. |
| RPC failure | hedged reads fail over on error or after `hedge_after`; sends fan out to every endpoint; WebSocket endpoints run in parallel with reconnect, jittered backoff and staleness detection; transport errors are never turned into a reroute (fixed bug, below); a stale blockhash is refused; a dead feed stops the daemon loudly |
| Duplicate notifications (~50% on public RPC) | signature dedup before decoding, then semantic idempotency keys on the bus |
| Forged events | `Program data:` is trusted only when the runtime's invoke stack attributes it to the program; a forged `CreateEvent` test emits nothing |
| Truncated logs | events recovered from Pump.fun's self-CPI copies in the confirmed transaction (tested on a real one) |
| Partial fills | Solana swaps are atomic: an order fills fully or fails. `buy` asks for exact tokens with a SOL ceiling, `sell` sets a SOL floor, and buys are capped at the curve's real reserves. Partial *position* exits (ladders) belong to the Sentinel. |
| Restart mid-position | `holdings()` returns native and token balances for reconciliation (checked live); orders keep every signature they broadcast; nonce-based orders resolve by nonce advancement; durable bus consumers resume unacked work; `orders.order_id` stops a redelivered intent becoming a second order. The reconciliation loop itself is Executor/Sentinel work. |
| Re-signing would double-buy | one durable nonce per order: any version that lands invalidates the others; `cancel_nonce` advances it |
| Paper vs live | identical code paths except broadcast: paper mode simulates as a funded identity and records a fill |

**Defects found by verification and fixed.**
1. **Pump.fun `buy`/`sell` failed live** with error 6062 `BuybackFeeRecipientMissing`.
   The deployed program needs two remaining accounts its published IDL omits: the
   `["bonding-curve-v2", mint]` PDA and a `BuybackVault`. They were identified from live
   instructions and confirmed by simulation. Only the live check could catch this.
2. **Misrouting.** A transient RPC error routed a seconds-old token to Jupiter, which
   reported a false "no liquidity". Transport errors now surface as errors.
3. **Binary-only TLS panic.** `async-nats` (ring) plus `reqwest` (aws-lc-rs) left rustls
   without a default crypto provider. The first WebSocket handshake panicked, and the
   daemon exited quietly. The adapter now installs a provider explicitly, and a dead feed
   is a fatal error.
4. **Non-SOL-quoted curves** charge fees on `quote_amount`, not `sol_amount`. Found by
   replaying real trades.
5. **ClickHouse candles.** `venue` was neither in the sort key nor aggregated, so merges
   would keep an arbitrary venue. Candles are now per venue.

**Assumptions that need real-market validation.**
1. **Jito is untested live** (HTTP 403 from the sandbox egress): bundle and revert-protected
   submission, tip-account refresh, rate limits and bundle status ran against mocks only.
2. **No transaction was ever broadcast.** Landing rate, leader latency and the
   signal → broadcast part of the 120 ms p99 budget are unmeasured. In-process work is
   ~0.3 ms; the rest is network.
3. **Fee tiers.** Mainnet has one tier today, so "highest threshold ≤ market cap" was not
   observable.
4. **Mayhem-mode and non-SOL-quoted curves** are not quoted locally. They route to
   Jupiter, which may have no route for a new token, so those launches are effectively
   untradeable until a direct path exists for them.
5. **The legacy `buy`/`sell` work today**, but the program's own traffic is moving to
   `buy_v3`/`sell_v3`. The buyback vault is chosen at random from Global's list, which
   worked in every simulation; whether a specific vault is ever required is unknown.
6. **Priority fees** use the p75 of `getRecentPrioritizationFees` for write-locked hot
   accounts, which can under-price contested launches. Provider estimates are an alternative.
7. **Public RPC** rate-limits and duplicates notifications. Production should run paid
   endpoints, and ideally Geyser/LaserStream or ShredStream ingestion.
8. **Paper fills** simulate as a borrowed funded identity; a real wallet's state
   (existing ATAs, balance, volume accumulator) can differ.

## Corrections to the master prompt applied here

* Pump.fun graduations go to **PumpSwap**, not Raydium.
* "Jupiter v6" is the on-chain program. The HTTP API is `swap/v1` (`lite-api.jup.ag` /
  `api.jup.ag`).
* Solana sell simulation needs no fork: buy and sell are simulated in one transaction
  against the RPC's current state.
* Solana has no public mempool; ShredStream delivers shreds, not pending transactions.
* Cetus is not a Solana venue.
* A 120 ms signal → broadcast budget rules out an HTTP quote on the sniper path. Pump.fun
  launches are priced locally from the feed's curve cache; Jupiter serves the rest.

## Not in this stage

Rug Oracle, Executor state machine (fee-escalation ladder, cancel, reconciliation loop),
Sentinel, Risk / kill-switch controller (the schema exists), Strategist, Scout's social and
smart-money agents, Memory, EVO, backtesting, the Telegram bot, EVM adapters (Ethereum,
Base, BSC), Raydium LaunchLab and other launchpads, Yellowstone/ShredStream ingestion.
