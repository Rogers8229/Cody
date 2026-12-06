"""Load config/desk.yaml. These are FIRST-START DEFAULTS only.

Risk limits are copied into the database on first start (engine.limits) and read from there afterwards.
Editing desk.yaml after first start does not change any limit.
"""
from __future__ import annotations

import functools
from pathlib import Path

import yaml

from .util import code_root


@functools.lru_cache(maxsize=4)
def _load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def cfg(path: str | None = None) -> dict:
    p = path or str(Path(code_root(), "config", "desk.yaml"))
    return _load(p)


def lane_cfg(lane: str) -> dict:
    return cfg()["lanes"][lane]
