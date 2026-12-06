"""AUDITOR's tools: reconcile ledger/fills/receipts, check the rules were followed, cross-check CLI votes against the
COURT posts AUDITOR read, hunt for leaked keys. Findings become incidents; a broken limit pauses that lane 24 h."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import db, incidents, integrity, keys, paper
from .util import home, iso, now

KEY_PATTERNS = {
    "telegram_bot_token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "anthropic_key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "xai_key": re.compile(r"\bxai-[A-Za-z0-9]{20,}"),
    "alpaca_key_id": re.compile(r"\b(?:PK|AK|CK)[A-Z0-9]{16,24}\b"),
    "helius_url_key": re.compile(r"api-key=[0-9a-fA-F-]{30,}"),
    "bearer_token": re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}"),
}
SKIP_DIRS = {".venv", ".git", "__pycache__", "node_modules", "backups"}


def _mask(s: str) -> str:
    return s[:4] + "…" + s[-2:] if len(s) > 8 else "…"


def secrets_scan(root: str | None = None) -> dict:
    base = Path(root) if root else home().parent
    if not base.exists():
        base = home()
    values = keys.all_values()
    findings = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            p = Path(dirpath) / fn
            if fn == ".env" and p.parent == home():
                continue
            if p.suffix in (".db", ".db-wal", ".db-shm", ".zip", ".png", ".jpg", ".pyc"):
                continue
            try:
                if p.stat().st_size > 2_000_000:
                    continue
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for v in values:
                if v in text:
                    findings.append({"file": str(p), "kind": "configured key value", "sample": _mask(v)})
            for kind, pat in KEY_PATTERNS.items():
                for m in pat.finditer(text):
                    findings.append({"file": str(p), "kind": kind, "sample": _mask(m.group(0))})
    if findings:
        incidents.open_incident("secret_leak", f"{len(findings)} key-shaped string(s) outside .env: "
                                               f"{sorted({f['file'] for f in findings})[:5]}")
    return {"ok": not findings, "root": str(base), "findings": findings[:50]}


def reconcile() -> dict:
    from . import execution
    f = []
    for r in db.q("SELECT id, receipt_kind, receipt_ref FROM fills WHERE receipt_kind='' OR receipt_ref=''"):
        f.append(f"fill {r['id']} has no receipt")
    for r in db.q("SELECT id FROM positions"):
        q = paper.position_qty(r["id"])
        if q < -1e-9:
            f.append(f"{r['id']} negative qty {q}")
    for r in db.q("SELECT id FROM orders WHERE id NOT LIKE 'MEME-%'"):
        f.append(f"order {r['id']} not MEME- tagged")
    try:
        f += execution.reconcile_venue()
    except Exception as e:
        f.append(f"venue reconcile failed: {type(e).__name__}")
    return {"ok": not f, "findings": f}


def rules_followed() -> dict:
    """Executed actions vs limits. A breach (a bug let it through) pauses that lane 24h and opens an incident."""
    f = []
    for r in db.q("SELECT * FROM positions WHERE label='PAPER'"):
        pid, lane = r["id"], r["lane"]
        if paper.last_event(pid, "STOP_LIVE") is None and paper.position_qty(pid) > 0:
            f.append((lane, f"{pid}: open with no live stop"))
        t = db.one("SELECT * FROM tickets WHERE id=?", (r["ticket_id"],)) if r["ticket_id"] else None
        if t is None:
            f.append((lane, f"{pid}: position without a ticket"))
            continue
        fired = db.one("SELECT qty FROM ticket_events WHERE ticket_id=? AND event='FIRED'", (t["id"],))
        buys = db.one("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE position_id=? AND side='buy'", (pid,))["q"]
        if fired and buys > (fired["qty"] or 0) * 1.000001:
            f.append((lane, f"{pid}: filled {buys} > approved {fired['qty']}"))
        snap = json.loads(t["limits_snapshot"])
        notional = buys * r["entry"]
        cap = snap.get(f"{lane}.max_position", 1) * paper.bankroll(lane) * 1.5
        if notional > cap:
            f.append((lane, f"{pid}: notional ${notional:.2f} far above MAX_POSITION"))
    for lane, msg in f:
        key = f"breach_seen:{msg}"
        if not db.get_state(key):
            db.set_state(key, iso(now()))
            incidents.open_incident("rule_breach", msg, lane=lane)
    return {"ok": not f, "findings": [m for _, m in f]}


def votes(posts_file: str | None = None) -> dict:
    """Cross-check every Bot-filed vote's text against the COURT post AUDITOR copied (JSON lines: seat, case_id,
    text). Without a file, list the Bot votes of the last 48 h that still need checking."""
    rows = db.q("SELECT case_id, seat, vote, post_text, ts FROM votes WHERE filed_by='BOT' ORDER BY id DESC LIMIT 200")
    if not posts_file:
        return {"ok": True, "to_check": [dict(r) for r in rows[:50]],
                "how": "paste each seat's COURT post as JSON lines {seat, case_id, text} and pass --posts FILE"}
    posts = {}
    for line in Path(posts_file).read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            posts[(d["case_id"], d["seat"])] = " ".join(d["text"].split())
    mism = []
    for r in rows:
        k = (r["case_id"], r["seat"])
        if k not in posts:
            continue
        if " ".join(r["post_text"].split()) not in posts[k] and posts[k] not in " ".join(r["post_text"].split()):
            mism.append(f"{r['seat']} on {r['case_id']}: CLI vote text != COURT post")
    for m in mism:
        incidents.open_incident("vote_mismatch", m)
    return {"ok": not mism, "checked": len(posts), "mismatches": mism}


def daily() -> dict:
    from . import reports
    integ = integrity.check()
    out = {"reconcile": reconcile(), "rules": rules_followed(), "integrity": integ, "secrets": secrets_scan(),
           "scorecards": reports.scorecards(7)["numbers"]}
    for seat, sc in out["scorecards"].items():
        if sc.get("rubber_stamping"):
            incidents.open_incident("rubber_stamping", f"{seat} voted YES on 9+ of its last 10 cases")
    out["ok"] = all(v.get("ok", True) for k, v in out.items() if isinstance(v, dict) and k != "scorecards")
    return out


def weekly() -> dict:
    from . import reports
    return {"weekly": reports.weekly(), "daily_checks": daily()}
