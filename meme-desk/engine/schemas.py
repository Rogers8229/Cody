"""JSON Schema validation for everything a Bot or an LLM hands the Engine. Invalid input is refused, never repaired."""
from __future__ import annotations

import functools
import json

import jsonschema

from .util import code_root


class SchemaError(ValueError):
    pass


@functools.lru_cache(maxsize=16)
def schema(name: str) -> dict:
    return json.loads((code_root() / "schemas" / f"{name}.json").read_text(encoding="utf-8"))


def validate(name: str, obj) -> None:
    v = jsonschema.Draft202012Validator(schema(name))
    errs = sorted(v.iter_errors(obj), key=lambda e: list(e.path))
    if errs:
        e = errs[0]
        where = "/".join(str(p) for p in e.path) or "(root)"
        raise SchemaError(f"{name}: {where}: {e.message}")
