"""Memory and the learning loop, in code (rules live in code, not prompts).

- A deployer, wallet or pattern that lost twice is blacklisted (risk-reducing: takes effect now).
- A setup rejected 3 times by the court, or whose paper drawdown reaches 1.5x its backtest's worst, goes to the
  graveyard for 14 days.
- COACH's rule proposals are stored, numbered and exported to rulebook.md; nothing applies itself.
"""
from __future__ import annotations

import datetime as dt

from . import db, journal, limits, paper
from .util import iso, now


def blacklist(kind: str, value: str, reason: str, actor: str) -> None:
    if db.one("SELECT 1 FROM blacklist WHERE value=?", (value,)):
        return
    db.insert("blacklist", {"kind": kind, "value": value, "reason": reason, "actor": actor, "ts": iso(now())})
    journal.append_md("kills.md", f"- {iso(now())} | BLACKLIST {kind} {value} | {reason} | by {actor}")


def graveyard(setup: str, reason: str, actor: str, days: float | None = None) -> str:
    d = days if days is not None else limits.get("desk.graveyard_days")
    until = iso(now() + dt.timedelta(days=d))
    db.insert("graveyard", {"setup": setup, "until": until, "reason": reason, "actor": actor, "ts": iso(now())})
    journal.append_md("graveyard.md", f"- {iso(now())} | {setup} until {until} | {reason} | by {actor}")
    return until


def _losses(where: str, args) -> int:
    return db.one("SELECT COUNT(*) n FROM positions p JOIN position_events e ON e.position_id=p.id "
                  f"AND e.event='CLOSED' WHERE {where} AND CAST(e.value AS REAL)<0", args)["n"]


def after_close(pid: str, r: float) -> None:
    p = db.one("SELECT * FROM positions WHERE id=?", (pid,))
    n = limits.get("desk.blacklist_losses")
    if r < 0:
        pat = f"{p['setup']}:{p['symbol']}"
        if _losses("p.setup=? AND p.symbol=?", (p["setup"], p["symbol"])) >= n:
            blacklist("pattern", pat, f"lost {int(n)} times", "ENGINE")
        dep = db.get_state(f"deployer:{p['symbol']}")
        if dep:
            cnt = sum(1 for row in db.q("SELECT p.symbol FROM positions p JOIN position_events e ON "
                                        "e.position_id=p.id AND e.event='CLOSED' WHERE CAST(e.value AS REAL)<0")
                      if db.get_state(f"deployer:{row['symbol']}") == dep)
            if cnt >= n:
                blacklist("deployer", dep, f"deployer lost {int(n)} times", "ENGINE")
    check_setup_drawdown(p["setup"])


def check_setup_drawdown(setup: str) -> bool:
    book = db.get_state("strategy_book", {}) or {}
    worst = (book.get(setup) or {}).get("mc_worst5_dd")
    if not worst:
        return False
    rs = [paper.position_r(r["id"]) for r in db.q(
        "SELECT p.id FROM positions p JOIN position_events e ON e.position_id=p.id AND e.event='CLOSED' "
        "WHERE p.setup=? AND p.label='PAPER' ORDER BY e.id", (setup,))]
    eq, peak, dd = 1.0, 1.0, 0.0
    for r in rs:
        eq *= 1 + 0.005 * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    if dd >= limits.get("desk.setup_dd_graveyard_mult") * worst:
        graveyard(setup, f"paper drawdown {dd:.1%} >= {limits.get('desk.setup_dd_graveyard_mult')}x backtest worst "
                         f"{worst:.1%}", "ENGINE")
        return True
    return False


def propose_rule(actor: str, text: str, because: str, test_name: str, from_trade: str) -> int:
    today = now().strftime("%Y-%m-%d")
    n_today = db.one("SELECT COUNT(*) n FROM rules WHERE substr(ts,1,10)=?", (today,))["n"]
    if n_today >= 3:
        raise ValueError("at most 3 rule proposals a night")
    rid = db.insert("rules", {"actor": actor, "text": text, "because": because, "test_name": test_name,
                              "from_trade": from_trade, "ts": iso(now())})
    journal.append_md("rulebook.md", f"- RULE #{rid} | {today} | from trade {from_trade} | {text} | because {because} "
                                     f"| test: {test_name} | status: PROPOSED (needs owner OK + Claude Code release)")
    return rid
