"""Read-only Kalshi public API client (standard library only).

Reading prices needs no account. Requests are throttled, 429 and 5xx are
retried with backoff, and paged endpoints are walked with Kalshi's cursor.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"


class KalshiError(RuntimeError):
    pass


class KalshiClient:
    def __init__(self, base_url: str = BASE_URL, min_interval_s: float = 0.12,
                 timeout_s: float = 60.0, max_retries: int = 6):
        self.base_url = base_url.rstrip("/")
        self.min_interval_s = min_interval_s
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._last = 0.0
        self.calls = 0

    def _throttle(self) -> None:
        wait = self._last + self.min_interval_s - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        query = urllib.parse.urlencode(
            {k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        delay = 1.0
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self.calls += 1
            req = urllib.request.Request(
                url, headers={"Accept": "application/json",
                              "User-Agent": "cody-harvester/0.1"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:300]
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(delay)
                    delay = min(delay * 2, 30.0)
                    continue
                raise KalshiError(f"HTTP {e.code} on {path}: {body}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < self.max_retries:
                    time.sleep(delay)
                    delay = min(delay * 2, 30.0)
                    continue
                raise KalshiError(f"network error on {path}: {e}") from e
        raise KalshiError(f"gave up on {path}")

    def paginate(self, path: str, key: str, params: dict[str, Any] | None = None,
                 limit: int = 1000, max_pages: int | None = None) -> Iterator[dict]:
        params = dict(params or {})
        params["limit"] = limit
        cursor = None
        pages = 0
        while True:
            if cursor:
                params["cursor"] = cursor
            data = self.get(path, params)
            for item in data.get(key) or []:
                yield item
            cursor = data.get("cursor")
            pages += 1
            if not cursor or (max_pages and pages >= max_pages):
                return

    # -- convenience wrappers ------------------------------------------------

    def series(self) -> list[dict]:
        return self.get("/series").get("series") or []

    def markets(self, **params) -> Iterator[dict]:
        return self.paginate("/markets", "markets", params)

    def events(self, **params) -> Iterator[dict]:
        return self.paginate("/events", "events", params, limit=200)

    def orderbook(self, ticker: str, depth: int = 10) -> dict:
        return self.get(f"/markets/{ticker}/orderbook", {"depth": depth})

    def candlesticks(self, tickers: list[str], start_ts: int, end_ts: int,
                     period_minutes: int = 60) -> dict[str, list[dict]]:
        """Batch candlesticks. Kalshi caps one call at 10,000 candles in total."""
        data = self.get("/markets/candlesticks", {
            "market_tickers": ",".join(tickers),
            "start_ts": int(start_ts), "end_ts": int(end_ts),
            "period_interval": period_minutes,
        })
        return {m["market_ticker"] if "market_ticker" in m else m.get("ticker"):
                m.get("candlesticks") or [] for m in data.get("markets") or []}
