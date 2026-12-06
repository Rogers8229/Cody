"""SQLite store: runtime/desk.db is the source of truth.

Ledger tables are append-only: SQLite triggers refuse UPDATE and DELETE. A correction is a new row
that points to the row it corrects. Only `state` (live switches, heartbeats, marks) is mutable.
"""
from __future__ import annotations

import json
import sqlite3
import threading

from .util import dumps, iso, now, runtime_dir

SCHEMA_VERSION = 1

APPEND_ONLY = [
    "limits", "events_log", "candidates", "gate_results", "cases", "case_status", "pitches", "votes",
    "verdicts", "tickets", "ticket_events", "orders", "order_events", "fills", "positions",
    "position_events", "intel", "blacklist", "graveyard", "halts", "halt_lifts", "incidents",
    "webhook_calls", "shadow", "shadow_marks", "equity_marks", "rules", "counsel_calls",
    "telegram_log", "otps", "otp_uses", "downtime", "deploys", "red_flags",
]

DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, value REAL NOT NULL,
  set_by TEXT NOT NULL, reason TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL,
  command TEXT NOT NULL, args TEXT NOT NULL, ok INTEGER NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, lane TEXT NOT NULL, symbol TEXT NOT NULL, setup TEXT NOT NULL,
  setup_version TEXT NOT NULL, ts TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gate_results (id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT NOT NULL, stage TEXT NOT NULL,
  gate TEXT NOT NULL, passed INTEGER NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL, fetched_at TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, lane TEXT NOT NULL, kind TEXT NOT NULL,
  opened_at TEXT NOT NULL, deadline TEXT NOT NULL, judge_deadline TEXT NOT NULL, file TEXT NOT NULL, release TEXT NOT NULL,
  setup_version TEXT NOT NULL, limits_snapshot TEXT NOT NULL, prior_case_id TEXT);
CREATE TABLE IF NOT EXISTS case_status (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, status TEXT NOT NULL,
  reason TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pitches (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, actor TEXT NOT NULL,
  narrative TEXT NOT NULL, stage TEXT NOT NULL, text TEXT NOT NULL, sources TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS votes (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, seat TEXT NOT NULL,
  vote TEXT NOT NULL, confidence REAL NOT NULL, reason TEXT NOT NULL, strongest_risk TEXT NOT NULL, sources TEXT NOT NULL,
  filed_by TEXT NOT NULL, post_text TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS verdicts (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, decision TEXT NOT NULL,
  reason TEXT NOT NULL, confirmed_posts TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, case_id TEXT NOT NULL, lane TEXT NOT NULL, symbol TEXT NOT NULL,
  setup TEXT NOT NULL, narrative TEXT NOT NULL, approved_qty REAL NOT NULL, breakout REAL NOT NULL, stop REAL NOT NULL,
  t1 REAL NOT NULL, t2 REAL NOT NULL, invalidation REAL NOT NULL, expires_at TEXT NOT NULL, ts TEXT NOT NULL,
  release TEXT NOT NULL, setup_version TEXT NOT NULL, limits_snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL, event TEXT NOT NULL,
  qty REAL, reason TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, ticket_id TEXT, position_id TEXT, lane TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL, type TEXT NOT NULL, qty REAL NOT NULL, limit_price REAL, stop_price REAL, purpose TEXT NOT NULL,
  ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_events (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, event TEXT NOT NULL,
  venue_order_id TEXT, detail TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, position_id TEXT NOT NULL, lane TEXT NOT NULL,
  symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, fee REAL NOT NULL, ts TEXT NOT NULL,
  receipt_kind TEXT NOT NULL, receipt_ref TEXT NOT NULL, label TEXT NOT NULL, release TEXT NOT NULL, reason TEXT NOT NULL,
  corrects_fill_id INTEGER);
CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, ticket_id TEXT, lane TEXT NOT NULL, symbol TEXT NOT NULL,
  setup TEXT NOT NULL, narrative TEXT NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL, t1 REAL NOT NULL, t2 REAL NOT NULL,
  invalidation REAL NOT NULL, time_stop_at TEXT NOT NULL, label TEXT NOT NULL, ts TEXT NOT NULL, release TEXT NOT NULL,
  setup_version TEXT NOT NULL, limits_snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS position_events (id INTEGER PRIMARY KEY AUTOINCREMENT, position_id TEXT NOT NULL, event TEXT NOT NULL,
  value TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS intel (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, actor TEXT NOT NULL, data TEXT NOT NULL,
  ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS blacklist (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, value TEXT NOT NULL,
  reason TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS graveyard (id INTEGER PRIMARY KEY AUTOINCREMENT, setup TEXT NOT NULL, until TEXT NOT NULL,
  reason TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS halts (id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, reason TEXT NOT NULL,
  lift_rule TEXT NOT NULL, actor TEXT NOT NULL, open_positions TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS halt_lifts (id INTEGER PRIMARY KEY AUTOINCREMENT, halt_id TEXT NOT NULL, actor TEXT NOT NULL,
  reason TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS incidents (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, detail TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, seat TEXT NOT NULL, event TEXT NOT NULL,
  ref_id TEXT NOT NULL, status INTEGER NOT NULL, ok INTEGER NOT NULL, note TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shadow (id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, lane TEXT NOT NULL, symbol TEXT NOT NULL,
  setup TEXT NOT NULL, kind TEXT NOT NULL, entry REAL, stop REAL, t1 REAL, t2 REAL, qty REAL, quote_ref TEXT, ts TEXT NOT NULL,
  data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_marks (id INTEGER PRIMARY KEY AUTOINCREMENT, shadow_id TEXT NOT NULL, price REAL,
  liquidity REAL, note TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS equity_marks (id INTEGER PRIMARY KEY AUTOINCREMENT, lane TEXT NOT NULL, equity REAL NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rules (id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, text TEXT NOT NULL,
  because TEXT NOT NULL, test_name TEXT NOT NULL, from_trade TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counsel_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, verdict TEXT NOT NULL,
  usd REAL NOT NULL, detail TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_log (id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT NOT NULL, from_owner INTEGER NOT NULL,
  text TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS otps (id INTEGER PRIMARY KEY AUTOINCREMENT, code_hash TEXT NOT NULL, action TEXT NOT NULL,
  expires_at TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS otp_uses (id INTEGER PRIMARY KEY AUTOINCREMENT, otp_id INTEGER NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS downtime (id INTEGER PRIMARY KEY AUTOINCREMENT, start_ts TEXT NOT NULL, end_ts TEXT NOT NULL,
  seconds REAL NOT NULL, effect TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deploys (id INTEGER PRIMARY KEY AUTOINCREMENT, release TEXT NOT NULL, code_hash TEXT NOT NULL,
  actor TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS red_flags (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, text TEXT NOT NULL, ts TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_votes_case ON votes(case_id);
CREATE INDEX IF NOT EXISTS ix_fills_pos ON fills(position_id);
CREATE INDEX IF NOT EXISTS ix_pe_pos ON position_events(position_id);
CREATE INDEX IF NOT EXISTS ix_te_t ON ticket_events(ticket_id);
CREATE INDEX IF NOT EXISTS ix_cs_case ON case_status(case_id);
CREATE INDEX IF NOT EXISTS ix_gr_c ON gate_results(candidate_id);
CREATE INDEX IF NOT EXISTS ix_sm_shadow ON shadow_marks(shadow_id, id);
CREATE INDEX IF NOT EXISTS ix_shadow_lkt ON shadow(lane, kind, ts);
CREATE INDEX IF NOT EXISTS ix_cand_ts ON candidates(ts);
CREATE INDEX IF NOT EXISTS ix_gr_ts ON gate_results(ts);
CREATE INDEX IF NOT EXISTS ix_wh_ts ON webhook_calls(ts);
"""

_local = threading.local()


def db_path():
    return runtime_dir("runtime") / "desk.db"


def connect() -> sqlite3.Connection:
    path = str(db_path())
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "path", None) == path:
        return conn
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    _local.conn, _local.path = conn, path
    migrate(conn)
    return conn


def reset_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
    _local.conn = None
    _local.path = None


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    for t in APPEND_ONLY:
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS ro_upd_{t} BEFORE UPDATE ON {t} "
                     f"BEGIN SELECT RAISE(ABORT, 'append-only table {t}'); END")
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS ro_del_{t} BEFORE DELETE ON {t} "
                     f"BEGIN SELECT RAISE(ABORT, 'append-only table {t}'); END")
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))


def q(sql: str, args=()) -> list[sqlite3.Row]:
    return connect().execute(sql, args).fetchall()


def one(sql: str, args=()):
    return connect().execute(sql, args).fetchone()


def ex(sql: str, args=()) -> int:
    cur = connect().execute(sql, args)
    return cur.lastrowid


def insert(table: str, row: dict) -> int:
    cols = ",".join(row)
    qs = ",".join("?" for _ in row)
    vals = [dumps(v) if isinstance(v, (dict, list)) else v for v in row.values()]
    return ex(f"INSERT INTO {table} ({cols}) VALUES ({qs})", vals)


def get_state(key: str, default=None):
    r = one("SELECT value FROM state WHERE key=?", (key,))
    return json.loads(r["value"]) if r else default


def set_state(key: str, value) -> None:
    ex("INSERT INTO state(key, value, updated_at) VALUES(?,?,?) "
       "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
       (key, json.dumps(value, default=str), iso(now())))


def del_state(key: str) -> None:
    ex("DELETE FROM state WHERE key=?", (key,))


def state_age_seconds(key: str):
    r = one("SELECT updated_at FROM state WHERE key=?", (key,))
    if not r:
        return None
    from .util import parse_ts
    return (now() - parse_ts(r["updated_at"])).total_seconds()
