"""Body codec and header names (mirror of ``apex_bus::codec``)."""

from __future__ import annotations

import json
from typing import Any

import msgpack

HDR_MSG_ID = "Nats-Msg-Id"
HDR_CONTENT_TYPE = "content-type"
HDR_TRACEPARENT = "traceparent"
HDR_KIND = "apex-kind"
HDR_PRODUCED_NS = "apex-produced-ns"
HDR_DLQ_REASON = "apex-dlq-reason"
HDR_DLQ_SUBJECT = "apex-dlq-subject"

MSGPACK = "application/msgpack"
JSON = "application/json"


class DecodeError(ValueError):
    pass


def encode(obj: Any, content_type: str = MSGPACK) -> bytes:
    if content_type == MSGPACK:
        return msgpack.packb(obj, use_bin_type=True)
    if content_type == JSON:
        return json.dumps(obj, separators=(",", ":")).encode()
    raise ValueError(f"unsupported content type {content_type}")


def sniff(body: bytes) -> str | None:
    if not body:
        return None
    b = body[0]
    if b == ord("{") or chr(b).isspace():
        return JSON
    if 0x80 <= b <= 0x8F or b in (0xDE, 0xDF):
        return MSGPACK
    return None


def header(headers: dict[str, str] | list[tuple[str, str]] | None, name: str) -> str | None:
    if not headers:
        return None
    items = headers.items() if isinstance(headers, dict) else headers
    lname = name.lower()
    for k, v in items:
        if k.lower() == lname:
            return v
    return None


def decode(body: bytes, headers=None) -> Any:
    ct = header(headers, HDR_CONTENT_TYPE) or sniff(body)
    try:
        if ct in (MSGPACK, "application/x-msgpack"):
            return msgpack.unpackb(body, raw=False, strict_map_key=False)
        if ct == JSON:
            return json.loads(body)
    except Exception as exc:  # noqa: BLE001 - any decoder failure means a poison message
        raise DecodeError(str(exc)) from exc
    raise DecodeError(f"unknown content type {ct!r}")
