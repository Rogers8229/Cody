-- Behavioural checks for 0001_init.sql: every safety rule must reject what it forbids.
-- Run: psql -v ON_ERROR_STOP=1 -f 0001_check.sql (on a database migrated with 0001).
SET search_path = apex;

CREATE FUNCTION pg_temp.must_fail(sql text, needle text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE sql;
    EXCEPTION WHEN others THEN
        IF position(needle IN SQLERRM) = 0 THEN
            RAISE EXCEPTION 'expected an error containing "%", got: %', needle, SQLERRM;
        END IF;
        RETURN;
    END;
    RAISE EXCEPTION 'expected failure did not happen: %', sql;
END $$;

INSERT INTO orders (order_id, chain, side, token, strategy, cause_key, amount_in, max_slippage_bps)
VALUES ('ord_0123456789abcdef0123456789abcdef', 'solana', 'buy', 'Mint', 'sniper', 'solana:pumpfun:launch:Mint', 10000000, 500);

-- a redelivered intent cannot create a second order
SELECT pg_temp.must_fail($$INSERT INTO orders (order_id, chain, side, token, strategy, cause_key, amount_in, max_slippage_bps)
    VALUES ('ord_0123456789abcdef0123456789abcdef', 'solana', 'buy', 'Mint', 'sniper', 'k', 1, 1)$$, 'duplicate key');
INSERT INTO orders (order_id, chain, side, token, strategy, cause_key, amount_in, max_slippage_bps)
VALUES ('ord_0123456789abcdef0123456789abcdef', 'solana', 'buy', 'Mint', 'sniper', 'k', 1, 1) ON CONFLICT DO NOTHING;
SELECT pg_temp.must_fail($$INSERT INTO orders (order_id, chain, side, token, strategy, cause_key, amount_in, max_slippage_bps)
    VALUES ('not-an-order-id', 'solana', 'buy', 'Mint', 'sniper', 'k', 1, 1)$$, 'orders_order_id_check');

-- state only moves forward; signatures only accumulate
SELECT pg_temp.must_fail($$UPDATE orders SET state = 'landed' WHERE order_id = 'ord_0123456789abcdef0123456789abcdef'$$, 'illegal order transition');
UPDATE orders SET state = 'prepared' WHERE order_id = 'ord_0123456789abcdef0123456789abcdef';
UPDATE orders SET state = 'submitted', signatures = ARRAY['sig1'] WHERE order_id = 'ord_0123456789abcdef0123456789abcdef';
UPDATE orders SET signatures = ARRAY['sig1', 'sig2'] WHERE order_id = 'ord_0123456789abcdef0123456789abcdef';
SELECT pg_temp.must_fail($$UPDATE orders SET signatures = ARRAY['sig2'] WHERE order_id = 'ord_0123456789abcdef0123456789abcdef'$$, 'may only be appended');
UPDATE orders SET state = 'landed' WHERE order_id = 'ord_0123456789abcdef0123456789abcdef';
SELECT pg_temp.must_fail($$UPDATE orders SET state = 'submitted' WHERE order_id = 'ord_0123456789abcdef0123456789abcdef'$$, 'illegal order transition');
SELECT pg_temp.must_fail($$UPDATE orders SET error = 'x' WHERE order_id = 'ord_0123456789abcdef0123456789abcdef'$$, 'is final');

-- a transaction is booked once
INSERT INTO fills (order_id, signature, slot, success, quote_amount, token_amount) VALUES ('ord_0123456789abcdef0123456789abcdef', 'sig2', 1, true, 9999902, 350619884638);
SELECT pg_temp.must_fail($$INSERT INTO fills (order_id, signature, slot, success, quote_amount, token_amount)
    VALUES ('ord_0123456789abcdef0123456789abcdef', 'sig2', 1, true, 1, 1)$$, 'duplicate key');

-- one open position per token and strategy
INSERT INTO positions (chain, token, strategy, quantity, cost_basis) VALUES ('solana', 'Mint', 'sniper', 1, 1);
SELECT pg_temp.must_fail($$INSERT INTO positions (chain, token, strategy, quantity, cost_basis) VALUES ('solana', 'Mint', 'sniper', 1, 1)$$, 'positions_one_open');
UPDATE positions SET state = 'closed', closed_at = now() WHERE token = 'Mint';
INSERT INTO positions (chain, token, strategy, quantity, cost_basis) VALUES ('solana', 'Mint', 'sniper', 2, 2);

-- append-only ledger and audit log
INSERT INTO ledger (chain, asset, amount, reason, order_id) VALUES ('solana', 'native', -9999902, 'fill', 'ord_0123456789abcdef0123456789abcdef');
SELECT pg_temp.must_fail($$UPDATE ledger SET amount = 1$$, 'append-only');
SELECT pg_temp.must_fail($$DELETE FROM ledger$$, 'append-only');
SELECT pg_temp.must_fail($$TRUNCATE ledger$$, 'append-only');
INSERT INTO audit_log (agent, action, subject, trace_id, inputs, decision)
VALUES ('strategist', 'enter', 'Mint', '4bf92f3577b34da6a3ce929d0e0e4736', '{"rug_score": 72}', '{"size_sol": 0.05}');
SELECT pg_temp.must_fail($$UPDATE audit_log SET decision = '{}'$$, 'append-only');
SELECT pg_temp.must_fail($$DELETE FROM audit_log$$, 'append-only');

-- kill switch: single row; release needs the unlock nonce
SELECT pg_temp.must_fail($$INSERT INTO kill_switch (id) VALUES (true)$$, 'duplicate key');
SELECT pg_temp.must_fail($$DELETE FROM kill_switch$$, 'append-only');
SELECT pg_temp.must_fail($$UPDATE kill_switch SET engaged = true$$, 'kill_switch_check');
UPDATE kill_switch SET engaged = true, flatten = true, reason = 'test', engaged_by = 'cli', engaged_at = now(), unlock_nonce = 'n-123';
SELECT pg_temp.must_fail($$UPDATE kill_switch SET engaged = false$$, 'unlock nonce');
SET apex.unlock_nonce = 'wrong';
SELECT pg_temp.must_fail($$UPDATE kill_switch SET engaged = false$$, 'unlock nonce');
SET apex.unlock_nonce = 'n-123';
UPDATE kill_switch SET engaged = false, unlock_nonce = NULL, engaged_at = NULL;

-- one active parameter set per profile
INSERT INTO param_sets (profile, params, promoted_at) VALUES ('sniper', '{}', now());
SELECT pg_temp.must_fail($$INSERT INTO param_sets (profile, params, promoted_at) VALUES ('sniper', '{}', now())$$, 'param_sets_one_active');

SELECT 'all postgres checks passed' AS result;
