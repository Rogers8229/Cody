"""Read paper-grade keys: environment first (Grok Bot secure secret card, if it exposes them), then .env (mode 600).

Values are never logged, printed or returned by any desk command. `redact()` scrubs them from any text.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from .util import home

KEY_NAMES = [
    "ALPACA_PAPER_KEY_ID", "ALPACA_PAPER_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "HELIUS_API_KEY", "JUPITER_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY",
]
SEATS_WITH_WEBHOOKS = ["HOUND", "PARANOID", "INSPECTOR", "JUDGE", "EXIT", "RISK", "COACH", "OPS", "AUDITOR"]


class KeyFileError(RuntimeError):
    pass


def env_path() -> Path:
    return home() / ".env"


def _read_env_file() -> dict[str, str]:
    p = env_path()
    if not p.exists():
        return {}
    mode = stat.S_IMODE(p.stat().st_mode)
    if mode & 0o077:
        raise KeyFileError(f".env permissions are {oct(mode)}; must be 600 (run: chmod 600 {p})")
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            out[k.strip()] = v
    return out


def get(name: str) -> str | None:
    v = os.environ.get(name)
    if v:
        return v
    return _read_env_file().get(name)


def present() -> dict[str, bool]:
    names = KEY_NAMES + [f"WEBHOOK_{s}_{x}" for s in SEATS_WITH_WEBHOOKS for x in ("URL", "KEY")]
    return {n: bool(get(n)) for n in names}


def all_values() -> list[str]:
    vals = []
    try:
        file_vals = _read_env_file()
    except KeyFileError:
        file_vals = {}
    for n in KEY_NAMES + [f"WEBHOOK_{s}_KEY" for s in SEATS_WITH_WEBHOOKS]:
        v = os.environ.get(n) or file_vals.get(n)
        if v and len(v) >= 6:
            vals.append(v)
    return vals


def redact(text: str) -> str:
    for v in all_values():
        text = text.replace(v, "[REDACTED]")
    return text
