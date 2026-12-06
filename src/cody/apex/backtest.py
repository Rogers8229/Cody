"""APEX-MICRO backtest: replay minute bars through the live decision code.

Every minute, for every token:
  1. fill yesterday's-minute BUY decisions at this candle's open (latency),
  2. run the Judge over this candle (``judge_bar``: pessimistic intrabar path),
  3. run the Scout on this candle's close; if it fires, run the full
     ``pipeline.analyze`` exactly as ``cody apex analyze`` does.

Separately, ``calibration`` asks the question the 85% floor depends on: when
the Quant says "X% chance of +50% before -20% within 60 minutes", how often
does that actually happen in the next 60 candles?

What a replay cannot know, and what it assumes instead:
  * buyer counts: not in candle data, so the Scout's buyer condition is off;
  * contract and holder forensics: no free history, so every token is assumed
    to pass the gates with rug risk 10 (see history.ASSUMED_CLEAN);
  * Oracle: no social history (it does not block trades by default anyway);
  * liquidity: modelled from today's pool depth as constant-product (~sqrt(price)).
"""
from __future__ import annotations

import copy
import csv
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .agents import barrier_probability, scout
from .config import ApexConfig
from .history import TokenBars
from .intel import TokenIntel
from .judge import PaperPosition, force_exit, judge_bar
from .ledger import Ledger
from .pipeline import Decision, analyze

VARIANTS: dict[str, str] = {
    "as-written": "the prompt's rules: 85% floor (Tier 3 only for rug risk 15-20)",
    "tier3": "Tier 3 switched on: 75% floor",
    "no-quant": "Quant ignored: any Scout trigger that clears the gates buys "
                "(below 85% at Tier 3, $15)",
}

CAL_EDGES = (0.0, 1.0, 5.0, 15.0, 30.0, 50.0, 75.0, 85.0, 95.0, 100.0001)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def variant_config(base: ApexConfig, name: str) -> ApexConfig:
    if name not in VARIANTS:
        raise ValueError(f"unknown variant {name!r}; choose from {sorted(VARIANTS)}")
    cfg = copy.deepcopy(base)
    cfg.scout.min_unique_wallets_15m = 0          # no historical buyer counts
    if name == "tier3":
        cfg.bankroll.min_win_probability = min(t.min_win_probability
                                               for t in cfg.bankroll.tiers)
    elif name == "no-quant":
        cfg.bankroll.min_win_probability = 0.0
        cfg.bankroll.tiers[-1].min_win_probability = 0.0
    cfg.validate()
    return cfg


def leader_change(leader: Optional[TokenBars], ts: int) -> Optional[float]:
    if leader is None:
        return None
    i = leader.index(ts)
    if i is None or i < 5 or leader.c[i - 5] <= 0:
        return None
    return leader.c[i] / leader.c[i - 5] - 1.0


def make_intel(tb: TokenBars, i: int, lookback: int, lead: Optional[float],
               with_history: bool) -> TokenIntel:
    price = tb.c[i]
    intel = TokenIntel(
        symbol=tb.symbol, chain=tb.chain, address=tb.address,
        timestamp=iso(tb.t0 + 60 * i + 60), price_usd=price,
        market_cap_usd=price * tb.supply, liquidity_usd=tb.liquidity(i),
        volume_5m_usd=tb.volume(i, 5), volume_1h_usd=tb.volume(i, 60),
        pair_address=tb.pool, age_min=float(i + 1), leader_change_5m=lead,
        sources=[tb.source], **tb.forensics)
    if with_history:
        lo = max(0, i - lookback + 1)
        intel.closes_1m = tb.c[lo:i + 1]
        intel.volumes_1m = tb.v[lo:i + 1]
    return intel


def reason_key(text: str) -> str:
    t = text.lower()
    if t.startswith("tier") and "needs $" in t:
        return "reserve would be breached"
    for prefix, key in (("win probability", "win probability below floor"),
                        ("no win probability", "under 30 candles of history"),
                        ("no tier", "no tier matches"),
                        ("expected entry cost", "entry cost above 5%"),
                        ("market cap", "market cap outside band"),
                        ("rug risk", "rug risk above 20"),
                        ("scout", "scout did not fire")):
        if t.startswith(prefix):
            return key
    head = text.split(":")[0]
    # drop the numbers: "top 10 hold 41% (> 30%)" -> "top 10 hold"
    head = re.split(r"\s(?=[(\$]|\d[\d.,]*\s*(?:%|days\b))", head)[0]
    return head.strip(" ($") or text


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------
@dataclass
class BtTrade:
    id: str
    symbol: str
    address: str
    source: str
    tier: str
    entry_time: str
    exit_time: str
    entry_price: float
    cost_usd: float
    proceeds_usd: float
    pnl_usd: float
    return_pct: float
    win_probability: float
    rug_risk: float
    exit_rule: str
    sells: str
    peak_gain_pct: float
    hold_min: float
    tp1_within_horizon: bool


@dataclass
class BtResult:
    variant: str
    description: str
    start_usd: float
    end_usd: float
    trades: list[BtTrade]
    equity: list[tuple[int, float]]
    decisions: dict[str, int]
    reasons: dict[str, int]
    token_minutes: int
    scout_fired: int
    summary: dict[str, Any] = field(default_factory=dict)


def _trade(pos: PaperPosition, tb: TokenBars, horizon_min: int) -> BtTrade:
    sells = [e for e in pos.log if "sell_qty" in e]
    exit_ts = sells[-1]["ts"] if sells else pos.entry_ts
    tp1 = next((e for e in sells if e["rule"] == "tp1"), None)
    pnl = pos.proceeds_usd - pos.cost_usd
    return BtTrade(
        id=pos.id, symbol=pos.symbol, address=pos.address, source=tb.source,
        tier=pos.tier, entry_time=iso(pos.entry_ts), exit_time=iso(exit_ts),
        entry_price=pos.entry_price, cost_usd=round(pos.cost_usd, 2),
        proceeds_usd=round(pos.proceeds_usd, 4), pnl_usd=round(pnl, 4),
        return_pct=round(100 * pnl / pos.cost_usd, 2) if pos.cost_usd else 0.0,
        win_probability=pos.entry_win_probability, rug_risk=pos.entry_rug_risk,
        exit_rule=pos.close_reason, sells=" > ".join(e["rule"] for e in sells),
        peak_gain_pct=round(100 * (pos.peak_price / pos.entry_price - 1), 2),
        hold_min=round((exit_ts - pos.entry_ts) / 60.0, 1),
        tp1_within_horizon=bool(tp1 and tp1["ts"] - pos.entry_ts <= horizon_min * 60))


def run_backtest(tokens: list[TokenBars], base_cfg: ApexConfig,
                 leader: Optional[TokenBars] = None, variant: str = "as-written",
                 lookback: int = 120, cooldown_min: int = 30,
                 start_usd: Optional[float] = None) -> BtResult:
    cfg = variant_config(base_cfg, variant)
    start_usd = cfg.bankroll.start_usd if start_usd is None else start_usd
    ledger = Ledger(start_usd, start_usd)
    gas = cfg.executor.gas_usd_per_tx
    rug_exit = cfg.forensics.rug_spike_exit
    order = sorted(range(len(tokens)), key=lambda k: tokens[k].t0)
    t_lo = tokens[order[0]].t0
    t_hi = max(tb.t_end for tb in tokens)

    active: list[int] = []
    ptr = 0
    open_pos: dict[int, PaperPosition] = {}
    pending: dict[int, Decision] = {}
    cooldown: dict[int, int] = {}
    last_close: dict[int, float] = {}
    trades: list[BtTrade] = []
    decisions: Counter = Counter()
    reasons: Counter = Counter()
    equity: list[tuple[int, float]] = []
    token_minutes = scout_fired = 0

    for T in range(t_lo, t_hi + 60, 60):
        while ptr < len(order) and tokens[order[ptr]].t0 <= T:
            active.append(order[ptr])
            ptr += 1
        lead = leader_change(leader, T)
        live: list[tuple[int, TokenBars, int]] = []
        for k in active:
            tb = tokens[k]
            i = tb.index(T)
            if i is not None:
                live.append((k, tb, i))

        # 1-2. fills at the open, then the Judge over the candle
        for k, tb, i in live:
            skip_open = False
            d = pending.pop(k, None)
            if d is not None and d.plan is not None:
                pos = ledger.open(tb.symbol, tb.chain, tb.address, tb.o[i],
                                  d.sizing.size_usd, gas, d.plan.expected_impact,
                                  d.sizing.tier or "", d.rug_risk,
                                  d.win_probability or 0.0, now=T)
                open_pos[k] = pos
                skip_open = True
            pos = open_pos.get(k)
            if pos is not None:
                for a in judge_bar(pos, cfg.judge, tb.o[i], tb.h[i], tb.l[i], tb.c[i],
                                   T, skip_open=skip_open, leader_change_5m=lead,
                                   gas_usd=gas, rug_spike_exit=rug_exit):
                    ledger.book_proceeds(a.proceeds_usd)
                if not pos.closed and i == len(tb) - 1:
                    a = force_exit(pos, tb.c[i], T, gas, "end_of_data")
                    if a:
                        ledger.book_proceeds(a.proceeds_usd)
                if pos.closed:
                    trades.append(_trade(pos, tb, cfg.quant.horizon_min))
                    del open_pos[k]
                    cooldown[k] = T + cooldown_min * 60
            last_close[k] = tb.c[i]

        # 3. decisions on this candle's close
        equity_now = ledger.cash + sum(p.remaining_qty * last_close[k]
                                       for k, p in open_pos.items())
        committed = 0.0
        for k, tb, i in live:
            if k in open_pos or k in pending or cooldown.get(k, 0) > T \
                    or i == len(tb) - 1:
                continue
            token_minutes += 1
            light = make_intel(tb, i, lookback, lead, with_history=False)
            sc = scout(light, cfg)
            if sc.rejects:
                decisions["REJECT"] += 1
                reasons["market cap outside band"] += 1
                continue
            if not sc.triggered and cfg.scout.require_trigger:
                decisions["PASS"] += 1
                reasons["scout did not fire"] += 1
                continue
            scout_fired += 1
            intel = make_intel(tb, i, lookback, lead, with_history=True)
            d = analyze(intel, cfg, balance=equity_now, cash=ledger.cash - committed)
            decisions[d.action] += 1
            reasons["bought" if d.action == "BUY" else
                    (reason_key(d.reasons[0]) if d.reasons else d.action)] += 1
            if d.action == "BUY":
                pending[k] = d
                committed += d.sizing.size_usd
        equity.append((T + 60, equity_now))
        active = [k for k in active if tokens[k].t_end > T]

    res = BtResult(variant, VARIANTS[variant], start_usd, ledger.cash, trades, equity,
                   dict(decisions), dict(reasons), token_minutes, scout_fired)
    res.summary = summarize(res)
    return res


def max_drawdown(curve: list[float]) -> float:
    peak, mdd = 0.0, 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1.0 - v / peak)
    return mdd


def summarize(res: BtResult) -> dict[str, Any]:
    t = res.trades
    wins = [x.pnl_usd for x in t if x.pnl_usd > 0]
    losses = [x.pnl_usd for x in t if x.pnl_usd <= 0]
    gp, gl = sum(wins), -sum(losses)
    return {
        "variant": res.variant,
        "trades": len(t),
        "win_rate": round(len(wins) / len(t), 4) if t else None,
        "total_pnl_usd": round(sum(x.pnl_usd for x in t), 2),
        "end_usd": round(res.end_usd, 2),
        "return_pct": round(100 * (res.end_usd / res.start_usd - 1), 2),
        "max_drawdown_pct": round(100 * max_drawdown([e for _, e in res.equity]), 2),
        "profit_factor": round(gp / gl, 3) if gl > 0 else None,
        "avg_win_usd": round(gp / len(wins), 2) if wins else None,
        "avg_loss_usd": round(-gl / len(losses), 2) if losses else None,
        "best_usd": round(max((x.pnl_usd for x in t), default=0.0), 2),
        "worst_usd": round(min((x.pnl_usd for x in t), default=0.0), 2),
        "exit_rules": dict(Counter(x.exit_rule for x in t)),
        "mean_predicted_win_pct": round(sum(x.win_probability for x in t) / len(t), 1)
        if t else None,
        "realized_tp1_within_60m_pct": round(
            100 * sum(x.tp1_within_horizon for x in t) / len(t), 1) if t else None,
        "avg_hold_min": round(sum(x.hold_min for x in t) / len(t), 1) if t else None,
        "token_minutes": res.token_minutes,
        "scout_fired": res.scout_fired,
        "decisions": res.decisions,
        "reasons": dict(sorted(res.reasons.items(), key=lambda kv: -kv[1])),
    }


# ---------------------------------------------------------------------------
# Calibration of the Quant's win probability
# ---------------------------------------------------------------------------
def first_touch(closes: list[float], i: int, horizon: int, up: float, down: float) -> int:
    """+1 if closes reach +up before -down within ``horizon`` bars, -1 if the
    stop comes first, 0 if neither. Same rule the Monte Carlo simulates."""
    base = closes[i]
    for j in range(i + 1, min(i + horizon, len(closes) - 1) + 1):
        r = closes[j] / base
        if r >= 1 + up:
            return 1
        if r <= 1 - down:
            return -1
    return 0


def _buckets(rows: list[tuple[float, int]]) -> list[dict[str, Any]]:
    out = []
    for lo, hi in zip(CAL_EDGES[:-1], CAL_EDGES[1:]):
        sel = [(p, y) for p, y in rows if lo <= p < hi]
        if not sel:
            out.append({"from": lo, "to": min(hi, 100.0), "n": 0})
            continue
        out.append({
            "from": lo, "to": min(hi, 100.0), "n": len(sel),
            "mean_predicted_pct": round(sum(p for p, _ in sel) / len(sel), 1),
            "realized_win_pct": round(100 * sum(y == 1 for _, y in sel) / len(sel), 1),
            "realized_stop_pct": round(100 * sum(y == -1 for _, y in sel) / len(sel), 1),
        })
    return out


def _scores(rows: list[tuple[float, int]]) -> dict[str, Any]:
    if not rows:
        return {"n": 0}
    base = sum(y == 1 for _, y in rows) / len(rows)
    brier = sum((p / 100 - (y == 1)) ** 2 for p, y in rows) / len(rows)
    ref = base * (1 - base)
    return {"n": len(rows), "base_rate_pct": round(100 * base, 2),
            "mean_predicted_pct": round(sum(p for p, _ in rows) / len(rows), 2),
            "brier": round(brier, 5), "brier_reference": round(ref, 5),
            "brier_skill": round(1 - brier / ref, 4) if ref > 0 else None}


def calibration(tokens: list[TokenBars], base_cfg: ApexConfig, every: int = 10,
                lookback: int = 120) -> dict[str, Any]:
    cfg = variant_config(base_cfg, "as-written")
    q, j = cfg.quant, cfg.judge
    rows: list[tuple[float, int]] = []
    fired: list[tuple[float, int]] = []
    for tb in tokens:
        last = len(tb) - 1 - q.horizon_min
        for i in range(q.min_candles - 1, last + 1, every):
            lo = max(0, i - lookback + 1)
            mc = barrier_probability(tb.c[lo:i + 1], j.tp1_gain, j.stop_loss_pct, q)
            if mc is None:
                continue
            y = first_touch(tb.c, i, q.horizon_min, j.tp1_gain, j.stop_loss_pct)
            rows.append((mc["win_probability"], y))
            sc = scout(make_intel(tb, i, lookback, None, False), cfg)
            if sc.triggered and not sc.rejects:
                fired.append((mc["win_probability"], y))
    return {"every_min": every, "horizon_min": q.horizon_min,
            "event": f"+{j.tp1_gain:.0%} before -{j.stop_loss_pct:.0%} on 1m closes",
            "all": {**_scores(rows), "buckets": _buckets(rows)},
            "scout_fired": {**_scores(fired), "buckets": _buckets(fired)}}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def write_outputs(out_dir: str | Path, results: list[BtResult], cal: Optional[dict],
                  meta: dict[str, Any]) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for r in results:
        with open(out / f"trades_{r.variant}.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(BtTrade.__dataclass_fields__))
            w.writeheader()
            for t in r.trades:
                w.writerow(asdict(t))
        with open(out / f"equity_{r.variant}.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "equity_usd"])
            step = max(1, len(r.equity) // 2000)
            for ts, e in r.equity[::step]:
                w.writerow([iso(ts), round(e, 4)])
    report = {"meta": meta, "variants": [r.summary | {"description": r.description}
                                         for r in results],
              "calibration": cal}
    (out / "report.json").write_text(json.dumps(report, indent=2))
    (out / "report.md").write_text(render_markdown(results, cal, meta))
    return out


def render_markdown(results: list[BtResult], cal: Optional[dict],
                    meta: dict[str, Any]) -> str:
    lines = [f"# APEX-MICRO backtest ({meta.get('source', '?')})", ""]
    for k in ("selection", "window", "tokens", "costs", "assumptions"):
        if meta.get(k):
            lines.append(f"- **{k}**: {meta[k]}")
    lines += ["", "| variant | trades | win rate | P&L | end bankroll | return | max DD |"
              " profit factor | mean predicted win | realized TP1 <=60m |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    def pct(v: Optional[float], scale: float = 1.0, fmt: str = "{:.0f}%") -> str:
        return "n/a" if v is None else fmt.format(v * scale)

    for r in results:
        s = r.summary
        pf = "n/a" if s["profit_factor"] is None else str(s["profit_factor"])
        lines.append(
            f"| {r.variant} | {s['trades']} | {pct(s['win_rate'], 100)} | "
            f"${s['total_pnl_usd']:+.2f} | ${s['end_usd']:.2f} | {s['return_pct']:+.1f}% | "
            f"{s['max_drawdown_pct']:.1f}% | {pf} | "
            f"{pct(s['mean_predicted_win_pct'], 1, '{:.1f}%')} | "
            f"{pct(s['realized_tp1_within_60m_pct'], 1, '{:.1f}%')} |")
    lines.append("")
    for r in results:
        s = r.summary
        lines.append(f"**{r.variant}** ({r.description}): {s['token_minutes']:,} "
                     f"token-minutes checked, Scout fired {s['scout_fired']:,} times. "
                     f"Outcomes: " + ", ".join(f"{k} {v:,}" for k, v in
                                               sorted(s["decisions"].items())) + ". "
                     "Top reasons: " + "; ".join(f"{k} ({v:,})" for k, v in
                                                 list(s["reasons"].items())[:4]) + ".")
        if s["exit_rules"]:
            lines.append(f"Exits: " + ", ".join(f"{k} {v}" for k, v in
                                                sorted(s["exit_rules"].items())) + ".")
        lines.append("")
    if cal:
        lines += [f"## Calibration: does the Quant's probability come true?", "",
                  f"Event: {cal['event']} within {cal['horizon_min']} minutes. "
                  f"Sampled every {cal['every_min']} minutes per token.", ""]
        for name in ("all", "scout_fired"):
            c = cal[name]
            if not c.get("n"):
                continue
            lines += [f"**{'all sampled minutes' if name == 'all' else 'minutes the Scout fired'}**"
                      f" (n={c['n']:,}, base rate {c['base_rate_pct']}%, mean predicted "
                      f"{c['mean_predicted_pct']}%, Brier skill {c['brier_skill']})", "",
                      "| predicted | n | mean predicted | happened | stopped first |",
                      "|---|---|---|---|---|"]
            for b in c["buckets"]:
                if b["n"]:
                    lines.append(f"| {b['from']:g}-{b['to']:g}% | {b['n']:,} | "
                                 f"{b['mean_predicted_pct']}% | {b['realized_win_pct']}% | "
                                 f"{b['realized_stop_pct']}% |")
            lines.append("")
    return "\n".join(lines)
