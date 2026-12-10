"""PLAYBOOK: the morning report the operator reads with coffee."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .config import NightConfig

if TYPE_CHECKING:
    from .desk import NightResult


def morning_report(r: "NightResult", night_iso: str, cfg: NightConfig) -> str:
    f = r.funnel
    lines = [
        f"# PLAYBOOK — morning report, night {r.night} ({night_iso})",
        "",
        f"**Status:** {r.status.upper()} — {r.why}",
        "",
        "## Money",
        "",
        "| | |",
        "|---|---:|",
        f"| trading book at start | ${r.start_equity:,.2f} |",
        f"| trading book at end | ${r.end_equity:,.2f} |",
        f"| locked in vault tonight | ${r.vaulted_tonight:,.2f} |",
        f"| vault balance | ${r.vault:,.2f} |",
        f"| night P/L (incl. vault sweeps) | ${r.pnl:,.2f} |",
        f"| tonight's high (book + vault) | ${r.high:,.2f} |",
        "",
        "## Funnel: SCOUT → GUARD → WHALE + PULSE → SNIPER → BANKER → BOSS",
        "",
        f"- new pairs pinged: {f['pinged']}",
        f"- inside the green arc: {f['green_arc']}",
        f"- passed GUARD: {f['guard_pass']}  (killed: "
        + (", ".join(f"{k} {v}" for k, v in sorted(r.kills.items())) or "none") + ")",
        f"- rated by WHALE + PULSE: {f['rated']}",
        f"- sized by SNIPER (positive edge): {f['sized']}",
        f"- NO TRADE after rating: {f['no_trade']}",
        f"- approved by BOSS: {f['approved']}",
        f"- filled: {f['filled']}  ·  cancelled at fill: {f['cancelled']}",
        "",
        f"## TRIP\n\n- entry pauses: {r.trip_pauses}, "
        f"{r.trip_paused_minutes:.0f} minutes paused (exits never pause)",
        "",
        "## Trades",
        "",
    ]
    if r.trades:
        lines += ["| token | cost | P/L | return | p(win) | rungs | exits |",
                  "|---|---:|---:|---:|---:|---:|---|"]
        for t in r.trades:
            lines.append(
                f"| {t['symbol']} | ${t['cost_usd']:,.2f} | ${t['pnl_usd']:,.2f} | "
                f"{t['return_pct']:.1f}% | {t['p_pred']:.2f} | {t['rungs_hit']} | "
                f"{', '.join(t['exits'])}{' (STILL OPEN)' if t['still_open'] else ''} |")
        wins = sum(1 for t in r.trades if t["pnl_usd"] > 0)
        hits = sum(1 for t in r.trades if t["hit_first_rung"])
        mean_p = sum(t["p_pred"] for t in r.trades) / len(r.trades)
        lines += [
            "",
            f"- wins: {wins}/{len(r.trades)}; reached the first rung: "
            f"{hits}/{len(r.trades)}",
            f"- calibration: SNIPER gave these trades a {mean_p:.0%} average "
            f"chance of closing positive; {wins / len(r.trades):.0%} did. "
            "One night is a small sample.",
        ]
    else:
        lines.append("No trades. No evidence means no trade.")
    lines += [
        "",
        "## Limits in force",
        "",
        f"- quarter Kelly, cap {cfg.sniper.max_position_pct:.0%} of equity, "
        f"max {cfg.sniper.max_open} open",
        "- ladder: " + ", ".join(f"{s:.0%} at {m}x" for m, s in cfg.banker.ladder)
        + f", trail the rest {cfg.banker.trail_pct:.0%}, "
          f"hard stop −{cfg.banker.hard_stop_pct:.0%}",
        f"- kill switch at −{cfg.boss.kill_switch_pct:.0%} from tonight's high",
        "",
        "_Simulated market. Not a forecast._",
        "",
    ]
    return "\n".join(lines)
