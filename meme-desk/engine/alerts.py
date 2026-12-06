"""Telegram: the Engine's direct line to the owner, and the ONLY channel that can make the desk riskier.

Outbound: the 07:30 line and alerts of the allowed kinds only. Inbound: commands count only from the owner's chat
ID; everything else is ignored and logged. Raising a limit needs a one-time code sent back with CONFIRM.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import secrets as _s
import urllib.parse

from . import db, keys, net
from .util import iso, now, parse_ts

ALLOWED = {"halt", "kill", "limit", "fill_diff", "stale", "auth", "bot_offline", "integrity", "restart", "budget",
           "deploy", "daily_line", "reply", "incident"}
API = "https://api.telegram.org"


def _token():
    return keys.get("TELEGRAM_BOT_TOKEN")


def _chat():
    return keys.get("TELEGRAM_CHAT_ID")


def send(text: str) -> bool:
    text = keys.redact(text)[:3900]
    db.insert("telegram_log", {"direction": "out", "from_owner": 1, "text": text, "ts": iso(now())})
    tok, chat = _token(), _chat()
    if not tok or not chat:
        return False
    try:
        r = net.request("POST", f"{API}/bot{tok}/sendMessage", json_body={"chat_id": chat, "text": text},
                        retry=True)
        return r.status == 200
    except net.AuthError:
        _auth_failure("Telegram")
        return False
    except Exception:
        return False


def alert(kind: str, text: str) -> bool:
    if kind not in ALLOWED:
        raise ValueError(f"alert kind {kind!r} is not an allowed Telegram alert")
    return send(f"[{kind.upper()}] {text}")


def _auth_failure(src: str) -> None:
    from . import killswitch
    killswitch.hard_kill(f"key/auth error: {src}", "ENGINE")


# ------------------------------------------------------------------ inbound commands

def poll() -> list[dict]:
    tok, chat = _token(), _chat()
    if not tok or not chat:
        return []
    off = db.get_state("tg_offset", 0)
    try:
        r = net.request("GET", f"{API}/bot{tok}/getUpdates?" + urllib.parse.urlencode({"offset": off, "timeout": 0}))
    except net.AuthError:
        _auth_failure("Telegram")
        return []
    except Exception:
        return []
    if r.status != 200:
        return []
    out = []
    for u in r.json().get("result", []):
        db.set_state("tg_offset", int(u["update_id"]) + 1)
        m = u.get("message") or {}
        text = (m.get("text") or "").strip()
        from_owner = str((m.get("chat") or {}).get("id")) == str(chat)
        db.insert("telegram_log", {"direction": "in", "from_owner": int(from_owner), "text": text[:500],
                                   "ts": iso(now())})
        if from_owner and text:
            out.append(handle(text))
    return out


def _new_otp(action: str) -> str:
    code = f"{_s.randbelow(1_000_000):06d}"
    db.insert("otps", {"code_hash": hashlib.sha256(code.encode()).hexdigest(), "action": action,
                       "expires_at": iso(now() + dt.timedelta(minutes=10)), "ts": iso(now())})
    return code


def _use_otp(code: str):
    h = hashlib.sha256(code.encode()).hexdigest()
    r = db.one("SELECT * FROM otps WHERE code_hash=? AND id NOT IN (SELECT otp_id FROM otp_uses) "
               "ORDER BY id DESC LIMIT 1", (h,))
    if not r or parse_ts(r["expires_at"]) < now():
        return None
    db.insert("otp_uses", {"otp_id": r["id"], "ts": iso(now())})
    return r["action"]


def handle(text: str) -> dict:
    """Owner command (already verified to come from the owner's chat ID)."""
    from . import halts, killswitch, limits, reports
    parts = text.split()
    cmd = parts[0].upper()
    if cmd == "STOP":
        killswitch.hard_kill("STOP from owner (Telegram)", "OWNER")
        send("STOP received. Desk OFF: own orders cancelled, own positions closed. Send RESUME to restart.")
        return {"cmd": "STOP"}
    if cmd == "RESUME":
        lifted = halts.owner_lift("RESUME")
        from . import paper
        db.set_state("peak_equity", paper.desk_equity())  # owner restarts from today's equity as the new peak
        send(f"RESUME: lifted {len(lifted)} hard halt(s). Peak equity reset to current. Soft halts unchanged.")
        return {"cmd": "RESUME", "lifted": lifted}
    if cmd == "OK":
        lifted = halts.owner_lift("OK")
        if lifted:
            from . import paper
            db.set_state("week_start", {"week": now().strftime("%G-W%V"), "equity": paper.desk_equity()})
        send(f"OK: lifted {len(lifted)} owner-held soft halt(s).")
        return {"cmd": "OK", "lifted": lifted}
    if cmd == "STATUS":
        send(reports.telegram_line())
        return {"cmd": "STATUS"}
    if cmd == "LIMIT" and len(parts) == 3:
        name = parts[1]
        try:
            value = float(parts[2])
        except ValueError:
            send("LIMIT needs a number: LIMIT <name> <value>")
            return {"cmd": "LIMIT", "ok": False}
        res = limits.set_limit(name, value, "OWNER", "Telegram LIMIT")
        if res.get("needs_code"):
            code = _new_otp(f"LIMIT {name} {value}")
            send(f"{name}: {res['old']} -> {res['new']} is {res['direction'].upper()}. "
                 f"To confirm within 10 min reply: CONFIRM {code}")
        elif res.get("ok"):
            send(f"{name}: {res['old']} -> {res['new']} applied ({res['direction']}).")
        else:
            send(f"LIMIT refused: {res.get('error')}")
        return {"cmd": "LIMIT", **res}
    if cmd == "CONFIRM" and len(parts) == 2:
        action = _use_otp(parts[1])
        if not action:
            send("CONFIRM: code unknown, used or expired. Nothing changed.")
            return {"cmd": "CONFIRM", "ok": False}
        _, name, value = action.split()
        res = limits.set_limit(name, float(value), "OWNER", "Telegram LIMIT + one-time code", owner_confirmed=True)
        send(f"CONFIRMED {name}: {res.get('old')} -> {res.get('new')}." if res.get("ok") else f"Refused: {res}")
        return {"cmd": "CONFIRM", **res}
    send("Commands: STOP, RESUME, OK, STATUS, LIMIT <name> <value>, CONFIRM <code>")
    return {"cmd": "unknown"}
