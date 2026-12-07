# APEX DESK

A multi-agent meme coin trading desk: a Rust hot path (ingestion, signing, execution)
and a Python 3.12 warm path (analytics, memory, evolution), joined by an event bus.

**Status: stage 1 of the build order** (`skeleton → event_bus → chain_adapters → rug_oracle
→ executor → sentinel → risk/kill_switch → strategist → scout/social/smart_money → memory →
evo → backtest → dashboard`). This stage delivers the monorepo skeleton, the event bus and
the Solana chain adapter. Nothing in this repository places a real order by default:
`dry_run` is on, and live sending needs both a wallet and `APEX_DRY_RUN=0`.

How each piece was verified, with measurements, is in
[`docs/verification/01-skeleton-bus-solana.md`](docs/verification/01-skeleton-bus-solana.md).
What was found on mainnet before writing the adapter is in
[`docs/findings/2026-12-06-mainnet-validation.md`](docs/findings/2026-12-06-mainnet-validation.md).

## What works today

| Piece | What it does | Verified by |
|---|---|---|
| Event bus (`rust/crates/apex-bus`, `python/apex_warm/bus`) | NATS JetStream primary, Redis Streams fallback, in-memory for tests. At-least-once delivery, broker-side dedup on idempotency keys, ack / nak(delay) / term / in-progress, bounded redelivery, dead-letter queue, consumer-side `process_once` | One 16-case conformance suite on all three backends against real `nats-server` 2.15 and `redis-server` 7.0; the same cases in Python; Rust↔Python interop over both brokers; byte-identical MessagePack in both languages |
| Solana launch feed | Pump.fun launches, curve completions and graduations, PumpSwap and Raydium pools from `logsSubscribe` on several endpoints; forged events rejected; failed and repeated notifications dropped | Real mainnet samples (offline) and six live runs: median signal age 2–5 ms after the slot was first seen (54 ms in one run) |
| Pump.fun execution | Local quotes from the feed's curve cache, direct `buy`/`sell`, the buy-then-sell honeypot simulation | Live simulation on fresh launches: local quote matched the program to the base unit; 246 bps round-trip loss (fees) |
| Jupiter, priority fees, durable nonces, fan-out broadcast, status tracking | Everything that is not a standard Pump.fun curve routes through Jupiter; safe fee escalation via one nonce per order | Unit tests with mocked services; live Jupiter quotes |
| Jito bundles and tips | Bundle / revert-protected transaction submission, tip accounts, tip floor | **Mock server only**: Jito is unreachable from the build sandbox |
| Hot-path daemon (`apex-hotpath`) | Feed → `apex.signal.token.solana`, heartbeats, Prometheus metrics, graceful shutdown | Live run: mainnet → Rust → JetStream → Python, median 2.0 ms from notification to the Python consumer |
| Ledger schema (`migrations/postgres`) | Orders (unique id, forward-only states), fills, positions, append-only ledger and audit log, crash-safe kill switch | Constraint checks on real Postgres 16 |
| Market data schema (`migrations/clickhouse`) | Ticks, 1-second candles (materialized view), signal history | Embedded ClickHouse 26.11 (chdb) with sample data |
| Profiles (`configs/profiles`) | SNIPER, MACHINE_GUN, APOCALYPSE: Rug Score tiers that size but never veto, drawdown ladder that scales instead of stopping, fractional Kelly | Typed and validated at startup; tests pin the spec's values |

## Layout

```
apex/
  rust/                     Cargo workspace (hot path)
    crates/apex-core        envelope, signals, orders, ChainAdapter contract, profiles, config
    crates/apex-bus         event bus: NATS JetStream, Redis Streams, in-memory
    crates/apex-solana      Solana adapter (idl/ = on-chain IDLs, tests/fixtures = mainnet samples)
    crates/apex-hotpath     the daemon: run | feed | roundtrip | bus-check
  python/apex_warm          warm path (Python 3.12): bus client, tools/tail.py, tools/interop.py
  configs/                  apex.toml, profiles/*.toml, bus/topology.toml + redis_publish.lua (shared)
  migrations/               postgres/ and clickhouse/, each with tests/
  infra/                    docker-compose.yml, nats.conf, prometheus.yml, Grafana provisioning, Dockerfile
  dashboards/grafana/       hot-path dashboard
  fixtures/bus/             Rust/Python wire-format golden files
  scripts/                  test-all.sh, solana/onchain_probe.py
  docs/                     findings/ and verification/
```

## Quickstart (paper mode, no keys)

```bash
cd apex
make build
make feed                                  # live launch signals as JSON lines, no bus

make infra-up                              # or run nats-server -js and redis-server yourself
make run                                   # hot path: feed -> apex.signal.token.solana (paper mode)
cd python && pip install -e '.[dev]'
python -m apex_warm.tools.tail --config ../configs/apex.toml --secs 60 --print

# read-only honeypot check of one Pump.fun mint (simulation; needs a funded payer to simulate as)
rust/target/release/apex-hotpath roundtrip --mint <MINT> --sol 0.01 --payer <FUNDED_SYSTEM_ACCOUNT>
```

Metrics are on `:9464/metrics`. With `make infra-up`, Grafana on `localhost:3000` has the
hot-path dashboard (set the passwords in `infra/.env` first: see `infra/.env.example`).

## Configuration and secrets

`configs/apex.toml` holds no secrets. RPC/WS URLs (which usually embed API keys), the
keypair location and passwords come from the environment as `${VAR}` / `${VAR:-default}`:

| Variable | Purpose |
|---|---|
| `APEX_SOLANA_RPC_URL`, `APEX_SOLANA_RPC_URL_2` | RPC endpoints (reads are hedged across them, sends fan out to all) |
| `APEX_SOLANA_WS_URL`, `APEX_SOLANA_WS_URL_2` | WebSocket endpoints (run in parallel for redundancy) |
| `APEX_SOLANA_KEYPAIR_B58` or `APEX_SOLANA_KEYPAIR_PATH` | trading wallet; without one only paper mode runs |
| `APEX_DRY_RUN` (or `DRY_RUN`) | `0` enables live sending; anything else keeps paper mode |
| `APEX_SOLANA_SIMULATION_PAYER` | funded account to simulate as in paper mode |
| `APEX_PROFILE` | `sniper` (default), `machine_gun`, `apocalypse` |
| `APEX_NATS_URL`, `APEX_REDIS_URL`, `APEX_BUS_BACKEND` | event bus |

Keys are never committed: `.gitignore` excludes `*.keypair.json`, `.env*` and
`infra/secrets/`. In production keep the keypair in a KMS or secrets manager and expose it
to the process as `APEX_SOLANA_KEYPAIR_B58` or a read-only mounted file; the key is held in
memory only and never logged. Paper mode needs no key at all.

## Tests

```bash
make test        # offline: unit tests, mainnet samples, IDL conformance, wire contract
make test-all    # plus brokers, interop, Postgres and ClickHouse checks where available
make live-check  # plus read-only mainnet checks (feed, round-trip simulation, order path)
make probe       # re-check Pump.fun layouts on mainnet after a program upgrade
```

## Notes for the next modules

* **Pump.fun upgrades without updating its IDL.** Decoders read the documented prefix and
  ignore appended bytes; `make probe` and the live check catch real breaks. The deployed
  program already requires two accounts its IDL omits (see the findings).
* **Idempotency is layered**: semantic keys on signals, deterministic `OrderId`s, the
  `orders` primary key, one durable nonce per order for fee escalation.
* **`Expired` means "can no longer land"**: blockhash past its last valid height, or the
  nonce advanced, with a final status re-check.
* The repository's other package, Cody (`../src/cody`), follows a different rule
  (contract checks reject orders). APEX scores size trades instead; the two are separate.
