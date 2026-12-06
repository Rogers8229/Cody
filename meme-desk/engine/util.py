"""Small shared helpers: clock, paths, ids, JSON."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import secrets as _stdsecrets
from pathlib import Path

UTC = dt.timezone.utc

_FAKE_NOW: dt.datetime | None = None


def home() -> Path:
    """Desk root: $DESK_HOME, else the repo folder containing engine/."""
    env = os.environ.get("DESK_HOME")
    return Path(env) if env else Path(__file__).resolve().parent.parent


def code_root() -> Path:
    """Repo root. DESK_CODE_ROOT overrides it (used by the tampered-file simulation on a copy)."""
    env = os.environ.get("DESK_CODE_ROOT")
    return Path(env) if env else Path(__file__).resolve().parent.parent


def runtime_dir(*parts: str) -> Path:
    p = home().joinpath(*parts)
    p.mkdir(parents=True, exist_ok=True)
    return p


def set_now(t: dt.datetime | None) -> None:
    """Freeze the clock (simulations and tests). None = real clock."""
    global _FAKE_NOW
    _FAKE_NOW = t


def now() -> dt.datetime:
    if _FAKE_NOW is not None:
        return _FAKE_NOW
    env = os.environ.get("DESK_FAKE_NOW")
    if env:
        return parse_ts(env)
    return dt.datetime.now(UTC)


def advance(**kw) -> dt.datetime:
    global _FAKE_NOW
    _FAKE_NOW = now() + dt.timedelta(**kw)
    return _FAKE_NOW


def iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> dt.datetime:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(UTC)


def central(t: dt.datetime) -> dt.datetime:
    from zoneinfo import ZoneInfo
    return t.astimezone(ZoneInfo("America/Chicago"))


def new_id(prefix: str) -> str:
    return f"{prefix}-{now().strftime('%Y%m%d%H%M%S')}-{_stdsecrets.token_hex(3)}"


def dumps(o) -> str:
    return json.dumps(o, sort_keys=True, default=str)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def floor_qty(qty: float, price: float) -> float:
    """Round a quantity DOWN to a sane step: whole units under $0.01/unit, else 6 decimals."""
    if qty <= 0 or not math.isfinite(qty):
        return 0.0
    if price < 0.01:
        return float(math.floor(qty))
    return math.floor(qty * 1_000_000) / 1_000_000


def r2(x: float) -> float:
    return round(float(x), 2)
