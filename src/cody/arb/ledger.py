"""Append-only ledger of placed positions and their settlement.

Every position is stored as "net profit if outcome X happens" for each
outcome, so arbs and matched bets settle the same way. The file is JSON lines
and is never rewritten: settlement appends a new line.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .matched import HedgeOption, MatchedOption
from .models import Opportunity

VOID = "void"


class LedgerError(ValueError):
    pass


@dataclass
class Position:
    id: str
    kind: str
    event: str
    placed_at: str
    stakes: dict[str, float]           # book -> money put up there
    profit_if: dict[str, float]        # outcome -> net profit
    settled: str | None = None
    realized: float | None = None

    @property
    def locked(self) -> float:
        return min(self.profit_if.values())


@dataclass
class Summary:
    positions: int = 0
    open: int = 0
    realized: float = 0.0
    locked_open: float = 0.0
    staked_by_book: dict[str, float] = field(default_factory=dict)


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    # -- io -----------------------------------------------------------------
    def _lines(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for n, line in enumerate(self.path.read_text().splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise LedgerError(f"{self.path}:{n} is not valid JSON") from exc
        return out

    def _append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def positions(self) -> dict[str, Position]:
        book: dict[str, Position] = {}
        for rec in self._lines():
            if rec["type"] == "open":
                book[rec["id"]] = Position(
                    id=rec["id"], kind=rec["kind"], event=rec["event"],
                    placed_at=rec["placed_at"], stakes=rec["stakes"],
                    profit_if=rec["profit_if"])
            elif rec["type"] == "settle":
                pos = book[rec["id"]]
                pos.settled, pos.realized = rec["outcome"], rec["realized"]
        return book

    # -- writes -------------------------------------------------------------
    def _open(self, kind: str, event: str, stakes: dict[str, float],
              profit_if: dict[str, float]) -> Position:
        pid = f"P{len(self.positions()) + 1:04d}"
        rec = {"type": "open", "id": pid, "kind": kind, "event": event,
               "placed_at": _now(), "stakes": stakes,
               "profit_if": {k: round(v, 2) for k, v in profit_if.items()}}
        self._append(rec)
        return self.positions()[pid]

    def record_arb(self, opp: Opportunity) -> Position:
        stakes: dict[str, float] = defaultdict(float)
        for leg in opp.legs:
            stakes[leg.book] += round(leg.stake, 2)
        profit_if = {leg.outcome: leg.payout - opp.total_stake for leg in opp.legs}
        profit_if.update(opp.extra_outcomes)
        return self._open("arb", f"{opp.event} [{opp.market}]", dict(stakes), profit_if)

    def record_matched(self, opt: MatchedOption) -> Position:
        b = opt.bet
        stakes = {opt.back_book: 0.0 if b.kind.startswith("free") else round(b.back_stake, 2),
                  opt.lay_book: round(b.liability, 2)}
        profit_if = {f"{opt.outcome} wins": b.if_back_wins,
                     f"{opt.outcome} loses": b.if_lay_wins}
        return self._open(b.kind, f"{opt.event} [{opt.outcome}]", stakes, profit_if)

    def record_hedge(self, opt: HedgeOption) -> Position:
        b = opt.bet
        stakes: dict[str, float] = defaultdict(float)
        stakes[opt.back_book] += round(b.amount, 2) if b.kind == "qualifying" else 0.0
        for h in b.hedges:
            stakes[h.book] += round(h.stake, 2)
        return self._open(f"hedge_{b.kind}", f"{opt.event} [{b.back_outcome}]",
                          dict(stakes), dict(b.profit_if))

    def settle(self, pid: str, outcome: str, realized: float | None = None) -> Position:
        pos = self.positions().get(pid)
        if pos is None:
            raise LedgerError(f"no position {pid}")
        if pos.settled is not None:
            raise LedgerError(f"{pid} already settled as {pos.settled!r}")
        if realized is None:
            if outcome == VOID:
                realized = 0.0
            elif outcome in pos.profit_if:
                realized = pos.profit_if[outcome]
            else:
                choices = ", ".join(sorted(pos.profit_if)) + f", {VOID}"
                raise LedgerError(f"unknown outcome {outcome!r}; one of: {choices}")
        self._append({"type": "settle", "id": pid, "outcome": outcome,
                      "realized": round(realized, 2), "settled_at": _now()})
        return self.positions()[pid]

    def summary(self) -> Summary:
        s = Summary()
        tied: dict[str, float] = defaultdict(float)
        for pos in self.positions().values():
            s.positions += 1
            if pos.settled is None:
                s.open += 1
                s.locked_open += pos.locked
                for book, amt in pos.stakes.items():
                    tied[book] += amt
            else:
                s.realized += pos.realized or 0.0
        s.staked_by_book = dict(sorted(tied.items()))
        return s


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
