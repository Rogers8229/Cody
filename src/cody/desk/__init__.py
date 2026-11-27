"""The five-agent desk: Finder -> Auditor -> Judge -> Stager -> Closer."""
from .engine import Desk, DeskResult
from .market import PairMarket
from .rules import DeskRules, RuleBook, RuleError

__all__ = ["Desk", "DeskResult", "PairMarket", "DeskRules", "RuleBook", "RuleError"]
