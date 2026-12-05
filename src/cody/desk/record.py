"""The desk record: one JSON file every stage reads from and writes to.

It holds the repo links, the task queue, each trade idea (recorded once, with
its original sources), every stage's result next to the inputs it received,
and the execution log. Every stage result carries ``mode`` (simulation/live)
and ``test`` so test activity is never mistaken for live activity.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class TradeIdea:
    symbol: str
    exchange: str
    thesis: str
    side: str = "long"
    sources: list[str] = field(default_factory=list)
    submitted_by: str = "operator"

    @property
    def idea_id(self) -> str:
        key = f"{self.exchange}|{self.symbol}|{self.side}|{self.thesis.strip().lower()}"
        return "idea-" + hashlib.sha256(key.encode()).hexdigest()[:10]


@dataclass
class StageResult:
    stage: str
    repo: str
    status: str            # done | stand_in | waiting | failed
    source: str            # which code produced it: repo name or "cody stand-in"
    mode: str = "simulation"
    test: bool = True
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    at: str = field(default_factory=now_iso)

    @property
    def usable(self) -> bool:
        return self.status in ("done", "stand_in")


class DeskRecord:
    def __init__(self, path: str | Path, data: dict | None = None):
        self.path = Path(path)
        self.data: dict[str, Any] = data or {
            "desk": {"created": now_iso(), "repos": []},
            "queue": [], "ideas": {}, "executions": [], "events": [],
        }

    # ---- persistence -------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "DeskRecord":
        p = Path(path)
        if p.exists():
            return cls(p, json.loads(p.read_text()))
        return cls(p)

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, default=str))
        tmp.replace(self.path)
        return self.path

    # ---- writers -----------------------------------------------------
    def set_repos(self, repos: list[dict]) -> None:
        self.data["desk"]["repos"] = repos

    def add_idea(self, idea: TradeIdea) -> str:
        """Record an idea once. Re-submitting it returns the same id."""
        iid = idea.idea_id
        ideas = self.data["ideas"]
        if iid not in ideas:
            ideas[iid] = {"idea": asdict(idea), "recorded": now_iso(),
                          "stages": {}, "review": None}
            self.event(iid, "idea recorded")
        else:
            known = ideas[iid]["idea"]["sources"]
            for s in idea.sources:
                if s not in known:
                    known.append(s)
        return iid

    def put_stage(self, idea_id: str, result: StageResult) -> None:
        self.data["ideas"][idea_id]["stages"][result.stage] = asdict(result)
        self._queue(idea_id, result.stage, result.status)
        self.event(idea_id, f"{result.stage}: {result.status} via {result.source}")

    def put_review(self, idea_id: str, review: dict) -> None:
        self.data["ideas"][idea_id]["review"] = review
        self.event(idea_id, f"review: {review.get('decision')}")

    def add_execution(self, entry: dict) -> None:
        self.data["executions"].append(entry)
        self.event(entry["idea_id"], f"execution: {entry['status']}")

    def event(self, idea_id: str, text: str) -> None:
        self.data["events"].append({"at": now_iso(), "idea_id": idea_id,
                                    "text": text})

    def _queue(self, idea_id: str, stage: str, status: str) -> None:
        for task in self.data["queue"]:
            if task["idea_id"] == idea_id and task["stage"] == stage:
                task.update(status=status, at=now_iso())
                return
        self.data["queue"].append({"idea_id": idea_id, "stage": stage,
                                   "status": status, "at": now_iso()})

    # ---- readers -----------------------------------------------------
    def stage(self, idea_id: str, stage: str) -> dict | None:
        return self.data["ideas"].get(idea_id, {}).get("stages", {}).get(stage)
