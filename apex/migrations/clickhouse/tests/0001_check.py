"""Apply 0001_init.sql to an embedded ClickHouse (chdb) and check the candle view.

    pip install chdb && python 0001_check.py
"""
import pathlib
import sys
import tempfile

from chdb import session

ddl = (pathlib.Path(__file__).resolve().parents[1] / "0001_init.sql").read_text()
# drop comments first (they may contain ';'), then split into statements
code = "\n".join(line.split("--", 1)[0] for line in ddl.splitlines())
s = session.Session(tempfile.mkdtemp(prefix="apex-ch-"))
for stmt in (x.strip() for x in code.split(";")):
    if stmt:
        s.query(stmt)

s.query("""INSERT INTO apex.ticks (chain, venue, token, side, quote_amount, token_amount, quote_reserve, token_reserve,
                                   trader, slot, tx, observed_at, flags) VALUES
    ('solana','pumpfun','MintA','buy', 1000000000, 30000000000000, 31000000000, 1043000000000000, 'u1', 10, 't1', '2026-12-06 22:00:00.100', []),
    ('solana','pumpfun','MintA','buy', 2000000000, 55000000000000, 33000000000,  988000000000000, 'u2', 10, 't2', '2026-12-06 22:00:00.500', []),
    ('solana','pumpfun','MintA','sell', 500000000, 15000000000000, 32500000000, 1003000000000000, 'u1', 11, 't3', '2026-12-06 22:00:00.900', []),
    ('solana','pumpfun','MintA','buy',  100000000,  3000000000000, 32600000000, 1000000000000000, 'u3', 12, 't4', '2026-12-06 22:00:01.200', [])""")
rows = s.query("""SELECT bucket, argMinMerge(open) AS o, max(high) AS h, min(low) AS l, argMaxMerge(close) AS c,
                         sum(volume_quote) AS v, sum(buy_volume_quote) AS bv, sum(trades) AS n, uniqMerge(traders) AS u
                  FROM apex.candles_1s GROUP BY bucket ORDER BY bucket""", "CSV").bytes().decode().strip().splitlines()
print("\n".join(rows))
first = rows[0].split(",")
assert first[0] == '"2026-12-06 22:00:00"', first
o, h, l, c = (float(x) for x in first[1:5])
assert abs(o - 1e9 / 30e12) < 1e-15 and abs(c - 5e8 / 15e12) < 1e-15, (o, c)
assert h >= o and h >= c and l <= o and l <= c
assert first[5:9] == ["3500000000", "3000000000", "3", "2"], first[5:9]
assert rows[1].split(",")[7] == "1"
s.query("INSERT INTO apex.signals (idempotency_key, chain, kind, venue, token, tx, slot, commitment, age_ms, observed_at, flags, token_reserve, quote_reserve, quote_token) VALUES ('solana:pumpfun:launch:MintA','solana','launch','pumpfun','MintA','t0',9,'processed',3,'2026-12-06 21:59:59.000',[],1073000000000000,30000000000,'So11111111111111111111111111111111111111112')")
s.query("INSERT INTO apex.signals (idempotency_key, chain, kind, venue, token, tx, slot, commitment, age_ms, observed_at, flags, token_reserve, quote_reserve, quote_token) VALUES ('solana:pumpfun:launch:MintA','solana','launch','pumpfun','MintA','t0',9,'processed',5,'2026-12-06 21:59:59.001',[],1073000000000000,30000000000,'So11111111111111111111111111111111111111112')")
assert s.query("SELECT count() FROM apex.signals FINAL", "CSV").bytes().decode().strip() == "1", "signals dedup by key"
print("all clickhouse checks passed")
sys.exit(0)
