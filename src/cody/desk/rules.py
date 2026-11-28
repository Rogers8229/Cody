"""The rulebook for the five-agent desk, as numbers instead of prose.

Every line of the prompt that is "a job, a number, or a refusal" becomes a
field here. The desk reads these values and cannot change them. A person can
change them through `RuleBook.amend`, and only one at a time: a second change
on the same UTC day is refused, and every change is logged with its date and
old value. That is the prompt's "one line a day" speed limit, enforced in code.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Optional


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class DeskRules:
    # CAPITAL
    max_spend_usd: float = 100.0          # wallet funding cap, never topped up

    # Rules 1-2 (Finder)
    min_liquidity_usd: float = 20_000.0   # rule 1
    max_age_s: float = 6 * 3600.0         # rule 2

    # Rules 3-4 (Auditor)
    max_top10_pct: float = 0.35           # rule 3
    max_dev_pct: float = 0.05             # rule 4
    require_mint_renounced: bool = True   # rule 4

    # Judge
    judge_min_score: float = 80.0

    # Rules 5-6 (Stager)
    position_pct: float = 0.04            # rule 5, of the CURRENT book
    stop_pct: float = 0.25                # rule 6, set before entry

    # Rule 7 (Closer)
    sell_on_dev_exchange_transfer: bool = True

    # EXITS
    tp1_gain: float = 1.00                # take tp1_frac at +100%
    tp1_frac: float = 0.50
    tp2_gain: float = 2.00                # take tp2_frac at +200%
    tp2_frac: float = 0.25
    trail_pct: float = 0.30               # trail the rest 30% below peak

    # LIMITS
    max_open: int = 6
    max_entries_per_hour: int = 3
    max_slippage: float = 0.03

    # DAILY STOP
    daily_stop_pct: float = 0.10

    # CONFLICTS: "If unsure, skip." True = a check that cannot be read is a
    # kill. False = it is logged as not read and the coin moves on.
    skip_if_unsure: bool = True

    # Not in the prompt: an optional time stop. None = off, as written.
    # Without one, a coin that drifts sideways holds a slot indefinitely.
    max_hold_s: Optional[float] = None

    def validate(self) -> "DeskRules":
        def req(cond: bool, msg: str) -> None:
            if not cond:
                raise RuleError(msg)

        req(self.max_spend_usd > 0, "max_spend_usd must be > 0")
        req(self.min_liquidity_usd >= 0, "min_liquidity_usd must be >= 0")
        req(self.max_age_s > 0, "max_age_s must be > 0")
        req(0 < self.max_top10_pct <= 1, "max_top10_pct must be in (0, 1]")
        req(0 <= self.max_dev_pct <= 1, "max_dev_pct must be in [0, 1]")
        req(0 <= self.judge_min_score <= 100, "judge_min_score must be 0..100")
        req(0 < self.position_pct <= 0.25,
            "position_pct must be in (0, 0.25]: a desk is not one coin")
        req(0 < self.stop_pct < 1, "stop_pct must be in (0, 1)")
        req(self.tp1_gain > 0 and self.tp2_gain > self.tp1_gain,
            "tp2_gain must be above tp1_gain")
        req(0 < self.tp1_frac and 0 <= self.tp2_frac
            and self.tp1_frac + self.tp2_frac < 1,
            "tp fractions must leave a remainder to trail")
        req(0 < self.trail_pct < 1, "trail_pct must be in (0, 1)")
        req(self.max_open >= 1, "max_open must be >= 1")
        req(self.max_entries_per_hour >= 1, "max_entries_per_hour must be >= 1")
        req(0 < self.max_slippage < 1, "max_slippage must be in (0, 1)")
        req(0 < self.daily_stop_pct < 1, "daily_stop_pct must be in (0, 1)")
        req(self.max_hold_s is None or self.max_hold_s > 0,
            "max_hold_s must be None or > 0")
        return self

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeskRules":
        known = {f.name for f in fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise RuleError(f"unknown rule keys: {sorted(unknown)}")
        return cls(**data).validate()

    @classmethod
    def load(cls, path: str | Path) -> "DeskRules":
        import yaml

        raw = yaml.safe_load(Path(path).read_text()) or {}
        return cls.from_dict(raw.get("rules", raw))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuleChange:
    day: str        # UTC date, YYYY-MM-DD or "day N" in a backtest
    key: str
    old: Any
    new: Any

    def line(self) -> str:
        return f"{self.day}  RULE CHANGE  {self.key}: {self.old} -> {self.new}"


@dataclass
class RuleBook:
    """Holds the live rules. The desk reads `rules`; only `amend` writes."""

    rules: DeskRules = field(default_factory=DeskRules)
    changes: list[RuleChange] = field(default_factory=list)

    def amend(self, key: str, value: Any, day: str) -> RuleChange:
        if any(c.day == day for c in self.changes):
            raise RuleError(
                f"one change per day: {day} already changed "
                f"{next(c.key for c in self.changes if c.day == day)}")
        if key not in {f.name for f in fields(DeskRules)}:
            raise RuleError(f"unknown rule: {key}")
        old = getattr(self.rules, key)
        if old == value:
            raise RuleError(f"{key} is already {value}")
        new_rules = replace(self.rules, **{key: value}).validate()
        change = RuleChange(day=day, key=key, old=old, new=value)
        self.rules = new_rules
        self.changes.append(change)
        return change


def parse_amend(text: str) -> tuple[str, Any]:
    """Parse `key=value` from the CLI into a typed (key, value)."""
    if "=" not in text:
        raise RuleError("amend must look like key=value")
    key, raw = (s.strip() for s in text.split("=", 1))
    types = {f.name: f.type for f in fields(DeskRules)}
    if key not in types:
        raise RuleError(f"unknown rule: {key}")
    current = getattr(DeskRules(), key)
    if raw.lower() in ("none", "null", "off"):
        return key, None
    if key == "max_hold_s":
        return key, float(raw)
    if isinstance(current, bool):
        return key, raw.lower() in ("1", "true", "yes", "on")
    if isinstance(current, int) and not isinstance(current, bool):
        return key, int(raw)
    return key, float(raw)
