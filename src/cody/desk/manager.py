"""DESK MANAGER: routes each trade idea through the six repos, in order.

1. collect the idea   2. bull/bear debate        3. independent investor views
4. backtest + replay  5. record for review       6. route approved work to execution

Market data (ccxt) is fetched first because every later stage needs it.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Mapping

from . import stages
from .config import DeskConfig
from .data import fetch_ccxt, synthetic_market
from .record import DeskRecord, TradeIdea, now_iso
from .repos import (BACKTEST, CONNECT, DEBATE, EXECUTION, REPLAY,
                    SECOND_OPINION, SetupStatus, probe_all)

WORKFLOW = (CONNECT, DEBATE, SECOND_OPINION, BACKTEST, REPLAY, EXECUTION)


class DeskManager:
    def __init__(self, cfg: DeskConfig, env: Mapping[str, str] | None = None,
                 record: DeskRecord | None = None):
        self.cfg = cfg
        self.env = os.environ if env is None else env
        self.record = record or DeskRecord.load(cfg.record_path)

    # ------------------------------------------------------------ setup
    def setup(self) -> list[SetupStatus]:
        env = dict(self.env)
        for k in self.cfg.ai_hedge_fund.proxy_injected_keys:
            env.setdefault(k, "injected-by-proxy")
        statuses = probe_all(env, {"freqtrade": self.cfg.freqtrade_missing()},
                             {"freqtrade": self.cfg.freqtrade.bin,
                              "ai_hedge_fund": self.cfg.ai_hedge_fund.python,
                              "tradingagents": self.cfg.tradingagents.bin})
        self.record.set_repos([s.to_dict() for s in statuses])
        return statuses

    @staticmethod
    def checklist(statuses: list[SetupStatus]) -> list[str]:
        items = []
        for s in statuses:
            for m in s.missing:
                items.append(f"[{s.repo.name} / {s.repo.stage}] {m}")
            if not s.repo.wired:
                items.append(f"[{s.repo.name} / {s.repo.stage}] adapter not "
                             f"wired in this desk: {s.repo.notes}")
        items.append("[desk] markets: TradingAgents and ai-hedge-fund research "
                     "equities; ccxt/hummingbot trade crypto. Pick tickers both "
                     "sides cover, or map them in tradingagents.ticker_map.")
        items.append("[desk] approve execution per idea with --approve <idea_id>; "
                     "nothing routes to execution without it.")
        return items

    # ------------------------------------------------------------ workflow
    def run(self, idea: TradeIdea, approve: bool = False) -> str:
        statuses = {s.repo.stage: s for s in self.setup()}
        iid = self.record.add_idea(idea)                        # 1. collect

        conn, md = stages.connect(idea, statuses[CONNECT], self.cfg)
        self.record.put_stage(iid, conn)

        deb = stages.debate(idea, md, statuses[DEBATE], self.cfg)   # 2.
        self.record.put_stage(iid, deb)

        views = stages.second_opinion(idea, md, deb,                # 3.
                                      statuses[SECOND_OPINION], self.cfg)
        self.record.put_stage(iid, views)

        bt = stages.backtest(idea, md, statuses[BACKTEST], self.cfg)  # 4.
        self.record.put_stage(iid, bt)
        rp = stages.replay(idea, md, bt, statuses[REPLAY], self.cfg)
        self.record.put_stage(iid, rp)

        rev = stages.review(deb, views, bt, rp, self.cfg)           # 5.
        self.record.put_review(iid, rev)

        ex, entry = stages.execution(iid, idea, md, rev, approve,   # 6.
                                     statuses[EXECUTION], self.cfg)
        self.record.put_stage(iid, ex)
        if entry:
            self.record.add_execution(entry)
        self.record.save()
        return iid

    def test_run(self) -> tuple[str, dict]:
        si = self.cfg.sample_idea
        idea = TradeIdea(si.symbol, si.exchange, si.thesis, si.side,
                         list(si.sources), submitted_by="desk test run")
        iid = self.run(idea, approve=False)
        stages_ = self.record.data["ideas"][iid]["stages"]
        worked, missing_conn, operator = [], [], []
        for name in WORKFLOW:
            r = stages_.get(name, {})
            if r.get("status") == "done":
                worked.append(f"{name}: ran on {r['source']}")
            elif r.get("status") == "stand_in":
                worked.append(f"{name}: flow OK via stand-in")
                missing_conn.append(f"{name} -> {r['repo']} not connected")
            elif r.get("status") == "waiting":
                missing_conn.append(f"{name} -> {r['repo']} waiting")
            for m in r.get("missing", []):
                if "approval" in m or "operator" in m:
                    operator.append(f"{name}: {m}")
        handoffs = {
            "analysts -> investor review": stages_[SECOND_OPINION]["status"] != "waiting",
            "strategy -> backtest": stages_[BACKTEST]["status"] != "waiting",
            "strategy -> replay": stages_[REPLAY]["status"] != "waiting",
        }
        summary = {"idea_id": iid, "handoffs": handoffs, "worked": worked,
                   "missing_connections": missing_conn,
                   "operator_actions": operator, "at": now_iso()}
        self.record.data.setdefault("test_runs", []).append(summary)
        self.record.save()
        return iid, summary

    # ------------------------------------------------------------ daily report
    def _mark(self, exchange: str, symbol: str) -> tuple[float, str]:
        st = {s.repo.stage: s for s in probe_all(self.env)}[CONNECT]
        if st.can_run and self.cfg.data.use_ccxt:
            try:
                md = fetch_ccxt(exchange, symbol, self.cfg.data.timeframe, 3,
                                self.cfg.data.public_api_url)
                return md.bars[-1].close, "ccxt"
            except Exception:
                pass
        md = synthetic_market(exchange, symbol, self.cfg.data.days,
                              self.cfg.data.seed)
        return md.bars[-1].close, "synthetic"

    def daily_line(self, hours: int = 24, now: datetime | None = None) -> str:
        end = now or datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        execs = [e for e in self.record.data["executions"]
                 if start <= datetime.fromisoformat(e["at"]) <= end]
        pnl, parts = 0.0, []
        modes = {e["mode"] for e in execs}
        for e in execs:
            mark, src = self._mark(e["exchange"], e["market"])
            f = e["fill"]
            if src != f.get("data_source"):
                parts.append({"idea_id": e["idea_id"], "market": e["market"],
                              "mode": e["mode"], "pnl_usd": None,
                              "excluded": f"filled on {f.get('data_source')} "
                                          f"prices, mark is {src}"})
                continue
            sign = 1 if e["side"] == "buy" else -1
            p = sign * (mark - f["price"]) * f["qty"] - f["fee_usd"]
            pnl += p
            parts.append({"idea_id": e["idea_id"], "market": e["market"],
                          "mode": e["mode"], "fill": f["price"], "mark": mark,
                          "mark_source": src, "pnl_usd": round(p, 2)})
        tests = []
        for iid, item in self.record.data["ideas"].items():
            rp = item["stages"].get(REPLAY)
            if rp and rp.get("outputs") and start <= datetime.fromisoformat(rp["at"]) <= end:
                bt_r = item["stages"][BACKTEST]["outputs"]["reference"]["total_return"]
                rp_r = rp["outputs"]["replay"]["total_return"]
                tests.append({"idea_id": iid, "market": item["idea"]["symbol"],
                              "backtest": bt_r, "replay": rp_r,
                              "data": rp["inputs"]["data_source"]})
        skipped = sum(1 for x in parts if x.get("pnl_usd") is None)
        if not execs or modes == {"paper"}:
            label = "SIMULATION"
        elif modes == {"live"}:
            label = "LIVE"
        else:
            label = "MIXED (simulation + live)"
        test_txt = ", ".join(f"{t['market']} bt {t['backtest'] * 100:+.1f}% / "
                             f"replay {t['replay'] * 100:+.1f}% [{t['data']}]"
                             for t in tests[-3:]) or "none"
        line = (f"P&L {start:%Y-%m-%d %H:%M}→{end:%Y-%m-%d %H:%M} UTC | {label} | "
                f"desk {pnl:+,.2f} USD on {len(execs)} fill(s)"
                + (f" ({skipped} excluded: price source changed)" if skipped else "")
                + f" | tests: {test_txt} | "
                f"record: {self.record.path}")
        self.record.data.setdefault("daily_reports", []).append({
            "at": now_iso(), "line": line, "period_start": start.isoformat(),
            "period_end": end.isoformat(), "mode": label,
            "components": {"executions": parts, "tests": tests}})
        self.record.save()
        return line

    # ------------------------------------------------------------ startup view
    def startup_view(self, idea_id: str) -> str:
        item = self.record.data["ideas"][idea_id]
        st = item["stages"]
        out = ["TRADING DESK", "=" * 72]
        for r in self.record.data["desk"]["repos"]:
            out.append(f"  {r['repo']:16} {r['stage']:15} {r['status']}")
        idea = item["idea"]
        out += ["", f"IDEA {idea_id}: {idea['side']} {idea['symbol']} on "
                f"{idea['exchange']} — {idea['thesis']}", "-" * 72]
        d = st[DEBATE].get("outputs") or {}
        out.append(f"BULL CASE ({st[DEBATE]['source']})")
        out += [f"  + {x}" for x in d.get("bull_case", [])[:5]]
        out.append("BEAR CASE")
        out += [f"  - {x}" for x in d.get("bear_case", [])[:5]]
        if d.get("strongest_objection"):
            out.append(f"  strongest objection: {d['strongest_objection']}")
        v = st[SECOND_OPINION].get("outputs") or {}
        out.append(f"INDEPENDENT VIEWS ({st[SECOND_OPINION]['source']})")
        for x in v.get("views", []):
            score = (f"{x['conviction']:+.2f}" if "conviction" in x
                     else f"{x.get('confidence', 0.0):.2f}")
            tag = " (abstained)" if x.get("abstained") else ""
            out.append(f"  {x['investor']:22} {x['signal']:8} "
                       f"{score:>5}  {(x.get('rationale') or '')[:110]}{tag}")
        if v:
            out.append(f"  consensus {v['consensus']}; {v['vs_debate']}")
        bto = st[BACKTEST].get("outputs") or {}
        bt = bto.get("reference")
        ftr = bto.get("freqtrade")
        rp = st[REPLAY].get("outputs") or {}
        out.append(f"TEST RESULTS (simulation; data: {st[CONNECT]['outputs'].get('source', '?')})")
        if ftr:
            out.append(f"  freqtrade: {ftr['profit_total'] * 100:+.2f}%  maxDD "
                       f"{ftr['max_drawdown_account']:.1%}  trades "
                       f"{ftr['total_trades']} ({ftr['wins']}W/{ftr['losses']}L)  "
                       f"{ftr['backtest_start'][:10]}→{ftr['backtest_end'][:10]}  "
                       f"market {ftr['market_change'] * 100:+.1f}%  "
                       f"p-value {ftr['p_value']:.2f}")
            out += [f"  ! {n}" for n in bto["vs_reference"]["notes"]]
        if bt:
            out.append(f"  reference: {bt['total_return'] * 100:+.2f}%  maxDD "
                       f"{bt['max_drawdown']:.1%}  trades {bt['trades']}  "
                       "(desk, fills at signal close)")
        if rp:
            r = rp["replay"]
            out.append(f"  replay   : {r['total_return'] * 100:+.2f}%  maxDD "
                       f"{r['max_drawdown']:.1%}  trades {r['trades']}  "
                       "(desk, next-open fills + slippage)")
            out += [f"  ! {m}" for m in rp["material_differences"]] or \
                   ["  no material differences"]
        rev = item["review"] or {}
        out.append(f"REVIEW: {rev.get('decision')}"
                   + (" — " + "; ".join(rev["blockers"]) if rev.get("blockers") else ""))
        ex = st[EXECUTION]
        out.append(f"EXECUTION: {ex['status']}"
                   + (f" — {ex['outputs']['status']} {ex['outputs']['mode']}"
                      if ex.get("outputs") else ""))
        for m in ex.get("missing", [])[:2]:
            out.append(f"  needs: {m}")
        out.append("=" * 72)
        return "\n".join(out)
