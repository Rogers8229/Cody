-- APEX DESK market data (ClickHouse): trade ticks, 1-second candles, signal history.
-- Amounts are UInt256 so EVM token amounts fit; prices are Float64 (analytics only:
-- execution never prices from ClickHouse).

CREATE DATABASE IF NOT EXISTS apex;

CREATE TABLE IF NOT EXISTS apex.ticks
(
    chain         LowCardinality(String),
    venue         LowCardinality(String),
    token         String,
    side          Enum8('buy' = 1, 'sell' = 2),
    quote_amount  UInt256,
    token_amount  UInt256,
    quote_reserve UInt256,
    token_reserve UInt256,
    trader        String,
    slot          UInt64,
    tx            String,
    observed_at   DateTime64(9, 'UTC'),
    flags         Array(LowCardinality(String)),
    price         Float64 MATERIALIZED if(token_amount = 0, 0, toFloat64(quote_amount) / toFloat64(token_amount))
)
ENGINE = ReplacingMergeTree
PARTITION BY toDate(observed_at)
ORDER BY (chain, token, tx, side, trader)    -- a redelivered tick collapses on merge
TTL toDateTime(observed_at) + INTERVAL 30 DAY;

CREATE TABLE IF NOT EXISTS apex.candles_1s
(
    chain             LowCardinality(String),
    venue             LowCardinality(String),
    token             String,
    bucket            DateTime('UTC'),
    open              AggregateFunction(argMin, Float64, DateTime64(9, 'UTC')),
    high              SimpleAggregateFunction(max, Float64),
    low               SimpleAggregateFunction(min, Float64),
    close             AggregateFunction(argMax, Float64, DateTime64(9, 'UTC')),
    volume_quote      SimpleAggregateFunction(sum, UInt256),
    buy_volume_quote  SimpleAggregateFunction(sum, UInt256),
    sell_volume_quote SimpleAggregateFunction(sum, UInt256),
    trades            SimpleAggregateFunction(sum, UInt64),
    traders           AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toDate(bucket)
ORDER BY (chain, token, venue, bucket)    -- per venue: a token trades on its curve, then its AMM
TTL bucket + INTERVAL 30 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS apex.candles_1s_mv TO apex.candles_1s AS
SELECT
    chain,
    venue,
    token,
    toDateTime(toStartOfSecond(observed_at), 'UTC') AS bucket,
    argMinState(price, observed_at)                AS open,
    max(price)                                     AS high,
    min(price)                                     AS low,
    argMaxState(price, observed_at)                AS close,
    sum(quote_amount)                              AS volume_quote,
    sumIf(quote_amount, side = 'buy')              AS buy_volume_quote,
    sumIf(quote_amount, side = 'sell')             AS sell_volume_quote,
    count()                                        AS trades,
    uniqState(trader)                              AS traders
FROM apex.ticks
GROUP BY chain, venue, token, bucket;

-- Every TokenSignal, deduplicated by its idempotency key.
CREATE TABLE IF NOT EXISTS apex.signals
(
    idempotency_key String,
    chain           LowCardinality(String),
    kind            LowCardinality(String),
    venue           LowCardinality(String),
    token           String,
    pool            Nullable(String),
    tx              String,
    slot            UInt64,
    commitment      LowCardinality(String),
    age_ms          UInt32,
    observed_at     DateTime64(9, 'UTC'),
    creator         Nullable(String),
    name            Nullable(String),
    symbol          Nullable(String),
    flags           Array(LowCardinality(String)),
    token_reserve   UInt256,
    quote_reserve   UInt256,
    quote_token     String
)
ENGINE = ReplacingMergeTree(observed_at)
PARTITION BY toYYYYMM(observed_at)
ORDER BY idempotency_key;
