"""The morning report: what the paper balance did overnight, and why.

Built from the saved state alone, so ``cody night-report`` can rebuild it.
"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path

from .book import fmt_usd
from .models import TradeRecord

LAYER_ORDER = ["CONTRACT", "LIQUIDITY", "HOLDERS", "DEV BAG", "DEV SOLD",
               "COPYCAT", "DECOYS", "SELLABLE", "BLOCK0 CHECK"]


def _when(ts: float, fmt: str = "%a %H:%M") -> str:
    return datetime.fromtimestamp(ts).strftime(fmt)


def positions(trades: list[TradeRecord]) -> list[dict]:
    """Group trades into round trips: one buy and the sells that closed it."""
    open_: dict[str, dict] = {}
    done: list[dict] = []
    for t in trades:
        if t.side == "BUY":
            open_[t.mint] = {"symbol": t.symbol, "bought": t.ts,
                             "cost": t.notional_usd, "pnl": 0.0, "closed": None,
                             "why_bought": t.why, "why_sold": []}
        elif t.mint in open_:
            p = open_[t.mint]
            p["pnl"] += t.pnl_usd or 0.0
            p["why_sold"].append(t.why)
            if t.closes_position:
                p["closed"] = t.ts
                done.append(open_.pop(t.mint))
    return done + list(open_.values())


def summarize(state: dict) -> dict:
    book = state["book"]
    trades = [TradeRecord(**t) for t in book.get("trades") or []]
    prices = book.get("last_prices") or {}
    held = sum(p["qty"] * prices.get(p["mint"], p["entry_price"])
               for p in book.get("positions") or [])
    end = book["cash"] + held
    start = state["start_balance"]
    rounds = positions(trades)
    closed = [p for p in rounds if p["closed"]]
    stats = state.get("stats") or {}
    return {
        "start": start, "end": end, "pnl": end - start,
        "pnl_pct": (end / start - 1.0) if start else 0.0,
        "trades": trades, "rounds": rounds,
        "wins": sum(1 for p in closed if p["pnl"] > 0),
        "losses": sum(1 for p in closed if p["pnl"] <= 0),
        "best": max(closed, key=lambda p: p["pnl"], default=None),
        "worst": min(closed, key=lambda p: p["pnl"], default=None),
        "fees": book.get("fees_usd", 0.0),
        "looked_at": len(state.get("scanned") or []),
        "deep_checks": stats.get("deep_checks", 0),
        "bull_cases": stats.get("bull_cases", 0),
        "passed_on": stats.get("passed_on", 0),
        "passed_coins": len(state.get("passed_coins") or []),
        "buys": stats.get("buys", 0),
        "unverified": stats.get("unverified", 0),
        "errors": stats.get("errors", 0),
        "vetoes": state.get("veto_layers") or {},
        "health": state.get("health") or {},
        "halt": state.get("halt_reason"),
        "finished": state.get("finished", False),
        "start_ts": state["start_ts"], "end_ts": state["end_ts"],
        "config": state.get("config") or {},
    }


def render_text(s: dict) -> str:
    from .book import trade_line

    cfg = s["config"]
    lines = [
        "CODY NIGHT DESK - paper trading report",
        "=" * 60,
        f"Night:        {_when(s['start_ts'])} -> {_when(s['end_ts'])}"
        + ("" if s["finished"] else "   (still running)"),
        f"Balance:      {fmt_usd(s['start'])} -> {fmt_usd(s['end'])}   "
        f"({'+' if s['pnl'] >= 0 else ''}{fmt_usd(s['pnl'])}, {s['pnl_pct']:+.1%})",
        f"Trades:       {s['buys']} buys | {s['wins']} wins, {s['losses']} losses "
        f"| fees paid {fmt_usd(s['fees'])}",
        f"Looked at:    {s['looked_at']:,} coins | deep checks {s['deep_checks']} | "
        f"Bull made a case {s['bull_cases']} | passed on {s['passed_coins']} coins | "
        f"bought {s['buys']}",
    ]
    if s["best"]:
        lines.append(f"Best trade:   {s['best']['symbol']} {fmt_usd(s['best']['pnl'])}")
    if s["worst"] and s["worst"]["pnl"] < 0:
        lines.append(f"Worst trade:  {s['worst']['symbol']} {fmt_usd(s['worst']['pnl'])}")
    if s["vetoes"]:
        order = sorted(s["vetoes"].items(), key=lambda kv: -kv[1])
        lines.append("Why the Bear said no (checks): " +
                     ", ".join(f"{k} x{v}" for k, v in order))
    if s["halt"]:
        lines.append(f"Stopped early: {s['halt']}")
    h = s["health"]
    if h.get("api_failures") or s["errors"]:
        lines.append(f"Data problems: {h.get('api_failures', 0)} failed API calls, "
                     f"{s['unverified']} coins failed as unverified, "
                     f"{s['errors']} errors (see night.log)")
    lines += ["", "Every trade (one line each):"]
    lines += [f"  {trade_line(t)}" for t in s["trades"]] or ["  (no trades)"]
    lines += ["",
              f"Paper money on live prices. Every fill paid a "
              f"{cfg.get('fee_pct', 0):.1%} fee, a ${cfg.get('network_fee_usd', 0):.2f} "
              "network fee and slippage. Real fills in a fast market can be worse. "
              "One night says little; judge the bot on weeks of nights."]
    return "\n".join(lines) + "\n"


def render_html(s: dict) -> str:
    e = html.escape
    pnl_cls = "up" if s["pnl"] >= 0 else "down"
    rows = []
    for p in s["rounds"]:
        cls = "up" if p["pnl"] > 0 else "down"
        rows.append(
            f"<tr><td>{e(p['symbol'])}</td><td>{_when(p['bought'], '%H:%M')}</td>"
            f"<td>{_when(p['closed'], '%H:%M') if p['closed'] else 'open'}</td>"
            f"<td>{fmt_usd(p['cost'])}</td><td class='{cls}'>{fmt_usd(p['pnl'])}</td>"
            f"<td>{e(p['why_bought'])}</td><td>{e(' / '.join(p['why_sold']))}</td></tr>")
    vetoes = "".join(
        f"<tr><td>{e(k)}</td><td>{s['vetoes'].get(k, 0)}</td></tr>"
        for k in LAYER_ORDER if s["vetoes"].get(k))
    cfg = s["config"]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cody night desk - {e(_when(s['end_ts'], '%Y-%m-%d'))}</title>
<style>
body{{font:15px/1.5 system-ui,sans-serif;background:#0d1117;color:#e6edf3;margin:0;padding:20px}}
main{{max-width:960px;margin:auto}} h1{{font-size:22px;margin:0 0 4px}}
.muted{{color:#8b949e}} .up{{color:#3fb950}} .down{{color:#f85149}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:16px 0}}
.tile{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px}}
.tile b{{display:block;font-size:22px}}
table{{width:100%;border-collapse:collapse;margin:8px 0 20px;font-size:14px}}
th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #30363d;vertical-align:top}}
th{{color:#8b949e;font-weight:600}}
</style></head><body><main>
<h1>Cody night desk</h1>
<div class="muted">{e(_when(s['start_ts']))} &rarr; {e(_when(s['end_ts']))} &middot; paper money on live prices</div>
<div class="tiles">
<div class="tile">Start<b>{fmt_usd(s['start'])}</b></div>
<div class="tile">End<b class="{pnl_cls}">{fmt_usd(s['end'])}</b></div>
<div class="tile">Result<b class="{pnl_cls}">{s['pnl_pct']:+.1%}</b></div>
<div class="tile">Wins / losses<b>{s['wins']} / {s['losses']}</b></div>
<div class="tile">Coins looked at<b>{s['looked_at']:,}</b></div>
<div class="tile">Coins passed on<b>{s['passed_coins']}</b></div>
</div>
<h2>Trades</h2>
<table><thead><tr><th>Coin</th><th>Bought</th><th>Sold</th><th>Size</th><th>Result</th><th>Why it bought</th><th>Why it sold</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan=7 class=muted>No trades tonight.</td></tr>'}</tbody></table>
<h2>Why the Bear said no</h2>
<table><thead><tr><th>Layer</th><th>Vetoes</th></tr></thead>
<tbody>{vetoes or '<tr><td colspan=2 class=muted>No vetoes.</td></tr>'}</tbody></table>
<p class="muted">Fees paid {fmt_usd(s['fees'])}. Every fill paid a {cfg.get('fee_pct', 0):.1%} fee,
a ${cfg.get('network_fee_usd', 0):.2f} network fee and slippage. Real fills in a fast market can be
worse. One night says little; judge the bot on weeks of nights.</p>
</main></body></html>
"""


def write_night_report(state: dict, out_dir: Path | str) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    s = summarize(state)
    txt = out / "report.txt"
    page = out / "report.html"
    txt.write_text(render_text(s), encoding="utf-8")
    page.write_text(render_html(s), encoding="utf-8")
    return {"txt": txt, "html": page}
