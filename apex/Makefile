# APEX DESK. Run from apex/.
CARGO := cargo
MANIFEST := --manifest-path rust/Cargo.toml
PY ?= python3

.PHONY: build test test-all live-check run feed bus-check infra-up infra-down probe fmt

build:            ## release build of the hot path
	$(CARGO) build --release $(MANIFEST) -p apex-hotpath

test:             ## offline suites only (no servers, no network)
	$(CARGO) test $(MANIFEST) --workspace
	cd python && $(PY) -m pytest -q

test-all:         ## every suite this machine can run (see scripts/test-all.sh)
	APEX_PYTHON=$(PY) scripts/test-all.sh

live-check:       ## read-only mainnet validation: feed, round trip, order path
	APEX_LIVE_SOLANA=1 APEX_PYTHON=$(PY) scripts/test-all.sh

run: build        ## run the hot path with configs/apex.toml (paper mode unless APEX_DRY_RUN=0)
	rust/target/release/apex-hotpath --config configs/apex.toml run

feed: build       ## print live launch signals for 60 s (no bus)
	rust/target/release/apex-hotpath --config configs/apex.toml feed --secs 60

bus-check: build  ## bus latency through the configured backend
	rust/target/release/apex-hotpath --config configs/apex.toml bus-check --n 2000

infra-up:         ## NATS, Redis, Postgres, ClickHouse, Qdrant, Prometheus, Grafana
	docker compose -f infra/docker-compose.yml up -d

infra-down:
	docker compose -f infra/docker-compose.yml down

probe:            ## re-check Pump.fun layouts against mainnet (after a program upgrade)
	$(PY) scripts/solana/onchain_probe.py check-layouts --idl rust/crates/apex-solana/idl
	$(PY) scripts/solana/onchain_probe.py check-curve-math --idl rust/crates/apex-solana/idl

fmt:
	$(CARGO) fmt $(MANIFEST) --all
