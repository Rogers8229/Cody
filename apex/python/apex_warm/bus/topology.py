"""Subject rules and the shared stream topology (mirror of ``apex_bus::{subject, topology}``)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

#: ``apex/configs/bus/topology.toml`` relative to this file in a source checkout.
DEFAULT_TOPOLOGY_PATH = Path(__file__).resolve().parents[3] / "configs" / "bus" / "topology.toml"


class SubjectError(ValueError):
    pass


def _check(subject: str, allow_wildcards: bool) -> None:
    if not subject:
        raise SubjectError("empty subject")
    if len(subject) > 255:
        raise SubjectError("subject longer than 255 bytes")
    tokens = subject.split(".")
    for i, t in enumerate(tokens):
        if not t:
            raise SubjectError(f"{subject!r}: empty token")
        if any(c.isspace() or ord(c) < 32 for c in t):
            raise SubjectError(f"{subject!r}: whitespace or control character")
        wildcard = t in ("*", ">")
        if not wildcard and ("*" in t or ">" in t):
            raise SubjectError(f"{subject!r}: wildcard inside a token")
        if wildcard and not allow_wildcards:
            raise SubjectError(f"{subject!r}: wildcards are not allowed when publishing")
        if t == ">" and i != len(tokens) - 1:
            raise SubjectError(f"{subject!r}: '>' must be the last token")


def validate_publish(subject: str) -> None:
    _check(subject, False)


def validate_filter(subject: str) -> None:
    _check(subject, True)


def matches(filter_: str, subject: str) -> bool:
    f, s = filter_.split("."), subject.split(".")
    for i, tok in enumerate(f):
        if tok == ">":
            return len(s) > i
        if i >= len(s) or (tok != "*" and tok != s[i]):
            return False
    return len(f) == len(s)


def overlaps(a: str, b: str) -> bool:
    x, y = a.split("."), b.split(".")
    for i in range(max(len(x), len(y))):
        p = x[i] if i < len(x) else None
        q = y[i] if i < len(y) else None
        if p is None or q is None:
            return p is None and q is None
        if p == ">" or q == ">":
            return True
        if p != "*" and q != "*" and p != q:
            return False
    return True


@dataclass(frozen=True)
class StreamSpec:
    name: str
    subjects: tuple[str, ...]
    max_age_secs: int = 0
    duplicate_window_secs: int = 0
    storage: str = "file"
    max_bytes: int = -1
    max_msgs_per_subject: int = -1
    replicas: int = 1


@dataclass(frozen=True)
class Topology:
    streams: tuple[StreamSpec, ...] = field(default_factory=tuple)

    @classmethod
    def parse(cls, text: str) -> "Topology":
        raw = tomllib.loads(text)
        streams = tuple(StreamSpec(**{**s, "subjects": tuple(s["subjects"])}) for s in raw.get("streams", []))
        t = cls(streams)
        t.validate()
        return t

    @classmethod
    def load(cls, path: str | Path = DEFAULT_TOPOLOGY_PATH) -> "Topology":
        return cls.parse(Path(path).read_text())

    def validate(self) -> None:
        names = set()
        for s in self.streams:
            if not s.name or not all(c.isalnum() or c in "_-" for c in s.name):
                raise ValueError(f"invalid stream name {s.name!r}")
            if s.name in names:
                raise ValueError(f"duplicate stream {s.name}")
            names.add(s.name)
            if not s.subjects:
                raise ValueError(f"stream {s.name} captures no subjects")
            for p in s.subjects:
                validate_filter(p)
            if s.max_age_secs > 0 and s.duplicate_window_secs > s.max_age_secs:
                raise ValueError(f"stream {s.name}: duplicate window exceeds max age")
        for i, a in enumerate(self.streams):
            for b in self.streams[i + 1:]:
                for pa in a.subjects:
                    for pb in b.subjects:
                        if overlaps(pa, pb):
                            raise ValueError(f"streams {a.name} ({pa}) and {b.name} ({pb}) overlap")

    def stream(self, name: str) -> StreamSpec | None:
        return next((s for s in self.streams if s.name == name), None)

    def stream_for(self, subject: str) -> StreamSpec | None:
        return next((s for s in self.streams if any(matches(p, subject) for p in s.subjects)), None)

    def namespaced(self, prefix: str) -> "Topology":
        tag = "".join(c.upper() if c.isalnum() else "_" for c in prefix)
        return Topology(tuple(replace(s, name=f"{tag}_{s.name}", subjects=tuple(f"{prefix}.{p}" for p in s.subjects)) for s in self.streams))
