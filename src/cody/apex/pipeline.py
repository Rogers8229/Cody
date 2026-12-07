"""Run the six-agent pipeline on one token and produce the decision matrix.

Actions:
  BUY     every gate passed, a tier matched, the reserve is intact
  PASS    nothing is wrong with the token, but the setup is not good enough
  REJECT  a forensic or market-cap gate failed
  ABORT   the trade was approved but costs more than 5% to enter
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .agents import (AgentReport, ExecutionPlan, forensicist, oracle, plan_execution,
                     quant, scout, slippage_for_pool, volume_velocity_pct)
from .bankroll import Sizing, size_position
from .config import ApexConfig
from .intel import TokenIntel


@dataclass
class Decision:
    action: str
    reasons: list[str]
    reports: dict[str, AgentReport]
    sizing: Sizing
    plan: Optional[ExecutionPlan]
    rug_risk: float
    win_probability: Optional[float]
    balance: float
    cash: float
    intel: TokenIntel
    exits: dict[str, float]


def exit_levels(entry: float, cfg: ApexConfig) -> dict[str, float]:
    j = cfg.judge
    return {
        "stop_loss": entry * (1 - j.stop_loss_pct),
        "tp1": entry * (1 + j.tp1_gain),
        "tp2": entry * (1 + j.tp2_gain),
        "tp3": entry * (1 + j.tp3_gain),
        "trailing_arms_at": entry * (1 + j.trailing_arm_gain),
        "trailing_stop": j.trailing_stop_pct,
    }


def analyze(intel: TokenIntel, cfg: ApexConfig, balance: Optional[float] = None,
            cash: Optional[float] = None) -> Decision:
    balance = cfg.bankroll.start_usd if balance is None else balance
    cash = balance if cash is None else cash
    reports = {
        "scout": scout(intel, cfg),
        "forensicist": forensicist(intel, cfg),
        "oracle": oracle(intel, cfg),
        "quant": quant(intel, cfg),
    }
    rug = reports["forensicist"].metrics["rug_risk"]
    wp = reports["quant"].metrics["win_probability"]
    sizing = size_position(wp, rug, balance, cash, cfg.bankroll)
    reasons: list[str] = []
    plan: Optional[ExecutionPlan] = None

    hard = reports["scout"].rejects + reports["forensicist"].rejects
    if hard:
        action, reasons = "REJECT", hard
    else:
        if cfg.scout.require_trigger and not reports["scout"].triggered:
            reasons.append("Scout trigger not fired: no volume/buyer surge")
        if cfg.oracle.require_trigger and not reports["oracle"].triggered:
            reasons.append("Oracle trigger not fired")
        if sizing.tier is None:
            reasons.append(sizing.reason)
        if reasons:
            action = "PASS"
        else:
            plan = plan_execution(sizing.size_usd, intel.liquidity_usd, cfg.executor)
            if plan.abort:
                action, reasons = "ABORT", [plan.reason]
            else:
                action, reasons = "BUY", [sizing.reason, plan.reason]
    if plan is None and sizing.size_usd > 0:
        plan = plan_execution(sizing.size_usd, intel.liquidity_usd, cfg.executor)
    return Decision(action, reasons, reports, sizing, plan, rug, wp, balance, cash,
                    intel, exit_levels(intel.price_usd, cfg))


# ---------------------------------------------------------------------------
# Output: the JSON decision matrix and the human-readable memo
# ---------------------------------------------------------------------------
def decision_matrix(d: Decision, cfg: ApexConfig) -> dict[str, Any]:
    i = d.intel
    size = d.sizing.size_usd if d.action == "BUY" else 0.0
    slip = d.plan.slippage_tolerance if d.plan else slippage_for_pool(
        i.liquidity_usd, cfg.executor)
    return {
        "token_symbol": i.symbol,
        "chain": "SOL" if i.chain == "solana" else i.chain.upper(),
        "contract_address": i.address,
        "timestamp": i.timestamp,
        "mode": "PAPER",
        "bankroll_status": {
            "current_balance": round(d.balance, 2),
            "available_cash": round(d.cash - size, 2),
            "position_size": round(size, 2),
            "reserve": d.sizing.reserve_usd,
            "regime": d.sizing.mode,
        },
        "scores": {
            "rug_risk": d.rug_risk,
            "win_probability": d.win_probability,
            "narrative_strength": i.narrative_alignment,
            "volume_velocity": _round(volume_velocity_pct(i)),
        },
        "forensics": {
            "honeypot": i.honeypot,
            "lp_locked": None if i.lp_locked_pct is None
            else i.lp_locked_pct >= cfg.forensics.min_lp_locked_pct,
            "lp_locked_pct": _round(i.lp_locked_pct, 3),
            "mint_frozen": i.mint_frozen,
            "owner_controls": i.owner_controls,
            "sell_tax": i.sell_tax,
            "top_10_holder_pct": _round(None if i.top10_holder_pct is None
                                        else i.top10_holder_pct * 100),
            "insider_clustering": i.insider_clustering,
            "dev_wallet_history": {True: "rugged", False: "clean",
                                   None: "unknown"}[i.dev_rugged_before],
        },
        "sentiment": {
            "x_mentions_1h": i.x_mentions_1h,
            "top_influencers": i.top_influencers,
            "narrative": i.narrative,
        },
        "action": d.action,
        "tier": d.sizing.tier if d.action == "BUY" else None,
        "position_size_pct": round(100 * size / d.balance, 1) if d.balance else 0,
        "entry_price": i.price_usd,
        "slippage_tolerance": slip,
        "execution": None if d.plan is None else {
            "expected_entry_cost_pct": round(d.plan.entry_cost_pct * 100, 2),
            "twap_slices": d.plan.twap_slices,
            "entry_order": "market",
            "exit_orders": "limit",
        },
        "exit_strategy": {k: (_sig(v) if k != "trailing_stop" else v)
                          for k, v in d.exits.items()},
        "rationale": "; ".join(d.reasons),
        "data_gaps": i.data_gaps,
        "sources": i.sources,
    }


def _round(v: Optional[float], n: int = 1) -> Optional[float]:
    return None if v is None else round(v, n)


def _sig(v: float) -> float:
    return float(f"{v:.6g}")


def trade_memo(d: Decision, cfg: ApexConfig) -> str:
    i = d.intel
    out = [f"## APEX-MICRO memo: ${i.symbol} on {i.chain} (PAPER)",
           f"`{i.address}` · price ${i.price_usd:.6g} · liquidity "
           f"${i.liquidity_usd:,.0f} · {i.timestamp}", ""]
    for key in ("scout", "forensicist", "oracle", "quant"):
        r = d.reports[key]
        out.append(f"**[{r.name}]**")
        out += [f"- {line}" for line in r.lines]
        out.append("")
    out.append("**[EXECUTOR]**")
    if d.plan:
        out.append(f"- Slippage tolerance {d.plan.slippage_tolerance:.0%}; "
                   f"{d.plan.reason}; TWAP slices: {d.plan.twap_slices}.")
    else:
        out.append(f"- Not sized. Slippage tolerance for this pool would be "
                   f"{slippage_for_pool(i.liquidity_usd, cfg.executor):.0%}.")
    out.append("")
    e = d.exits
    out.append("**[JUDGE]**")
    out.append(f"- Entry {i.price_usd:.6g} · Stop {e['stop_loss']:.6g} "
               f"(-{cfg.judge.stop_loss_pct:.0%}) · TP1 {e['tp1']:.6g} · TP2 "
               f"{e['tp2']:.6g} · TP3 {e['tp3']:.6g} · trail "
               f"{cfg.judge.trailing_stop_pct:.0%} from peak once above "
               f"{e['trailing_arms_at']:.6g} · time stop "
               f"{cfg.judge.time_decay_hours:.0f}h without a "
               f"{cfg.judge.time_decay_multiple:.0f}x")
    out.append("")
    out.append(f"**DECISION: {d.action}**")
    if d.action == "BUY":
        out.append(f"**Position size:** ${d.sizing.size_usd:.2f} ({d.sizing.tier}, "
                   f"paper)")
    out.append("**Rationale:** " + "; ".join(d.reasons))
    if i.data_gaps:
        out.append("")
        out.append("_Data gaps: " + "; ".join(i.data_gaps) + "_")
    return "\n".join(out)
