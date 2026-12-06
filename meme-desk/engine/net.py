"""The only door to the network. Refuses any host not listed in data/SOURCES.md (allowed-hosts block),
except the https host of a webhook URL OPS configured. One retry on failure, never more.

Tests swap `TRANSPORT` for a fake; nothing else in the Engine opens sockets.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from .util import code_root


class HostNotAllowed(RuntimeError):
    pass


class AuthError(RuntimeError):
    pass


@dataclass
class Response:
    status: int
    body: bytes

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def allowed_hosts() -> set[str]:
    text = (code_root() / "data" / "SOURCES.md").read_text(encoding="utf-8")
    m = re.search(r"```allowed-hosts\n(.*?)```", text, re.S)
    hosts = {h.strip() for h in m.group(1).splitlines() if h.strip()} if m else set()
    return hosts


def webhook_hosts() -> set[str]:
    from . import keys
    out = set()
    for s in keys.SEATS_WITH_WEBHOOKS:
        u = keys.get(f"WEBHOOK_{s}_URL")
        if u and u.startswith("https://"):
            out.add(urlparse(u).hostname or "")
    return out


def check_url(url: str) -> None:
    p = urlparse(url)
    if p.scheme != "https":
        raise HostNotAllowed(f"https only: {p.scheme}://{p.hostname}")
    host = p.hostname or ""
    if host not in allowed_hosts() and host not in webhook_hosts():
        raise HostNotAllowed(f"host not in data/SOURCES.md: {host}")


AUTH_HEADERS = {"authorization", "apca-api-key-id", "x-api-key"}


def _carries_key(url: str, headers: dict) -> bool:
    """True when the request authenticates with one of our keys (an auth failure there is a key/auth error)."""
    if any(k.lower() in AUTH_HEADERS for k in headers):
        return True
    return "api-key=" in url or "api.telegram.org/bot" in url


def _urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> Response:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Response(r.status, r.read())
    except urllib.error.HTTPError as e:
        return Response(e.code, e.read() if e.fp else b"")


TRANSPORT = _urllib_transport


def request(method: str, url: str, headers: dict | None = None, json_body=None, timeout: float = 15.0,
            retry: bool = True) -> Response:
    check_url(url)
    h = {"User-Agent": "meme-desk/0.1", "Accept": "application/json"}
    h.update(headers or {})
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    attempts = 2 if retry else 1
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            resp = TRANSPORT(method, url, h, body, timeout)
            if resp.status in (401, 403):
                if _carries_key(url, h):
                    raise AuthError(f"auth error {resp.status} from {urlparse(url).hostname}")
                raise RuntimeError(f"HTTP {resp.status} (refused) from {urlparse(url).hostname}")
            if resp.status >= 500 or resp.status == 429:
                last_exc = RuntimeError(f"HTTP {resp.status} from {urlparse(url).hostname}")
                if i + 1 < attempts:
                    time.sleep(1.0)
                    continue
                raise last_exc
            return resp
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_exc = e
            if i + 1 < attempts:
                time.sleep(1.0)
                continue
            raise RuntimeError(f"network error to {urlparse(url).hostname}: {type(e).__name__}") from None
    raise last_exc  # pragma: no cover


def get_json(url: str, headers: dict | None = None, timeout: float = 15.0):
    r = request("GET", url, headers=headers, timeout=timeout)
    if r.status != 200:
        raise RuntimeError(f"HTTP {r.status} from {urlparse(url).hostname}")
    return r.json()
