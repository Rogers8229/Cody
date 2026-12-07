#!/usr/bin/env python3
"""Mainnet layout probe for the APEX Solana adapter (Python standard library only).

Pump.fun ships program changes ahead of its published IDL, so the adapter's
decoders are checked against live mainnet data rather than trusted documents.
This tool is the reproducible form of that check.

    python3 onchain_probe.py fetch-idls  --out ../../rust/crates/apex-solana/idl
    python3 onchain_probe.py check-layouts --idl ../../rust/crates/apex-solana/idl --txs 60
    python3 onchain_probe.py check-curve-math --idl ../../rust/crates/apex-solana/idl --txs 120

``check-layouts`` exits non-zero when an event the IDL describes no longer decodes,
which is the signal to refresh the IDL and the adapter's hand-written decoders.
Trailing bytes after a successful decode are reported but are not an error: Pump.fun
appends fields to events without updating the IDL, and the adapter ignores them.

Set APEX_PROBE_RPC to use a private RPC endpoint (the public one rate-limits hard).
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib

RPC = os.environ.get("APEX_PROBE_RPC", "https://api.mainnet-beta.solana.com")
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
PUMP_FEES = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
DEFAULT_PUBKEY = "11111111111111111111111111111111"

# --------------------------------------------------------------------------- base58 / PDA
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + body


_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(raw: bytes) -> bool:
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds: list[bytes], program: str) -> str:
    pid = b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + pid + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h)
    raise RuntimeError("no viable bump")


def anchor_disc(namespace: str, name: str) -> bytes:
    return hashlib.sha256(f"{namespace}:{name}".encode()).digest()[:8]


# --------------------------------------------------------------------------- RPC
def rpc(method: str, params: list, retries: int = 8):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for attempt in range(retries):
        time.sleep(0.15)  # stay under public-RPC rate limits
        try:
            req = urllib.request.Request(RPC, body, {"content-type": "application/json"})
            reply = json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as exc:
            if exc.code in (413, 429, 503):
                time.sleep(2 * (attempt + 1))
                continue
            raise
        if "error" in reply:
            if reply["error"].get("code") in (429, -32005):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(reply["error"])
        return reply["result"]
    raise RuntimeError(f"{method}: rate limited after {retries} attempts")


def get_tx(signature: str):
    # Mainnet carries version-1 transactions; omitting this fails with -32015.
    return rpc("getTransaction", [signature, {"maxSupportedTransactionVersion": 1, "encoding": "json"}])


# --------------------------------------------------------------------------- logs
_INVOKE = re.compile(r"^Program (\w+) invoke \[(\d+)\]$")
_EXIT = re.compile(r"^Program (\w+) (success|failed.*)$")


def attribute(logs: list[str]):
    """Yield (program, kind, payload), attributing each line to the program on top
    of the invoke stack. Only the runtime writes invoke/exit lines (program output is
    always prefixed "Program log:"/"Program data:"), so a third-party program cannot
    forge another program's events when lines are attributed this way."""
    stack: list[str] = []
    for line in logs:
        m = _INVOKE.match(line)
        if m:
            stack.append(m.group(1))
            continue
        if _EXIT.match(line):
            if stack:
                stack.pop()
            continue
        top = stack[-1] if stack else None
        if line.startswith("Program log: "):
            yield top, "log", line[13:]
        elif line.startswith("Program data: "):
            yield top, "data", line[14:]
        elif line == "Log truncated":
            yield top, "truncated", None


# --------------------------------------------------------------------------- IDL borsh
class _Reader:
    def __init__(self, buf: bytes):
        self.buf, self.off = buf, 0

    def take(self, n: int) -> bytes:
        if self.off + n > len(self.buf):
            raise EOFError(f"need {n} bytes at offset {self.off} of {len(self.buf)}")
        out = self.buf[self.off:self.off + n]
        self.off += n
        return out


_PRIM = {"bool": ("<?", 1), "u8": ("<B", 1), "i8": ("<b", 1), "u16": ("<H", 2), "i16": ("<h", 2),
         "u32": ("<I", 4), "i32": ("<i", 4), "u64": ("<Q", 8), "i64": ("<q", 8), "f32": ("<f", 4), "f64": ("<d", 8)}


def _decode(idl: dict, ty, r: _Reader):
    if isinstance(ty, str):
        if ty in _PRIM:
            fmt, n = _PRIM[ty]
            return struct.unpack(fmt, r.take(n))[0]
        if ty in ("u128", "i128"):
            return int.from_bytes(r.take(16), "little", signed=ty == "i128")
        if ty == "pubkey":
            return b58encode(r.take(32)) or DEFAULT_PUBKEY
        if ty == "string":
            return r.take(_decode(idl, "u32", r)).decode("utf-8")
        if ty == "bytes":
            return r.take(_decode(idl, "u32", r)).hex()
        raise ValueError(f"unsupported primitive {ty}")
    if "vec" in ty:
        return [_decode(idl, ty["vec"], r) for _ in range(_decode(idl, "u32", r))]
    if "array" in ty:
        inner, n = ty["array"]
        return [_decode(idl, inner, r) for _ in range(n)]
    if "option" in ty:
        return _decode(idl, ty["option"], r) if _decode(idl, "u8", r) else None
    if "defined" in ty:
        name = ty["defined"]["name"] if isinstance(ty["defined"], dict) else ty["defined"]
        spec = next(t for t in idl["types"] if t["name"] == name)["type"]
        if spec["kind"] == "struct":
            fields = spec.get("fields", [])
            if fields and isinstance(fields[0], dict):
                return {f["name"]: _decode(idl, f["type"], r) for f in fields}
            return [_decode(idl, f, r) for f in fields]
        if spec["kind"] == "enum":
            variant = spec["variants"][_decode(idl, "u8", r)]
            if "fields" not in variant:
                return variant["name"]
            fields = variant["fields"]
            if isinstance(fields[0], dict):
                return {variant["name"]: {f["name"]: _decode(idl, f["type"], r) for f in fields}}
            return {variant["name"]: [_decode(idl, f, r) for f in fields]}
    raise ValueError(f"unsupported type {ty}")


def decode_type(idl: dict, name: str, data: bytes, skip_discriminator: bool = True):
    """Decode ``data`` as IDL type ``name``. Returns (value, trailing_byte_count)."""
    r = _Reader(data[8:] if skip_discriminator else data)
    value = _decode(idl, {"defined": {"name": name}}, r)
    return value, len(r.buf) - r.off


# --------------------------------------------------------------------------- commands
def cmd_fetch_idls(args) -> int:
    os.makedirs(args.out, exist_ok=True)
    for name, program in (("pump", PUMP), ("pump_amm", PUMP_AMM), ("pump_fees", PUMP_FEES)):
        base = find_pda([], program)
        idl_address = b58encode(hashlib.sha256(b58decode(base) + b"anchor:idl" + b58decode(program)).digest())
        acc = rpc("getAccountInfo", [idl_address, {"encoding": "base64"}])["value"]
        if not acc:
            print(f"{name}: no on-chain IDL at {idl_address}")
            continue
        raw = base64.b64decode(acc["data"][0])
        size = int.from_bytes(raw[40:44], "little")
        idl = json.loads(zlib.decompress(raw[44:44 + size]))
        path = os.path.join(args.out, f"{name}.json")
        with open(path, "w") as fh:
            json.dump(idl, fh, indent=1)
        print(f"{name}: {len(idl['instructions'])} instructions, {len(idl.get('events', []))} events -> {path}")
    return 0


def _event_maps(idl_dir: str):
    maps = {}
    for name, program in (("pump", PUMP), ("pump_amm", PUMP_AMM)):
        with open(os.path.join(idl_dir, f"{name}.json")) as fh:
            idl = json.load(fh)
        maps[program] = (idl, {bytes(e["discriminator"]): e["name"] for e in idl["events"]})
    return maps


def cmd_check_layouts(args) -> int:
    maps = _event_maps(args.idl)
    failures = 0
    for program, (idl, events) in maps.items():
        counts, tails, unknown = collections.Counter(), collections.Counter(), collections.Counter()
        sigs = [s["signature"] for s in rpc("getSignaturesForAddress", [program, {"limit": 300}]) if not s.get("err")]
        for sig in sigs[: args.txs]:
            tx = get_tx(sig)
            if not tx or tx["meta"]["err"]:
                continue
            for prog, kind, payload in attribute(tx["meta"]["logMessages"] or []):
                if prog != program or kind != "data":
                    continue
                raw = base64.b64decode(payload)
                name = events.get(raw[:8])
                if name is None:
                    unknown[raw[:8].hex()] += 1
                    continue
                try:
                    _, tail = decode_type(idl, name, raw)
                    tails[(name, tail)] += 1
                except Exception as exc:  # noqa: BLE001 - report every decode break
                    failures += 1
                    print(f"  DECODE FAILURE {name} in {sig}: {exc}")
                counts[name] += 1
        print(f"{program}: {dict(counts)}")
        print(f"  trailing bytes beyond IDL: {dict(tails)}")
        if unknown:
            print(f"  discriminators not in the IDL (new events): {dict(unknown)}")
    return 1 if failures else 0


def cmd_check_curve_math(args) -> int:
    maps = _event_maps(args.idl)
    idl, events = maps[PUMP]
    exact = mismatch = fee_ok = fee_bad = 0
    sigs = [s["signature"] for s in rpc("getSignaturesForAddress", [PUMP, {"limit": 500}]) if not s.get("err")]
    for sig in sigs[: args.txs]:
        tx = get_tx(sig)
        if not tx or tx["meta"]["err"]:
            continue
        for prog, kind, payload in attribute(tx["meta"]["logMessages"] or []):
            raw = base64.b64decode(payload) if kind == "data" else b""
            if prog != PUMP or events.get(raw[:8]) != "TradeEvent":
                continue
            ev, _ = decode_type(idl, "TradeEvent", raw)
            if ev["mayhem_mode"] or ev["quote_mint"] != DEFAULT_PUBKEY:
                continue  # non-standard pricing; the adapter does not quote these locally
            sol, tok = ev["sol_amount"], ev["token_amount"]
            if ev["is_buy"]:
                vs, vt = ev["virtual_sol_reserves"] - sol, ev["virtual_token_reserves"] + tok
                cost = (vs * vt) // (vt - tok) + 1 - vs
                expected = sol if ev["ix_name"] in ("buy", "buy_v2", "buy_v3") else sol - 1
                ok = cost == expected
            else:
                vs, vt = ev["virtual_sol_reserves"] + sol, ev["virtual_token_reserves"] - tok
                ok = (tok * vs) // (vt + tok) == sol
            exact += ok
            mismatch += not ok
            fee = -(-sol * ev["fee_basis_points"] // 10_000)
            cfee = -(-sol * ev["creator_fee_basis_points"] // 10_000)
            good = fee == ev["fee"] and cfee == ev["creator_fee"]
            fee_ok += good
            fee_bad += not good
    print(f"curve math exact: {exact}, mismatched: {mismatch}; fee ceil-rounding exact: {fee_ok}, mismatched: {fee_bad}")
    return 1 if (mismatch or fee_bad) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fetch-idls")
    p.add_argument("--out", required=True)
    p = sub.add_parser("check-layouts")
    p.add_argument("--idl", required=True)
    p.add_argument("--txs", type=int, default=60)
    p = sub.add_parser("check-curve-math")
    p.add_argument("--idl", required=True)
    p.add_argument("--txs", type=int, default=120)
    args = parser.parse_args()
    return {"fetch-idls": cmd_fetch_idls, "check-layouts": cmd_check_layouts, "check-curve-math": cmd_check_curve_math}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
