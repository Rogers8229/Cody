#!/usr/bin/env bash
# Run every APEX DESK test suite.
#
#  * Offline suites always run (Rust unit/integration on committed mainnet samples,
#    Python wire contract, in-memory bus).
#  * Broker suites run when nats-server and redis-server are available (on PATH or via
#    NATS_SERVER_BIN / REDIS_SERVER_BIN): throwaway servers on spare ports.
#  * Postgres schema checks run when PG_BIN points at a Postgres 16 bin directory
#    (default /usr/lib/postgresql/16/bin) and the script can run it as the postgres user.
#  * ClickHouse schema checks run when the Python environment has `chdb`.
#  * Live mainnet checks (read-only, simulation only) run with APEX_LIVE_SOLANA=1.
#
# APEX_PYTHON selects the Python 3.12 interpreter (needs apex/python dependencies).
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
PY=${APEX_PYTHON:-python3}
TMP=$(mktemp -d)
SKIPPED=()
PIDS=()
cleanup() {
    for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done
    if [ -n "${PGDIR:-}" ]; then su postgres -c "$PG_BIN/pg_ctl -D $PGDIR/data stop -m fast" >/dev/null 2>&1 || true; rm -rf "$PGDIR"; fi
    rm -rf "$TMP"
}
trap cleanup EXIT
step() { printf '\n== %s\n' "$*"; }

step "Rust: workspace unit and offline integration tests"
cargo test -q --manifest-path rust/Cargo.toml --workspace

NATS_BIN=${NATS_SERVER_BIN:-$(command -v nats-server || true)}
REDIS_BIN=${REDIS_SERVER_BIN:-$(command -v redis-server || true)}
if [ -n "$NATS_BIN" ] && [ -n "$REDIS_BIN" ]; then
    NPORT=$((20000 + RANDOM % 10000)); RPORT=$((NPORT + 1))
    "$NATS_BIN" -js -sd "$TMP/nats" -p "$NPORT" >"$TMP/nats.log" 2>&1 & PIDS+=($!)
    "$REDIS_BIN" --port "$RPORT" --save '' --appendonly no >"$TMP/redis.log" 2>&1 & PIDS+=($!)
    sleep 1.5
    export APEX_TEST_NATS_URL="nats://127.0.0.1:$NPORT" APEX_TEST_REDIS_URL="redis://127.0.0.1:$RPORT"
    step "Rust: bus conformance on memory, NATS JetStream and Redis Streams"
    cargo test -q --manifest-path rust/Cargo.toml -p apex-bus --test conformance -- --nocapture 2>&1 | grep -E 'LATENCY|test result'
    step "Rust <-> Python live interop over NATS and Redis"
    APEX_TEST_INTEROP=1 APEX_PYTHON="$PY" cargo test -q --manifest-path rust/Cargo.toml -p apex-bus --test interop -- --nocapture 2>&1 | grep -E 'INTEROP|test result'
else
    SKIPPED+=("broker suites (nats-server / redis-server not found)")
fi

step "Python: wire contract and bus conformance"
(cd python && "$PY" -m pytest -q -p no:cacheprovider)

PG_BIN=${PG_BIN:-/usr/lib/postgresql/16/bin}
if [ -x "$PG_BIN/initdb" ] && id postgres >/dev/null 2>&1 && [ "$(id -u)" = 0 ]; then
    step "Postgres 16: migrations and constraint checks"
    PGDIR=$(su postgres -c 'mktemp -d')
    PGPORT=$((30000 + RANDOM % 10000))
    su postgres -c "$PG_BIN/initdb -D $PGDIR/data -A trust -U postgres >/dev/null && $PG_BIN/pg_ctl -D $PGDIR/data -o '-p $PGPORT -k $PGDIR -c listen_addresses=' -l $PGDIR/log start >/dev/null"
    cp migrations/postgres/0001_init.sql migrations/postgres/tests/0001_check.sql "$PGDIR/" && chown postgres "$PGDIR"/*.sql
    su postgres -c "psql -h $PGDIR -p $PGPORT -q -c 'CREATE DATABASE apex' && psql -h $PGDIR -p $PGPORT -d apex -v ON_ERROR_STOP=1 -q -f $PGDIR/0001_init.sql && psql -h $PGDIR -p $PGPORT -d apex -v ON_ERROR_STOP=1 -q -t -f $PGDIR/0001_check.sql"
else
    SKIPPED+=("Postgres checks (needs root and $PG_BIN)")
fi

if "$PY" -c 'import chdb' 2>/dev/null; then
    step "ClickHouse (embedded chdb): migrations and candle view"
    "$PY" migrations/clickhouse/tests/0001_check.py | tail -1
else
    SKIPPED+=("ClickHouse checks (pip install chdb)")
fi

if [ "${APEX_LIVE_SOLANA:-}" = 1 ]; then
    step "Live mainnet (read-only): feed, round trip, order path"
    cargo test -q --manifest-path rust/Cargo.toml -p apex-solana --test live_mainnet -- --nocapture 2>&1 | grep -E 'LIVE|test result'
else
    SKIPPED+=("live mainnet checks (set APEX_LIVE_SOLANA=1)")
fi

printf '\nAll suites that ran passed.\n'
for s in "${SKIPPED[@]:-}"; do [ -n "$s" ] && printf 'skipped: %s\n' "$s"; done
exit 0
