"""Live market-data adapters for ``cody scan``. Standard library only.

Every network call the scanner makes goes through one ``HttpClient``. That puts
rate limits, retries and the "this host is down" decision in one place, and it
lets the tests swap in recorded responses so the suite never touches the
network.

Nothing in this module decides anything. Adapters fetch and return plain JSON;
``cody.live.scan`` turns that into a ``TokenSnapshot`` and runs Cody's gates.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote, urlparse

USER_AGENT = "cody-scan/0.1"
WSOL_MINT = "So11111111111111111111111111111111111111112"

DEXSCREENER = "https://api.dexscreener.com"
GECKOTERMINAL = "https://api.geckoterminal.com/api/v2"
RUGCHECK = "https://api.rugcheck.xyz/v1"

JUPITER_CATEGORIES = ("toptrending", "toptraded", "toporganicscore")
JUPITER_INTERVALS = ("1h", "6h", "24h")
GECKO_TRENDING_DURATIONS = ("1h", "6h", "24h")

# Seconds between calls to one host, kept under each service's public limit.
HOST_MIN_INTERVAL_S = {
    "api.geckoterminal.com": 2.1,  # 30 calls a minute on the public tier
    "api.rugcheck.xyz": 1.0,
    "lite-api.jup.ag": 1.0,
    "api.jup.ag": 1.0,
    "api.dexscreener.com": 0.25,
}
DEFAULT_MIN_INTERVAL_S = 0.2
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class FetchError(RuntimeError):
    """A source could not be read. The scanner fails closed on this."""


@dataclass
class HttpClient:
    """JSON over HTTPS with per-host spacing, retries and a host breaker.

    A host that fails ``host_failure_limit`` requests in a row (each after its
    retries) is marked down for the rest of the run, so one dead API cannot
    stall a scan for minutes.
    """

    timeout_s: float = 20.0
    retries: int = 3
    backoff_s: float = 2.0
    host_failure_limit: int = 3
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    _last_call: dict[str, float] = field(default_factory=dict)
    _failures: dict[str, int] = field(default_factory=dict)

    def get_json(self, url: str) -> Any:
        return self._request(url, None)

    def post_json(self, url: str, payload: Any) -> Any:
        return self._request(url, json.dumps(payload).encode())

    # -- internals ---------------------------------------------------------
    def _throttle(self, host: str) -> None:
        gap = HOST_MIN_INTERVAL_S.get(host, DEFAULT_MIN_INTERVAL_S)
        last = self._last_call.get(host)
        if last is not None:
            wait = last + gap - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last_call[host] = self.clock()

    def _request(self, url: str, body: bytes | None) -> Any:
        host = urlparse(url).netloc
        if self._failures.get(host, 0) >= self.host_failure_limit:
            raise FetchError(f"{host}: marked down after "
                             f"{self.host_failure_limit} failed requests")
        error = "no attempt made"
        for attempt in range(self.retries + 1):
            self._throttle(host)
            try:
                data = self._send(url, body)
                self._failures[host] = 0
                return data
            except urllib.error.HTTPError as exc:
                error = f"HTTP {exc.code}"
                if exc.code not in RETRY_STATUS:
                    break  # a 400 or 404 will not improve on retry
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    ValueError) as exc:  # ValueError covers bad JSON
                error = f"{type(exc).__name__}: {exc}"
            if attempt < self.retries:
                self.sleep(self.backoff_s * (2 ** attempt))
        self._failures[host] = self._failures.get(host, 0) + 1
        raise FetchError(f"{host}: {error}")

    def _send(self, url: str, body: bytes | None) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))


def chunks(items: Iterable[str], size: int) -> Iterator[list[str]]:
    batch: list[str] = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def _as_list(data: Any) -> list:
    return data if isinstance(data, list) else []


# ---------------------------------------------------------------------------
# Jupiter (Solana): discovery lists, token stats, and swap quotes
# ---------------------------------------------------------------------------
def jupiter_top(client: HttpClient, base: str, category: str, interval: str,
                limit: int = 100) -> list[dict]:
    return _as_list(client.get_json(
        f"{base}/tokens/v2/{category}/{interval}?limit={limit}"))


def jupiter_search(client: HttpClient, base: str, mints: list[str]) -> list[dict]:
    """Token records (organic-volume stats, holder count) for up to 100 mints a call."""
    out: list[dict] = []
    for batch in chunks(mints, 100):
        out.extend(_as_list(client.get_json(
            f"{base}/tokens/v2/search?query={quote(','.join(batch))}")))
    return out


def jupiter_quote(client: HttpClient, base: str, input_mint: str,
                  output_mint: str, amount: int,
                  slippage_bps: int = 500) -> dict:
    data = client.get_json(
        f"{base}/swap/v1/quote?inputMint={input_mint}&outputMint={output_mint}"
        f"&amount={amount}&slippageBps={slippage_bps}")
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# GeckoTerminal and DexScreener
# ---------------------------------------------------------------------------
def geckoterminal_trending(client: HttpClient, network: str,
                           duration: str) -> list[dict]:
    data = client.get_json(
        f"{GECKOTERMINAL}/networks/{network}/trending_pools?duration={duration}")
    return _as_list((data or {}).get("data"))


def dexscreener_boosts(client: HttpClient) -> list[dict]:
    """Tokens with paid DexScreener boosts: promotion, not proof of demand."""
    return _as_list(client.get_json(f"{DEXSCREENER}/token-boosts/top/v1"))


def dexscreener_pairs(client: HttpClient, chain: str,
                      addresses: list[str]) -> list[dict]:
    out: list[dict] = []
    for batch in chunks(addresses, 30):
        out.extend(_as_list(client.get_json(
            f"{DEXSCREENER}/tokens/v1/{chain}/{','.join(batch)}")))
    return out


# ---------------------------------------------------------------------------
# Rugcheck and Solana RPC
# ---------------------------------------------------------------------------
def rugcheck_report(client: HttpClient, mint: str) -> dict:
    data = client.get_json(f"{RUGCHECK}/tokens/{mint}/report")
    if not isinstance(data, dict):
        raise FetchError(f"rugcheck: unexpected payload for {mint}")
    return data


def solana_mint_accounts(client: HttpClient, rpc_url: str,
                         mints: list[str]) -> dict[str, Any]:
    """Raw ``getMultipleAccounts`` values (jsonParsed), keyed by mint."""
    out: dict[str, Any] = {}
    for batch in chunks(mints, 100):
        data = client.post_json(rpc_url, {
            "jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
            "params": [batch, {"encoding": "jsonParsed"}]})
        if not isinstance(data, dict) or "result" not in data:
            raise FetchError(f"solana rpc: {(data or {}).get('error')}")
        for mint, value in zip(batch, data["result"].get("value") or []):
            out[mint] = value
    return out
