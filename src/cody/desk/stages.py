"""The six desk stages.

Each stage belongs to one repo. When that repo is installed, configured and
wired, the stage calls it. When it is not, and stand-ins are allowed, a small
deterministic stand-in runs instead so the flow can be tested end to end; its
result is labelled ``source="cody stand-in"`` and ``status="stand_in"``, and
the missing setup is listed next to it. A stand-in is never presented as the
repo's output.
"""
from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import DeskConfig
from .data import MarketData, fetch_ccxt, synthetic_market
from .record import StageResult, TradeIdea
from .repos import (BACKTEST, CONNECT, DEBATE, EXECUTION, REPLAY,
                    SECOND_OPINION, SetupStatus)

STAND_IN = "cody stand-in"


# ---------------------------------------------------------------- helpers
def sma(xs: list[float], n: int) -> float:
    return sum(xs[-n:]) / min(n, len(xs))


def _features(md: MarketData) -> dict:
    c = [b.close for b in md.bars]
    rets = [math.log(c[i] / c[i - 1]) for i in range(max(1, len(c) - 30), len(c))]
    vol = statistics.pstdev(rets) * math.sqrt(365) if len(rets) > 1 else 0.0
    return {
        "price": c[-1], "sma20": sma(c, 20), "sma50": sma(c, 50),
        "mom30": c[-1] / c[max(0, len(c) - 31)] - 1,
        "mom90": c[-1] / c[max(0, len(c) - 91)] - 1,
        "vol_ann": vol, "dd_from_90d_high": c[-1] / max(c[-90:]) - 1,
    }


def _pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _stand_in_or_wait(stage: str, st: SetupStatus, cfg: DeskConfig,
                      inputs: dict, fn: Callable[[], dict],
                      note: str = "") -> StageResult:
    missing = list(st.missing)
    if not st.repo.wired and st.installed and not st.missing:
        missing.append(f"{st.repo.name} is installed but this desk does not "
                       f"drive it yet; {st.repo.notes}")
    if note:
        missing.append(note)
    if not cfg.allow_stand_ins:
        return StageResult(stage, st.repo.name, "waiting", st.repo.name,
                           inputs=inputs, missing=missing)
    return StageResult(stage, st.repo.name, "stand_in", STAND_IN,
                       inputs=inputs, outputs=fn(), missing=missing)


# ---------------------------------------------------------------- CONNECT (ccxt)
def connect(idea: TradeIdea, st: SetupStatus,
            cfg: DeskConfig) -> tuple[StageResult, MarketData]:
    inputs = {"symbol": idea.symbol, "exchange": idea.exchange,
              "timeframe": cfg.data.timeframe,
              "since": cfg.data.since or f"last {cfg.data.days} bars"}
    if st.can_run and cfg.data.use_ccxt:
        try:
            md = fetch_ccxt(idea.exchange, idea.symbol, cfg.data.timeframe,
                            cfg.data.days, cfg.data.public_api_url,
                            cfg.data.since)
            if len(md.bars) >= 60:
                return StageResult(CONNECT, st.repo.name, "done", "ccxt",
                                   inputs=inputs, outputs=md.summary()), md
            err = f"ccxt returned only {len(md.bars)} bars (need 60+)"
        except Exception as exc:  # network, unknown symbol, rate limit
            err = f"ccxt call failed: {type(exc).__name__}: {exc}"
    elif st.can_run:
        err = "data.use_ccxt is false in config/desk.yaml"
    else:
        err = ""
    md = synthetic_market(idea.exchange, idea.symbol, cfg.data.days,
                          cfg.data.seed)
    res = _stand_in_or_wait(CONNECT, st, cfg, inputs, md.summary, err)
    if res.status == "waiting":
        res.outputs = {}
    return res, md


# ---------------------------------------------------------------- DEBATE (TradingAgents)
def debate_stand_in(idea: TradeIdea, md: MarketData) -> dict:
    f = _features(md)
    bull, bear = [], []
    (bull if f["price"] > f["sma50"] else bear).append(
        (f"price {f['price']:.2f} is {'above' if f['price'] > f['sma50'] else 'below'} "
         f"its 50-bar average {f['sma50']:.2f}", 0.30))
    (bull if f["sma20"] > f["sma50"] else bear).append(
        (f"20-bar average {'above' if f['sma20'] > f['sma50'] else 'below'} "
         f"the 50-bar average", 0.25))
    (bull if f["mom30"] > 0 else bear).append(
        (f"30-bar momentum {_pct(f['mom30'])}", 0.20 + min(abs(f["mom30"]), 0.3)))
    if f["dd_from_90d_high"] < -0.15:
        bear.append((f"{_pct(f['dd_from_90d_high'])} below its 90-bar high: "
                     "the trend may already be broken", 0.35))
    else:
        bull.append((f"only {_pct(f['dd_from_90d_high'])} off its 90-bar high", 0.15))
    if f["vol_ann"] > 0.8:
        bear.append((f"annualised volatility {f['vol_ann']:.0%} makes stops "
                     "easy to hit before the thesis plays out", 0.30))
    bear.append(("the thesis assumes the current regime continues; a regime "
                 "change invalidates every bull condition at once", 0.20))
    if not bull:
        bull.append(("no bull condition is met on current data; the thesis "
                     "rests on the trend resuming", 0.0))
    strongest = max(bear, key=lambda p: p[1])
    score = sum(w for _, w in bull) - sum(w for _, w in bear)
    return {
        "bull_case": [t for t, _ in bull],
        "bear_case": [t for t, _ in bear],
        "assumptions": ["history of this market is informative about the next "
                        "few weeks", "fills are available near the last price",
                        f"the thesis as stated: {idea.thesis}"],
        "agreement": [f"last price {f['price']:.2f}",
                      f"annualised volatility about {f['vol_ann']:.0%}"],
        "strongest_objection": strongest[0],
        "lean": "bull" if score > 0.1 else "bear" if score < -0.1 else "neutral",
        "features": {k: round(v, 4) for k, v in f.items()},
        "method": "rule-based stand-in (no LLM); not TradingAgents output",
    }


DEBATE_FIELDS = ("bull_case", "bear_case", "assumptions", "agreement",
                 "strongest_objection", "lean")


def debate_prompt(idea: TradeIdea, ticker: str, date: str) -> str:
    return (
        f"Trade idea: {idea.side} {ticker} (traded as {idea.symbol} on "
        f"{idea.exchange}). Thesis: {idea.thesis}\n"
        f"Research it as of {date}. Run a bull/bear debate: the bull side writes "
        "the conditions that support the setup; the bear side explains where the "
        "reasoning could fail. Then state the assumptions both sides rely on, the "
        "points they agree on, and the single strongest objection.\n"
        "End your answer with one fenced ```json block holding exactly these keys: "
        '"bull_case" (list of strings), "bear_case" (list of strings), '
        '"assumptions" (list), "agreement" (list), "strongest_objection" '
        '(string), "lean" ("bull", "bear" or "neutral").'
    )


def parse_tradingagents_jsonl(text: str) -> dict:
    """Pick the main agent's turn.completed event out of `--json` output."""
    done = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            env = json.loads(line)
        except ValueError:
            continue
        ev = env.get("event", {})
        if ev.get("type") == "turn.completed" and not env.get("parent"):
            done = ev
    if done is None:
        raise ValueError("no turn.completed event in TradingAgents output")
    answer = done.get("answer", "")
    out: dict = {"answer": answer, "sources": done.get("sources", []),
                 "usage": done.get("usage"), "duration_ms": done.get("durationMs")}
    block = None
    if "```json" in answer:
        block = answer.rsplit("```json", 1)[1].split("```", 1)[0]
    if block:
        try:
            data = json.loads(block)
            for k in DEBATE_FIELDS:
                if k in data:
                    out[k] = data[k]
        except ValueError:
            out["parse_note"] = "answer's json block did not parse"
    if out.get("lean") not in ("bull", "bear", "neutral"):
        out["lean"] = _lean_from_text(answer[-600:])
    out.setdefault("bull_case", [])
    out.setdefault("bear_case", [])
    return out


def debate(idea: TradeIdea, md: MarketData, st: SetupStatus,
           cfg: DeskConfig) -> StageResult:
    ta = cfg.tradingagents
    ticker = ta.ticker_map.get(idea.symbol, idea.symbol)
    date = ta.analysis_date or md.end.date().isoformat()
    inputs = {"symbol": idea.symbol, "ticker": ticker, "date": date,
              "thesis": idea.thesis, "data_source": md.source}
    if st.can_run:
        cmd = [ta.bin, "-p", debate_prompt(idea, ticker, date), "--json"]
        if ta.model:
            cmd += ["--model", ta.model]
        if ta.reasoning:
            cmd += ["--reasoning", ta.reasoning]
        for lim in ta.limits:
            cmd += ["--limit", lim]
        inputs["command"] = " ".join(cmd[:2] + ["<prompt>"] + cmd[3:])
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ta.timeout_s, stdin=subprocess.DEVNULL)
            if p.returncode not in (0, 3):
                raise RuntimeError(f"tradingagents exited {p.returncode}: "
                                   f"{(p.stderr or p.stdout)[-600:]}")
            out = parse_tradingagents_jsonl(p.stdout)
            if p.returncode == 3:
                out["note"] = "stopped at a limit; the answer may be partial"
            return StageResult(DEBATE, st.repo.name, "done", st.repo.name,
                               inputs=inputs, outputs=out)
        except (OSError, subprocess.TimeoutExpired, RuntimeError,
                ValueError) as exc:
            note = f"TradingAgents call failed: {type(exc).__name__}: {exc}"
            return _stand_in_or_wait(DEBATE, st, cfg, inputs,
                                     lambda: debate_stand_in(idea, md), note)
    return _stand_in_or_wait(DEBATE, st, cfg, inputs,
                             lambda: debate_stand_in(idea, md))


def _lean_from_text(text: str) -> str:
    t = text.upper()
    if "BUY" in t or "BULLISH" in t:
        return "bull"
    if "SELL" in t or "BEARISH" in t:
        return "bear"
    return "neutral"


# ---------------------------------------------------------------- SECOND OPINION (ai-hedge-fund)
def views_stand_in(md: MarketData, debate_out: dict) -> dict:
    f = _features(md)
    views = []

    def view(name, signal, conf, why):
        views.append({"investor": name, "signal": signal,
                      "confidence": round(conf, 2), "rationale": why})

    up = f["sma20"] > f["sma50"] and f["price"] > f["sma50"]
    view("trend follower", "bullish" if up else "bearish", 0.6,
         "20/50 averages and price agree on an uptrend" if up
         else "price/averages do not confirm an uptrend")
    stretch = f["price"] / f["sma20"] - 1
    if stretch > 0.08:
        view("mean reversion", "bearish", min(0.9, stretch * 5),
             f"price is {_pct(stretch)} above its 20-bar mean; expects a pullback")
    elif stretch < -0.08:
        view("mean reversion", "bullish", min(0.9, -stretch * 5),
             f"price is {_pct(stretch)} below its 20-bar mean; expects a bounce")
    else:
        view("mean reversion", "neutral", 0.4,
             f"price within {_pct(stretch)} of its 20-bar mean; no edge")
    if f["vol_ann"] > 0.9 or f["dd_from_90d_high"] < -0.25:
        view("risk manager", "bearish", 0.7,
             f"volatility {f['vol_ann']:.0%} / drawdown "
             f"{_pct(f['dd_from_90d_high'])} too high for full size")
    else:
        view("risk manager", "neutral", 0.5,
             f"volatility {f['vol_ann']:.0%} acceptable at fixed small size")
    m = f["mom90"]
    view("long-horizon momentum",
         "bullish" if m > 0.10 else "bearish" if m < -0.10 else "neutral",
         min(0.9, 0.4 + abs(m)), f"90-bar return {_pct(m)}")

    signals = {v["signal"] for v in views}
    counts = {s: sum(v["signal"] == s for v in views)
              for s in ("bullish", "neutral", "bearish")}
    consensus = max(counts, key=counts.get)
    debate_lean = {"bull": "bullish", "bear": "bearish"}.get(
        debate_out.get("lean", ""), "neutral")
    return {
        "views": views, "counts": counts, "consensus": consensus,
        "disagreement": len(signals) > 1,
        "disagreements": [f"{v['investor']} is {v['signal']}: {v['rationale']}"
                          for v in views if v["signal"] != consensus],
        "vs_debate": ("agrees with" if consensus == debate_lean else
                      "differs from") + f" the debate lean ({debate_out.get('lean')})",
        "method": "rule-based investor personas (stand-in); not ai-hedge-fund output",
    }


def summarise_views(views: list[dict], debate_lean: str | None) -> dict:
    """Consensus over the investors that formed a view; abstentions listed apart."""
    voting = [v for v in views if not v.get("abstained")]
    counts = {k: sum(v["signal"] == k for v in voting)
              for k in ("bullish", "neutral", "bearish")}
    consensus = max(counts, key=counts.get) if voting else "no view"
    lean = {"bull": "bullish", "bear": "bearish"}.get(debate_lean or "", "neutral")
    return {
        "counts": counts, "consensus": consensus,
        "disagreement": len({v["signal"] for v in voting}) > 1,
        "disagreements": [f"{v['investor']} is {v['signal']}: "
                          f"{(v.get('rationale') or '')[:200]}"
                          for v in voting if v["signal"] != consensus],
        "abstained": [v["investor"] for v in views if v.get("abstained")],
        "vs_debate": ("agrees with" if consensus == lean else "differs from")
                     + f" the debate lean ({debate_lean})",
    }


def second_opinion(idea: TradeIdea, md: MarketData, debate_res: StageResult,
                   st: SetupStatus, cfg: DeskConfig) -> StageResult:
    inputs = {"symbol": idea.symbol, "thesis": idea.thesis,
              "evidence_from": f"{DEBATE} ({debate_res.source})",
              "debate_lean": debate_res.outputs.get("lean")}
    if not debate_res.usable:
        return StageResult(SECOND_OPINION, st.repo.name, "waiting", st.repo.name,
                           inputs=inputs,
                           missing=["debate stage has no usable result"])
    if st.can_run:
        a = cfg.ai_hedge_fund
        ticker = a.ticker_map.get(idea.symbol, idea.symbol.split("/")[0])
        date = md.end.date().isoformat()
        cmd = [a.python, a.runner, "--ticker", ticker, "--date", date,
               "--agents", ",".join(a.agents)]
        if a.model:
            cmd += ["--model", a.model]
        inputs.update(ticker=ticker, date=date, command=" ".join(cmd))
        env = dict(os.environ)
        for k in a.proxy_injected_keys:
            env.setdefault(k, "injected-by-proxy")
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=a.timeout_s, env=env,
                               stdin=subprocess.DEVNULL)
            data = json.loads(p.stdout or "{}")
            views = data.get("views", [])
            if not views or all(v.get("abstained") for v in views):
                raise RuntimeError("no investor formed a view: "
                                   + "; ".join(data.get("errors", [])
                                               + [f"{v['investor']} abstained: "
                                                  f"{v['rationale'][:160]}"
                                                  for v in views])[:900])
            out = {"views": views, "errors": data.get("errors", []),
                   **summarise_views(views, debate_res.outputs.get("lean"))}
            return StageResult(SECOND_OPINION, st.repo.name, "done",
                               st.repo.name, inputs=inputs, outputs=out)
        except (OSError, subprocess.TimeoutExpired, RuntimeError,
                ValueError) as exc:
            note = f"ai-hedge-fund call failed: {type(exc).__name__}: {exc}"
            return _stand_in_or_wait(SECOND_OPINION, st, cfg, inputs,
                                     lambda: views_stand_in(md, debate_res.outputs),
                                     note)
    return _stand_in_or_wait(SECOND_OPINION, st, cfg, inputs,
                             lambda: views_stand_in(md, debate_res.outputs))


# ---------------------------------------------------------------- BACKTEST (freqtrade)
@dataclass
class RunStats:
    total_return: float
    max_drawdown: float
    trades: int
    exposure: float
    fills: list[dict]

    def to_dict(self) -> dict:
        return {"total_return": round(self.total_return, 6),
                "max_drawdown": round(self.max_drawdown, 6),
                "trades": self.trades, "exposure": round(self.exposure, 4),
                "fills": self.fills[-20:]}


def _signal(closes: list[float], fast: int, slow: int) -> int:
    if len(closes) < slow:
        return 0
    return 1 if sma(closes, fast) > sma(closes, slow) else 0


def _max_dd(curve: list[float]) -> float:
    peak, dd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        dd = max(dd, 1 - v / peak)
    return dd


def vector_backtest(md: MarketData, fast: int, slow: int,
                    fee_bps: float) -> RunStats:
    """Signal on close, filled at that same close: the classic optimistic test."""
    c = [b.close for b in md.bars]
    eq, curve, pos, trades, held, fills = 1.0, [1.0], 0, 0, 0, []
    fee = fee_bps / 1e4
    for t in range(len(c) - 1):
        sig = _signal(c[: t + 1], fast, slow)
        if sig != pos:
            eq *= 1 - fee
            trades += sig == 1
            fills.append({"ts": md.bars[t].ts.isoformat(),
                          "side": "buy" if sig else "sell", "price": c[t]})
            pos = sig
        if pos:
            eq *= c[t + 1] / c[t]
            held += 1
        curve.append(eq)
    return RunStats(eq - 1, _max_dd(curve), trades, held / max(1, len(c) - 1), fills)


def backtest(idea: TradeIdea, md: MarketData, st: SetupStatus,
             cfg: DeskConfig) -> StageResult:
    s = cfg.strategy
    inputs = {"market": idea.symbol, "exchange": idea.exchange,
              "data_source": md.source, "start": md.start.isoformat(),
              "end": md.end.isoformat(), "timeframe": md.timeframe,
              "settings": {"strategy": f"SMA cross {s.fast}/{s.slow} long-only",
                           "fee_bps": s.fee_bps}}
    ref = vector_backtest(md, s.fast, s.slow, s.fee_bps).to_dict()
    ref["label"] = "TEST: reference backtest on " + md.source + " data"
    if st.can_run:
        ft = cfg.freqtrade
        common = ["--config", ft.config]
        skipped = []
        for extra in ft.extra_configs:
            if Path(extra).exists():
                common += ["--config", extra]
            else:
                skipped.append(extra)
        if ft.userdir:
            common += ["--userdir", ft.userdir]
        tr = ft.timerange or (cfg.data.since.replace("-", "") + "-"
                              if cfg.data.since else "")
        cmd = [ft.bin, "backtesting", *common, "--strategy", ft.strategy,
               "--pairs", idea.symbol, "--timeframe", cfg.data.timeframe,
               "--export", "trades"]
        if tr:
            cmd += ["--timerange", tr]
        inputs["freqtrade_command"] = " ".join(cmd)
        if skipped:
            inputs["freqtrade_configs_skipped"] = skipped
        try:
            if ft.download_data:
                dl = [ft.bin, "download-data", *common, "--pairs", idea.symbol,
                      "--timeframes", cfg.data.timeframe]
                if tr:
                    dl += ["--timerange", tr]
                inputs["freqtrade_download"] = " ".join(dl)
                d = subprocess.run(dl, capture_output=True, text=True,
                                   timeout=ft.timeout_s)
                if d.returncode != 0:
                    raise RuntimeError("download-data exited "
                                       f"{d.returncode}: {(d.stdout + d.stderr)[-600:]}")
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=ft.timeout_s)
            if p.returncode != 0:
                raise RuntimeError(f"backtesting exited {p.returncode}: "
                                   f"{(p.stdout + p.stderr)[-600:]}")
            res = read_freqtrade_result(ft.userdir or "user_data", ft.strategy)
            out = {"reference": ref, "freqtrade": res,
                   "vs_reference": compare_runs(ref, res, cfg),
                   "label": "TEST: freqtrade backtest (dry run, not live)"}
            return StageResult(BACKTEST, st.repo.name, "done", st.repo.name,
                               inputs=inputs, outputs=out)
        except (OSError, subprocess.TimeoutExpired, RuntimeError, KeyError,
                ValueError) as exc:
            note = f"freqtrade did not complete: {type(exc).__name__}: {exc}"
        return _stand_in_or_wait(BACKTEST, st, cfg, inputs,
                                 lambda: {"reference": ref}, note)
    return _stand_in_or_wait(BACKTEST, st, cfg, inputs, lambda: {"reference": ref})


def read_freqtrade_result(userdir: str, strategy: str) -> dict:
    """Read the latest freqtrade backtest export (zip with one JSON)."""
    rdir = Path(userdir) / "backtest_results"
    latest = json.loads((rdir / ".last_result.json").read_text())["latest_backtest"]
    path = rdir / latest
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist()
                    if n.endswith(".json") and not n.endswith("_config.json"))
        s = json.loads(z.read(name))["strategy"][strategy]
    keys = ("backtest_start", "backtest_end", "pairlist", "timeframe",
            "total_trades", "wins", "losses", "profit_total", "profit_total_abs",
            "cagr", "max_drawdown_account", "market_change", "profit_factor",
            "sharpe", "sortino", "p_value", "starting_balance", "final_balance",
            "stake_currency")
    out = {k: s.get(k) for k in keys}
    out["result_file"] = str(path)
    out["trades"] = [{k: t.get(k) for k in ("open_date", "close_date",
                                            "open_rate", "close_rate",
                                            "profit_ratio", "exit_reason")}
                     for t in s.get("trades", [])]
    return out


def compare_runs(ref: dict, ft: dict, cfg: DeskConfig) -> dict:
    diff = (ft["profit_total"] or 0) - ref["total_return"]
    notes = []
    if abs(diff) * 100 >= cfg.replay.material_return_diff_pct:
        notes.append(f"freqtrade {_pct(ft['profit_total'])} vs desk reference "
                     f"{_pct(ref['total_return'])}: freqtrade fills at the next "
                     "candle's open; the reference fills at the signal close")
    if abs((ft["total_trades"] or 0) - ref["trades"]) > 1:
        notes.append(f"trade count {ref['trades']} (desk) vs "
                     f"{ft['total_trades']} (freqtrade)")
    return {"return_diff": round(diff, 6), "notes": notes}


# ---------------------------------------------------------------- REPLAY (nautilus_trader)
def event_replay(md: MarketData, fast: int, slow: int, fee_bps: float,
                 slippage_bps: float) -> RunStats:
    """Bars arrive one at a time. A decision made on a bar's close becomes an
    order that fills at the NEXT bar's open, with slippage and fees."""
    fee, slip = fee_bps / 1e4, slippage_bps / 1e4
    closes: list[float] = []
    cash, qty, pending, trades, held = 1.0, 0.0, 0, 0, 0
    curve, fills = [1.0], []
    for bar in md.bars:  # events strictly in time order
        if pending:
            if pending == 1 and qty == 0:
                px = bar.open * (1 + slip)
                qty = cash * (1 - fee) / px
                cash, trades = 0.0, trades + 1
                fills.append({"ts": bar.ts.isoformat(), "side": "buy", "price": px})
            elif pending == -1 and qty > 0:
                px = bar.open * (1 - slip)
                cash, qty = qty * px * (1 - fee), 0.0
                fills.append({"ts": bar.ts.isoformat(), "side": "sell", "price": px})
            pending = 0
        closes.append(bar.close)
        held += qty > 0
        curve.append(cash + qty * bar.close)
        sig = _signal(closes, fast, slow)
        if sig == 1 and qty == 0:
            pending = 1
        elif sig == 0 and qty > 0:
            pending = -1
    return RunStats(curve[-1] - 1, _max_dd(curve), trades,
                    held / max(1, len(md.bars)), fills)


def replay(idea: TradeIdea, md: MarketData, bt_res: StageResult,
           st: SetupStatus, cfg: DeskConfig) -> StageResult:
    s = cfg.strategy
    inputs = {"market": idea.symbol, "start": md.start.isoformat(),
              "end": md.end.isoformat(), "data_source": md.source,
              "settings": {"fill": "next bar open", "fee_bps": s.fee_bps,
                           "slippage_bps": s.slippage_bps,
                           "strategy": f"SMA cross {s.fast}/{s.slow} long-only"},
              "compared_with": f"{BACKTEST} ({bt_res.source})"}
    if not bt_res.usable:
        return StageResult(REPLAY, st.repo.name, "waiting", st.repo.name,
                           inputs=inputs, missing=["backtest has no result"])

    def run() -> dict:
        rp = event_replay(md, s.fast, s.slow, s.fee_bps, s.slippage_bps).to_dict()
        ref = bt_res.outputs["reference"]
        diff = rp["total_return"] - ref["total_return"]
        material = []
        if abs(diff) * 100 >= cfg.replay.material_return_diff_pct:
            material.append(f"return differs by {diff * 100:+.2f} pts "
                            f"(backtest {_pct(ref['total_return'])}, replay "
                            f"{_pct(rp['total_return'])}): next-open fills and "
                            "slippage cost what the backtest assumed was free")
        if abs(rp["trades"] - ref["trades"]) > 1:
            material.append(f"trade count {ref['trades']} vs {rp['trades']}")
        if rp["max_drawdown"] - ref["max_drawdown"] > 0.05:
            material.append(f"max drawdown deeper in replay "
                            f"({rp['max_drawdown']:.1%} vs {ref['max_drawdown']:.1%})")
        return {"replay": rp, "return_diff": round(diff, 6),
                "material_differences": material,
                "consistent": not material,
                "label": "TEST: event-ordered replay on " + md.source + " data",
                "method": "cody event-ordered stand-in; not nautilus_trader output"}

    return _stand_in_or_wait(REPLAY, st, cfg, inputs, run)


# ---------------------------------------------------------------- REVIEW
def review(debate_res: StageResult, views_res: StageResult,
           bt_res: StageResult, rp_res: StageResult, cfg: DeskConfig) -> dict:
    reasons, blockers = [], []
    for r in (debate_res, views_res, bt_res, rp_res):
        if not r.usable:
            blockers.append(f"{r.stage} is {r.status}")
        elif r.status == "stand_in":
            reasons.append(f"{r.stage} came from a stand-in, not {r.repo}")
    if blockers:
        return {"decision": "needs_data", "blockers": blockers,
                "notes": reasons, "at": datetime.now(timezone.utc).isoformat()}
    ref = bt_res.outputs["reference"]
    if ref["total_return"] < cfg.review.min_backtest_return:
        blockers.append(f"backtest return {_pct(ref['total_return'])} below "
                        f"minimum {_pct(cfg.review.min_backtest_return)}")
    if cfg.review.require_replay_consistency and not rp_res.outputs["consistent"]:
        blockers.append("replay differs materially from backtest")
    rp_ret = rp_res.outputs["replay"]["total_return"]
    if rp_ret < cfg.review.min_backtest_return:
        blockers.append(f"replay return {_pct(rp_ret)} below minimum")
    if views_res.outputs.get("consensus") == "bearish":
        blockers.append("investor consensus is bearish")
    if debate_res.outputs.get("lean") == "bear":
        blockers.append("debate leans bear")
    return {"decision": "reject" if blockers else "recommend_approval",
            "blockers": blockers, "notes": reasons,
            "operator_approval_required": True,
            "at": datetime.now(timezone.utc).isoformat()}


# ---------------------------------------------------------------- EXECUTION (hummingbot)
def execution(idea_id: str, idea: TradeIdea, md: MarketData, rev: dict,
              approved: bool, st: SetupStatus,
              cfg: DeskConfig) -> tuple[StageResult, dict | None]:
    e = cfg.execution
    inputs = {"idea_id": idea_id, "market": idea.symbol,
              "exchange": idea.exchange, "review": rev.get("decision"),
              "operator_approved": approved,
              "strategy": f"SMA cross {cfg.strategy.fast}/{cfg.strategy.slow}"}
    if not approved:
        why = ["operator approval: rerun with --approve " + idea_id]
        if rev.get("decision") != "recommend_approval":
            why.insert(0, f"review decision is {rev.get('decision')}: "
                          + "; ".join(rev.get("blockers", [])))
        return StageResult(EXECUTION, st.repo.name, "waiting", st.repo.name,
                           inputs=inputs, missing=why), None
    notional = min(e.paper_notional_usd, e.max_notional_usd)
    px = md.bars[-1].close * (1 + cfg.strategy.slippage_bps / 1e4)
    qty = notional / px
    fee = notional * cfg.strategy.fee_bps / 1e4
    entry = {
        "idea_id": idea_id, "exchange": idea.exchange, "market": idea.symbol,
        "side": "buy" if idea.side == "long" else "sell",
        "order": {"type": "market", "notional_usd": notional,
                  "submitted": datetime.now(timezone.utc).isoformat()},
        "fill": {"price": px, "qty": qty, "fee_usd": fee,
                 "ref_close": md.bars[-1].close, "data_source": md.source},
        "status": "filled", "mode": "paper", "venue": "cody paper book",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    missing = list(st.missing) + [
        "hummingbot live routing is not wired; this order went to the paper "
        "book. Live orders need the operator to configure the connector "
        "inside hummingbot and wire the hand-off."]
    return StageResult(EXECUTION, st.repo.name, "stand_in", STAND_IN,
                       inputs=inputs, outputs=entry, missing=missing), entry
