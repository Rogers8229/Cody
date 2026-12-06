"""Human-readable journal files (runtime, outside git). The database stays the source of truth; these are views
that are only ever appended to."""
from __future__ import annotations

import csv
from pathlib import Path

from .util import runtime_dir

MD_FILES = ["pitches.md", "kills.md", "watchlist.md", "wallets.md", "callers.md", "graveyard.md", "rulebook.md",
            "halts.md"]


def path(name: str) -> Path:
    return runtime_dir("journal") / name


def append_md(name: str, line: str) -> None:
    p = path(name)
    new = not p.exists()
    with p.open("a", encoding="utf-8") as f:
        if new:
            f.write(f"# {name[:-3]}\n\n")
        f.write(line.rstrip("\n") + "\n")


def append_csv(name: str, row: dict) -> None:
    p = path(name)
    new = not p.exists()
    with p.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)
