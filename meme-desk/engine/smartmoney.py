"""Smart money and callers (Lane B signals). Leads, never evidence: every signal still goes through every gate, the
LATE check, the retest rule and (for paper) the court.

- Wallets: only wallets TRACKER filed that passed the wallet rules (`intel add wallet` -> admitted). Their moves are
  decoded from public chain data (Solana RPC) before they count: token, first buy / add / exit, amount, time.
- Smart-money cluster: >= 2 vetted wallets make a FIRST buy of the same token within 30 minutes. More than 3 wallets
  in one token is still ONE idea. One wallet is never a reason to buy.
- Callers: PULSE logs each call with the on-chain price that minute; the Engine scores it at +1 h, +24 h and +7 d
  against SOL. A caller counts after 30 scored calls; usually LATE or pushing paid tokens -> muted.
- Caller cluster: >= 2 unmuted callers call the same token within 60 minutes, with an on-chain price (confirmation).
"""
from __future__ import annotations

import datetime as dt
import json

from . import db, feeds
from .util import iso, now, parse_ts

DDL = """
CREATE TABLE IF NOT EXISTS wallet_moves (signature TEXT NOT NULL, wallet TEXT NOT NULL, mint TEXT NOT NULL,
  kind TEXT NOT NULL, amount REAL NOT NULL, block_time INTEGER, ts TEXT NOT NULL, PRIMARY KEY (signature, wallet, mint));
CREATE TABLE IF NOT EXISTS call_scores (call_id INTEGER NOT NULL, horizon TEXT NOT NULL, ret REAL, sol_ret REAL,
  excess REAL, ts TEXT NOT NULL, PRIMARY KEY (call_id, horizon));
"""
HORIZONS = {"1h": dt.timedelta(hours=1), "24h": dt.timedelta(hours=24), "7d": dt.timedelta(days=7)}
WALLETS_PER_TICK = 3


def _init():
    db.connect().executescript(DDL)


def vetted_wallets() -> list[str]:
    out = []
    for r in db.q("SELECT data FROM intel WHERE kind='wallet' ORDER BY id"):
        d = json.loads(r["data"])
        if d.get("admitted") and d["address"] not in out:
            out.append(d["address"])
    removed = {json.loads(r["data"]).get("value") for r in db.q("SELECT data FROM intel WHERE kind='note'")
               if "removed wallet" in json.loads(r["data"]).get("text", "")}
    return [w for w in out if w not in removed]


def poll_wallets(decoder=None) -> int:
    """Decode a few vetted wallets' recent moves per tick (public RPC is rate-limited; Helius is faster)."""
    _init()
    wallets = vetted_wallets()
    if not wallets:
        return 0
    k = db.get_state("sm:cursor", 0) % len(wallets)
    batch = (wallets[k:] + wallets[:k])[:WALLETS_PER_TICK]
    db.set_state("sm:cursor", k + len(batch))
    decode = decoder or feeds.decode_wallet_moves
    n = 0
    for w in batch:
        try:
            moves = decode(w)
        except Exception:
            continue
        for m in moves:
            cur = db.connect().execute(
                "INSERT OR IGNORE INTO wallet_moves(signature, wallet, mint, kind, amount, block_time, ts) "
                "VALUES (?,?,?,?,?,?,?)", (m["signature"], w, m["mint"], m["kind"], m["amount"], m.get("ts"),
                                           iso(now())))
            n += cur.rowcount
    return n


def clusters(window_min: int = 30, min_wallets: int = 2) -> list[dict]:
    """Tokens where >= min_wallets vetted wallets made a FIRST buy within window_min minutes (block time)."""
    _init()
    since = int((now() - dt.timedelta(hours=6)).timestamp())
    rows = db.q("SELECT mint, wallet, MIN(block_time) t FROM wallet_moves WHERE kind='first_buy' AND block_time>=? "
                "GROUP BY mint, wallet", (since,))
    by: dict[str, list[tuple[int, str]]] = {}
    for r in rows:
        by.setdefault(r["mint"], []).append((r["t"], r["wallet"]))
    out = []
    for mint, buys in by.items():
        buys.sort()
        for i in range(len(buys)):
            grp = [b for b in buys if 0 <= b[0] - buys[i][0] <= window_min * 60]
            if len({w for _, w in grp}) >= min_wallets:
                out.append({"mint": mint, "wallets": sorted({w for _, w in grp}), "first_buy_ts": buys[i][0],
                            "one_idea": True})
                break
    return out


# ------------------------------------------------------------------ callers

def calls(since_days: float = 8) -> list[dict]:
    out = []
    for r in db.q("SELECT id, data FROM intel WHERE kind='call' AND ts>=? ORDER BY id",
                  (iso(now() - dt.timedelta(days=since_days)),)):
        d = json.loads(r["data"])
        d["id"] = r["id"]
        out.append(d)
    return out


def _sol_ret(t0, t1) -> float | None:
    bars = feeds.cached_bars("SOL/USD")
    a = [b["c"] for b in bars if b["t"] <= iso(t0)]
    b_ = [b["c"] for b in bars if b["t"] <= iso(t1)]
    return (b_[-1] / a[-1] - 1) if a and b_ else None


def score_calls(price_fn=None) -> int:
    """Score each call at +1h, +24h and +7d: token return vs SOL return over the same span (on-chain prices)."""
    _init()
    due = []
    for c in calls():
        if not c.get("onchain_price"):
            continue
        t0 = parse_ts(c["call_ts"])
        for h, span in HORIZONS.items():
            if now() >= t0 + span and not db.one("SELECT 1 FROM call_scores WHERE call_id=? AND horizon=?",
                                                 (c["id"], h)):
                due.append((c, h, t0, span))
    if not due:
        return 0
    prices = (price_fn or (lambda ms: {m: (p or {}).get("price_usd") for m, p in feeds.dexscreener_pairs(ms).items()}))(
        sorted({c["token"] for c, *_ in due}))
    n = 0
    for c, h, t0, span in due:
        px = prices.get(c["token"])
        ret = (px / c["onchain_price"] - 1) if px else -1.0  # no price any more = treated as a dead token
        sr = _sol_ret(t0, t0 + span)
        db.connect().execute("INSERT OR IGNORE INTO call_scores(call_id, horizon, ret, sol_ret, excess, ts) "
                             "VALUES (?,?,?,?,?,?)", (c["id"], h, ret, sr, (ret - sr) if sr is not None else None,
                                                      iso(now())))
        n += 1
    return n


def caller_scorecard() -> dict:
    _init()
    out: dict[str, dict] = {}
    for c in calls(since_days=3650):
        s = out.setdefault(c["caller"], {"calls": 0, "scored_24h": 0, "excess_24h": [], "paid": 0, "late": 0})
        s["calls"] += 1
        s["paid"] += int(bool(c.get("paid_promo")))
        s["late"] += int(bool(c.get("late")))
        r = db.one("SELECT excess FROM call_scores WHERE call_id=? AND horizon='24h'", (c["id"],))
        if r and r["excess"] is not None:
            s["scored_24h"] += 1
            s["excess_24h"].append(r["excess"])
    for s in out.values():
        ex = s.pop("excess_24h")
        s["avg_excess_24h_vs_sol"] = round(sum(ex) / len(ex), 4) if ex else None
        s["counts"] = s["scored_24h"] >= 30
        s["muted"] = s["counts"] and (s["late"] / s["calls"] > 0.5 or s["paid"] / s["calls"] > 0.5 or
                                      (s["avg_excess_24h_vs_sol"] or 0) < 0)
    return out


def caller_clusters(window_min: int = 60, min_callers: int = 2) -> list[dict]:
    card = caller_scorecard()
    by: dict[str, list] = {}
    for c in calls(since_days=1):
        if not c.get("onchain_price") or card.get(c["caller"], {}).get("muted"):
            continue
        by.setdefault(c["token"], []).append((parse_ts(c["call_ts"]), c["caller"], c["onchain_price"]))
    out = []
    for mint, xs in by.items():
        xs.sort()
        grp = [x for x in xs if (x[0] - xs[0][0]).total_seconds() <= window_min * 60]
        if len({x[1] for x in grp}) >= min_callers:
            out.append({"mint": mint, "callers": sorted({x[1] for x in grp}), "first_call_price": xs[0][2]})
    return out
