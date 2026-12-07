"""Just enough Solana key math to find a pump.fun coin's bonding curve.

A busy coin has tens of thousands of transactions, and the public RPC lists
them newest first, 1,000 at a time, so block 0 is out of reach. But every
pump.fun coin starts on a bonding curve whose address is derived from the
coin's address, and once the coin graduates that account goes quiet. Its
short history starts at the same creation block.

Pure Python, standard library only: base58, and the "is this 32-byte value a
point on the ed25519 curve" test that program-derived addresses must fail.
"""
from __future__ import annotations

import hashlib
from typing import Optional

PUMP_FUN_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58.index(ch)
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


def on_curve(b32: bytes) -> bool:
    """True if the bytes decode to an ed25519 point (RFC 8032 decoding)."""
    y = int.from_bytes(b32, "little") & ((1 << 255) - 1)
    y2 = y * y % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


def find_program_address(seeds: list[bytes], program_id: str) -> tuple[str, int]:
    program = b58decode(program_id)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + program +
                           b"ProgramDerivedAddress").digest()
        if not on_curve(h):
            return b58encode(h), bump
    raise ValueError("no program address found")


def pump_bonding_curve(mint: str) -> Optional[str]:
    """The pump.fun bonding curve account for a coin, or None if the address
    is not a valid key."""
    try:
        raw = b58decode(mint)
    except ValueError:
        return None
    if len(raw) != 32:
        return None
    return find_program_address([b"bonding-curve", raw], PUMP_FUN_PROGRAM)[0]
