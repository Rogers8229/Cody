"""A small, dependency-free Solana reader for the paper desk.

Only what the Auditor and the Closer need: base58, program-derived addresses,
an on-curve test (a PDA is off the ed25519 curve, so an off-curve owner is a
program vault, never a person), and a JSON-RPC client with rate limiting and
retries. Read-only: nothing here signs or sends a transaction.
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
BURN = "1nc1nerator11111111111111111111111111111111"

# ---------------------------------------------------------------------------
# base58
# ---------------------------------------------------------------------------
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_IDX = {c: i for i, c in enumerate(_B58)}


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + _B58_IDX[c]
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    pad = len(b) - len(b.lstrip(b"\x00"))
    return "1" * pad + out


# ---------------------------------------------------------------------------
# ed25519 on-curve test and PDAs
# ---------------------------------------------------------------------------
_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def is_on_curve(key: bytes) -> bool:
    """True if `key` decodes to a point on ed25519 (a normal wallet key)."""
    if len(key) != 32:
        return False
    y = int.from_bytes(key, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    y2 = y * y % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return True
    return pow(x2, (_P - 1) // 2, _P) == 1   # Euler's criterion: has a sqrt


def find_program_address(seeds: list[bytes], program_id: str) -> tuple[str, int]:
    prog = b58decode(program_id)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + prog
                           + b"ProgramDerivedAddress").digest()
        if not is_on_curve(h):
            return b58encode(h), bump
    raise ValueError("no PDA found")


def bonding_curve_address(mint: str) -> str:
    return find_program_address([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM)[0]


def is_wallet(address: str) -> bool:
    """A person's wallet is on the curve; a program vault (PDA) is not."""
    try:
        return is_on_curve(b58decode(address))
    except (KeyError, ValueError):
        return False


# ---------------------------------------------------------------------------
# JSON-RPC
# ---------------------------------------------------------------------------
class RpcError(RuntimeError):
    pass


@dataclass
class SolanaRPC:
    url: str = PUBLIC_RPC
    min_interval_s: float = 0.25    # the public node allows ~40 req/10 s per IP
    timeout_s: float = 20.0
    retries: int = 4
    calls: int = field(default=0, init=False)
    _last: float = field(default=0.0, init=False)

    def call(self, method: str, params: list | None = None) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                           "params": params or []}).encode()
        delay = 1.0
        for attempt in range(self.retries + 1):
            wait = self._last + self.min_interval_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            req = urllib.request.Request(
                self.url, data=body, headers={"content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                    data = json.loads(r.read())
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise RpcError(f"{method}: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise RpcError(f"{method}: {exc}") from exc
            if "error" in data:
                raise RpcError(f"{method}: {data['error']}")
            return data["result"]
        raise RpcError(f"{method}: retries exhausted")

    # -- reads the desk uses ------------------------------------------------
    def token_supply(self, mint: str) -> float:
        v = self.call("getTokenSupply", [mint])["value"]
        return float(v["uiAmountString"])

    def mint_info(self, mint: str) -> dict:
        v = self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])["value"]
        if not v:
            raise RpcError(f"mint {mint} not found")
        return v["data"]["parsed"]["info"]

    def largest_accounts(self, mint: str) -> list[dict]:
        """Top 20 token accounts: [{address, amount}] (ui amounts)."""
        v = self.call("getTokenLargestAccounts", [mint])["value"]
        return [{"address": a["address"], "amount": float(a["uiAmountString"])}
                for a in v]

    def owners(self, token_accounts: list[str]) -> dict[str, str]:
        """token account -> owner wallet (or vault PDA)."""
        out: dict[str, str] = {}
        for i in range(0, len(token_accounts), 100):
            chunk = token_accounts[i:i + 100]
            vals = self.call("getMultipleAccounts",
                             [chunk, {"encoding": "jsonParsed"}])["value"]
            for addr, v in zip(chunk, vals):
                try:
                    out[addr] = v["data"]["parsed"]["info"]["owner"]
                except (TypeError, KeyError):
                    pass
        return out

    def account_data(self, address: str) -> Optional[bytes]:
        import base64

        v = self.call("getAccountInfo", [address, {"encoding": "base64"}])["value"]
        if not v:
            return None
        return base64.b64decode(v["data"][0])

    def balance_of(self, owner: str, mint: str) -> float:
        v = self.call("getTokenAccountsByOwner",
                      [owner, {"mint": mint}, {"encoding": "jsonParsed"}])["value"]
        return sum(float(a["account"]["data"]["parsed"]["info"]["tokenAmount"]
                         ["uiAmountString"]) for a in v)

    def first_tx(self, address: str) -> Optional[dict]:
        """The oldest transaction touching `address` within the last 1,000.
        A token account is created for one mint, so for a young token this is
        the transaction that created it: who paid for it, in which slot."""
        sigs = self.call("getSignaturesForAddress", [address, {"limit": 1000}])
        if not sigs:
            return None
        oldest = sigs[-1]
        tx = self.call("getTransaction", [oldest["signature"], {
            "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
        if not tx:
            return None
        keys = tx["transaction"]["message"]["accountKeys"]
        payer = keys[0]["pubkey"] if isinstance(keys[0], dict) else keys[0]
        return {"signature": oldest["signature"], "slot": oldest["slot"],
                "fee_payer": payer, "complete": len(sigs) < 1000}


def pump_creator(rpc: SolanaRPC, mint: str) -> Optional[str]:
    """The creator a pump.fun bonding curve records, or None.

    Layout: 8-byte discriminator, five u64 reserves/supply fields, a `complete`
    flag, then the 32-byte creator key (offset 49)."""
    data = rpc.account_data(bonding_curve_address(mint))
    if not data or len(data) < 81:
        return None
    key = data[49:81]
    if key == b"\x00" * 32:
        return None
    return b58encode(key)
