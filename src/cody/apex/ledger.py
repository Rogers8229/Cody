"""Paper ledger: the $150 bankroll, open positions, and the post-mortem log.

Stored as one JSON file. Nothing here signs or sends a transaction.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .judge import PaperPosition


@dataclass
class Ledger:
    start_usd: float
    cash: float
    positions: list[PaperPosition] = field(default_factory=list)
    lessons: list[dict[str, Any]] = field(default_factory=list)
    path: Optional[Path] = None

    @classmethod
    def load(cls, path: str | Path, start_usd: float) -> "Ledger":
        p = Path(path)
        if not p.exists():
            return cls(start_usd, start_usd, path=p)
        d = json.loads(p.read_text())
        return cls(d["start_usd"], d["cash"],
                   [PaperPosition.from_dict(x) for x in d.get("positions", [])],
                   d.get("lessons", []), p)

    def save(self) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "start_usd": self.start_usd, "cash": round(self.cash, 6),
            "positions": [x.to_dict() for x in self.positions],
            "lessons": self.lessons}, indent=2))

    @property
    def open_positions(self) -> list[PaperPosition]:
        return [p for p in self.positions if not p.closed]

    def balance(self, marks: dict[str, float] | None = None) -> float:
        """Cash plus open positions marked at the given prices (entry if none)."""
        marks = marks or {}
        return self.cash + sum(p.mark_value(marks.get(p.id, p.entry_price))
                               for p in self.open_positions)

    def open(self, symbol: str, chain: str, address: str, price: float, size_usd: float,
             gas_usd: float, impact: float, tier: str, rug_risk: float,
             win_probability: float, now: Optional[float] = None) -> PaperPosition:
        if size_usd > self.cash:
            raise ValueError("not enough paper cash")
        fill = price * (1 + impact)                # pay the expected impact
        qty = max(size_usd - gas_usd, 0.0) / fill
        now = time.time() if now is None else now
        pos = PaperPosition(id=uuid.uuid4().hex[:8], symbol=symbol, chain=chain,
                            address=address, entry_price=fill, entry_ts=now,
                            cost_usd=size_usd, qty=qty, remaining_qty=qty,
                            peak_price=fill, tier=tier, entry_rug_risk=rug_risk,
                            entry_win_probability=win_probability)
        self.cash -= size_usd
        self.positions.append(pos)
        return pos

    def book_proceeds(self, usd: float) -> None:
        self.cash += usd

    def post_mortem(self, pos: PaperPosition, context: dict[str, Any]) -> dict[str, Any]:
        """Failure analysis after a stop. Recorded, not auto-applied: changing
        thresholds after each loss on a handful of trades is curve fitting."""
        lesson = {"position": pos.id, "symbol": pos.symbol, "rule": pos.close_reason,
                  "pnl_usd": round(pos.proceeds_usd - pos.cost_usd, 2),
                  "entry_rug_risk": pos.entry_rug_risk,
                  "entry_win_probability": pos.entry_win_probability, **context}
        self.lessons.append(lesson)
        return lesson
