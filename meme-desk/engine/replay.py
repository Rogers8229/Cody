"""`desk replay --from --to`: run the whole Lane A pipeline, Bot doubles included, over recorded hourly bars, so any
rule change can be tested on real past days. Runs in a sandbox DESK_HOME; never touches the live database.
Uses the REAL strategy book (most setups REJECT), so most replays show "nothing worth trading" - by design."""
from __future__ import annotations

import os
from pathlib import Path

from .util import parse_ts


def run(data_dir: str, frm: str, to: str) -> dict:
    from . import db, sim
    from .evidence import load_bars
    live_home = os.environ.get("DESK_HOME")
    m = sim.Market.__new__(sim.Market)
    m.bars = {}
    for s in sim.SYMS + ["BTC/USD", "SOL/USD"]:
        f = Path(data_dir) / f"{s.replace('/', '_')}.json"
        m.bars[s] = load_bars(f) if f.exists() else []
    t0, t1 = parse_ts(frm), parse_ts(to)
    d = sim.Desk("replay", market=m, clock=t0, force_pass=False)
    try:
        hours = 0
        funnel = {"seen": 0, "gated": 0, "late": 0, "watch": 0, "cases": 0, "triggers": 0}
        from . import killswitch, ops, pipeline
        while sim.now_() < t1:
            sim.advance_hour()
            db.del_state("due:laneA")
            db.set_state("due:laneB", sim.iso(sim.now_()))
            killswitch.check()
            out = ops.iteration()
            d.deliver()
            for k in funnel:
                funnel[k] += (out.get("laneA") or {}).get(k, 0) if isinstance(out.get("laneA"), dict) else 0
            hours += 1
        from . import reports
        return {"label": "BACKTEST (replay)", "from": frm, "to": to, "hours": hours, "funnel": funnel,
                "closed_trades": reports.closed_since(24 * 3650), "transcript_tail": d.lines[-40:],
                "note": "uses the real strategy book; setups that REJECT never reach the court"}
    finally:
        d.close()
        if live_home:
            os.environ["DESK_HOME"] = live_home
        db.reset_connection()

