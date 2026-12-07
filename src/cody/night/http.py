"""A small JSON-over-HTTP client built on the standard library.

Every public API the night desk uses is free and rate limited. This client
spaces requests per host, retries timeouts, 429s and 5xx with backoff, and
turns every failure into one exception type so a feed can report
"unverified" instead of crashing the night.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

USER_AGENT = "cody-night/0.1 (paper trading research)"

# Minimum seconds between two requests to the same host.
DEFAULT_SPACING = {
    "api.dexscreener.com": 0.35,
    "api.geckoterminal.com": 2.2,  # free tier: 30 calls a minute
    "api.rugcheck.xyz": 1.0,
    "api.mainnet-beta.solana.com": 0.3,
}


class FeedError(RuntimeError):
    """A data source could not answer. Callers treat this as 'unverified'."""


class JsonHttp:
    def __init__(self, timeout_s: float = 20.0, retries: int = 3,
                 spacing: Optional[dict[str, float]] = None,
                 default_spacing_s: float = 0.25,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.timeout_s = timeout_s
        self.retries = retries
        self.spacing = dict(DEFAULT_SPACING if spacing is None else spacing)
        self.default_spacing_s = default_spacing_s
        self.sleep = sleep
        self.clock = clock
        self._last: dict[str, float] = {}
        self.calls = 0
        self.failures = 0

    def _wait_turn(self, host: str) -> None:
        gap = self.spacing.get(host, self.default_spacing_s)
        last = self._last.get(host)
        if last is not None:
            wait = last + gap - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last[host] = self.clock()

    def get(self, url: str, params: Optional[dict[str, Any]] = None) -> Any:
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        return self._request(url, None)

    def post(self, url: str, payload: Any) -> Any:
        return self._request(url, json.dumps(payload).encode())

    def _request(self, url: str, body: Optional[bytes]) -> Any:
        host = urllib.parse.urlparse(url).netloc
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if body is not None:
            headers["Content-Type"] = "application/json"
        last_error = "no attempt"
        for attempt in range(self.retries + 1):
            self._wait_turn(host)
            self.calls += 1
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else None
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code == 429 or exc.code >= 500:
                    retry_after = _retry_after_s(exc)
                    self.sleep(retry_after if retry_after is not None
                               else min(30.0, 1.5 * 2 ** attempt))
                    continue
                break  # 4xx other than 429: asking again will not help
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                self.sleep(min(30.0, 1.5 * 2 ** attempt))
            except (ValueError, UnicodeDecodeError) as exc:
                last_error = f"bad JSON: {exc}"
                break
        self.failures += 1
        raise FeedError(f"{host}: {last_error}")


def _retry_after_s(exc: urllib.error.HTTPError) -> Optional[float]:
    try:
        value = exc.headers.get("Retry-After") if exc.headers else None
        return min(60.0, float(value)) if value else None
    except (TypeError, ValueError):
        return None
