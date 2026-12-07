-- APEX DESK ledger schema (Postgres 16).
--
-- Safety rules live in the database, not only in code:
--  * orders.order_id is the primary key: a redelivered OrderIntent cannot become a
--    second order (the executor INSERTs ... ON CONFLICT DO NOTHING first);
--  * fills.signature is unique: a transaction is booked once;
--  * order state can only move forward (trigger);
--  * ledger and audit_log are append-only (triggers, including TRUNCATE);
--  * at most one open position per (chain, token, strategy);
--  * the kill switch is a single crash-safe row; clearing it needs an unlock nonce.

BEGIN;

CREATE SCHEMA IF NOT EXISTS apex;
SET LOCAL search_path = apex;

CREATE TYPE side AS ENUM ('buy', 'sell');
CREATE TYPE order_state AS ENUM ('intent', 'prepared', 'submitted', 'landed', 'failed', 'expired', 'cancelled');
CREATE TYPE position_state AS ENUM ('open', 'closing', 'closed');

CREATE TABLE orders (
    order_id         text PRIMARY KEY CHECK (order_id ~ '^ord_[0-9a-f]{32}$'),
    chain            text NOT NULL,
    side             side NOT NULL,
    token            text NOT NULL,
    strategy         text NOT NULL,
    cause_key        text NOT NULL,                    -- idempotency key of the triggering event
    amount_in        numeric(39, 0) NOT NULL CHECK (amount_in > 0),
    min_out          numeric(39, 0) CHECK (min_out >= 0),
    max_slippage_bps integer NOT NULL CHECK (max_slippage_bps BETWEEN 0 AND 10000),
    route            text,
    state            order_state NOT NULL DEFAULT 'intent',
    signatures       text[] NOT NULL DEFAULT '{}',     -- every transaction ever broadcast for this order
    nonce_account    text,                             -- durable nonce shared by all its versions
    expiry           jsonb,
    error            text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX orders_unfinished ON orders (state) WHERE state IN ('intent', 'prepared', 'submitted');
CREATE INDEX orders_token ON orders (chain, token);

CREATE FUNCTION order_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.order_id <> OLD.order_id THEN
        RAISE EXCEPTION 'order_id is immutable';
    END IF;
    IF NEW.state <> OLD.state AND NOT (
           (OLD.state = 'intent'    AND NEW.state IN ('prepared', 'cancelled', 'failed'))
        OR (OLD.state = 'prepared'  AND NEW.state IN ('submitted', 'cancelled', 'failed', 'expired'))
        OR (OLD.state = 'submitted' AND NEW.state IN ('landed', 'failed', 'expired'))
    ) THEN
        RAISE EXCEPTION 'illegal order transition % -> % for %', OLD.state, NEW.state, OLD.order_id;
    END IF;
    IF OLD.state IN ('landed', 'failed', 'expired', 'cancelled') AND NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'order % is final (%)', OLD.order_id, OLD.state;
    END IF;
    -- signatures only accumulate (a rebroadcast adds, nothing is forgotten)
    IF NOT (NEW.signatures @> OLD.signatures) THEN
        RAISE EXCEPTION 'signatures of % may only be appended', OLD.order_id;
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END $$;
CREATE TRIGGER orders_transition BEFORE UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION order_transition();

CREATE TABLE fills (
    fill_id      bigserial PRIMARY KEY,
    order_id     text NOT NULL REFERENCES orders (order_id),
    signature    text NOT NULL UNIQUE,                 -- a transaction lands once
    slot         bigint NOT NULL CHECK (slot >= 0),
    success      boolean NOT NULL,
    quote_amount numeric(39, 0) NOT NULL CHECK (quote_amount >= 0),
    token_amount numeric(39, 0) NOT NULL CHECK (token_amount >= 0),
    fee_paid     numeric(39, 0) NOT NULL DEFAULT 0 CHECK (fee_paid >= 0),
    tip_paid     numeric(39, 0) NOT NULL DEFAULT 0 CHECK (tip_paid >= 0),
    paper        boolean NOT NULL DEFAULT false,       -- dry-run fill (simulated)
    landed_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX fills_order ON fills (order_id);

CREATE TABLE positions (
    position_id  bigserial PRIMARY KEY,
    chain        text NOT NULL,
    token        text NOT NULL,
    strategy     text NOT NULL,
    state        position_state NOT NULL DEFAULT 'open',
    quantity     numeric(39, 0) NOT NULL CHECK (quantity >= 0),
    cost_basis   numeric(39, 0) NOT NULL CHECK (cost_basis >= 0),
    realized_pnl numeric(40, 0) NOT NULL DEFAULT 0,
    rug_score    smallint CHECK (rug_score BETWEEN 0 AND 100),
    stop_price   numeric,
    max_hold_until timestamptz,
    adopted      boolean NOT NULL DEFAULT false,       -- found on chain at restart, not in the ledger
    opened_at    timestamptz NOT NULL DEFAULT now(),
    closed_at    timestamptz,
    CHECK ((state = 'closed') = (closed_at IS NOT NULL))
);
CREATE UNIQUE INDEX positions_one_open ON positions (chain, token, strategy) WHERE state <> 'closed';

-- Signed cash and token movements. Append-only.
CREATE TABLE ledger (
    entry_id    bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    chain       text NOT NULL,
    asset       text NOT NULL,                         -- 'native' or a token address
    amount      numeric(40, 0) NOT NULL CHECK (amount <> 0),
    reason      text NOT NULL CHECK (reason IN ('fill', 'fee', 'tip', 'rent', 'transfer', 'reconcile')),
    order_id    text REFERENCES orders (order_id),
    position_id bigint REFERENCES positions (position_id),
    note        text
);
CREATE INDEX ledger_asset ON ledger (chain, asset, at);

-- Every agent decision with its inputs, scores and weights. Append-only.
CREATE TABLE audit_log (
    audit_id bigserial PRIMARY KEY,
    at       timestamptz NOT NULL DEFAULT now(),
    agent    text NOT NULL,
    action   text NOT NULL,
    subject  text,
    trace_id text CHECK (trace_id IS NULL OR trace_id ~ '^[0-9a-f]{32}$'),
    inputs   jsonb NOT NULL,
    scores   jsonb,
    weights  jsonb,
    decision jsonb NOT NULL
);
CREATE INDEX audit_subject ON audit_log (subject, at);
CREATE INDEX audit_trace ON audit_log (trace_id);

CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;
CREATE TRIGGER ledger_append_only BEFORE UPDATE OR DELETE ON ledger FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ledger_no_truncate BEFORE TRUNCATE ON ledger FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_log FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON audit_log FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();

-- The kill switch: one row. Engaging is unconditional; disengaging requires the
-- unlock nonce issued when it was engaged (the controller verifies a signature over
-- it before running the UPDATE that clears it).
CREATE TABLE kill_switch (
    id           boolean PRIMARY KEY DEFAULT true CHECK (id),
    engaged      boolean NOT NULL DEFAULT false,
    flatten      boolean NOT NULL DEFAULT false,
    reason       text,
    engaged_by   text,
    engaged_at   timestamptz,
    unlock_nonce text,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CHECK (NOT engaged OR (unlock_nonce IS NOT NULL AND engaged_at IS NOT NULL))
);
INSERT INTO kill_switch (id) VALUES (true);

CREATE FUNCTION kill_switch_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.engaged AND NOT NEW.engaged AND current_setting('apex.unlock_nonce', true) IS DISTINCT FROM OLD.unlock_nonce THEN
        RAISE EXCEPTION 'kill switch can only be released with its unlock nonce';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END $$;
CREATE TRIGGER kill_switch_guard BEFORE UPDATE ON kill_switch FOR EACH ROW EXECUTE FUNCTION kill_switch_guard();
CREATE TRIGGER kill_switch_no_delete BEFORE DELETE ON kill_switch FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- Restart reconciliation runs: on-chain holdings vs the ledger.
CREATE TABLE reconciliations (
    run_id     bigserial PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    chain      text NOT NULL,
    owner      text NOT NULL,
    slot       bigint NOT NULL,
    native     numeric(39, 0) NOT NULL,
    holdings   jsonb NOT NULL,
    adopted    jsonb NOT NULL DEFAULT '[]',
    mismatches jsonb NOT NULL DEFAULT '[]'
);

-- Parameter sets promoted by EVO, with lineage for rollback; one active per profile.
CREATE TABLE param_sets (
    id          bigserial PRIMARY KEY,
    profile     text NOT NULL,
    params      jsonb NOT NULL,
    metrics     jsonb,
    parent_id   bigint REFERENCES param_sets (id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    promoted_at timestamptz,
    retired_at  timestamptz
);
CREATE UNIQUE INDEX param_sets_one_active ON param_sets (profile) WHERE promoted_at IS NOT NULL AND retired_at IS NULL;

COMMIT;
