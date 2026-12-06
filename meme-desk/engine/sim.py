"""Simulations with Bot doubles: scripted stand-ins for every seat that call the REAL `desk` CLI (engine.cli.main)
on replayed synthetic market data, through the real pipeline, court, kill switch, execution and ledger.

SIMULATION ONLY: evidence for `breakout_retest` is forced to PASS in the sandbox DB so the plumbing can be
exercised (the real Lane A exam REJECTED every setup). Webhooks go to an in-process fake transport; the venue is the
in-memory Fake broker (or virtual fills). Nothing here touches the network.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import math
import os
import shutil
import tempfile
from pathlib import Path

from . import broker, db, net
from .util import UTC, code_root, iso, set_now

SEATS = ["CHIEF", "HOUND", "TRACKER", "PULSE", "CATALYST", "INSPECTOR", "PARANOID", "QUANT", "RISK", "JUDGE", "EXIT",
         "SCRIBE", "AUDITOR", "COACH", "OPS"]
SYMS = ["DOGE/USD", "SHIB/USD", "PEPE/USD", "TRUMP/USD", "BONK/USD", "WIF/USD"]


def now_():
    from .util import now
    return now()


def advance_hour():
    set_now(now_() + dt.timedelta(hours=1))


class Market:
    """Deterministic hourly bars. DOGE gets a scripted breakout; the others stay quiet; BTC trends calmly."""

    def __init__(self, start: dt.datetime, hours: int = 1080):
        self.bars: dict[str, list[dict]] = {}
        for s in SYMS + ["BTC/USD", "SOL/USD"]:
            base = {"BTC/USD": 60000.0, "SOL/USD": 150.0}.get(s, 0.10)
            rows = []
            for k in range(hours):
                t = start + dt.timedelta(hours=k)
                if s in ("BTC/USD", "SOL/USD"):
                    c = base * (1 + 0.00025 * k) * (1 + 0.0006 * math.sin(k / 2.0))
                else:
                    c = base * (1 + 0.002 * math.sin(k / 3.0))
                rows.append({"t": iso(t), "o": c, "h": c * 1.001, "l": c * 0.999, "c": c, "v": 1000.0})
            self.bars[s] = rows

    def add(self, symbol, o, h, l, c, v=1000.0):
        last = self.bars[symbol][-1]
        t = iso(dt.datetime.fromisoformat(last["t"].replace("Z", "+00:00")) + dt.timedelta(hours=1))
        self.bars[symbol].append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v})

    def quiet_hour(self):
        for s in list(self.bars):
            if s == "DOGE/USD":
                continue
            b = self.bars[s][-1]
            k = len(self.bars[s])
            if s in ("BTC/USD", "SOL/USD"):
                c = b["c"] * 1.00025 * (1 + 0.0006 * math.sin(k / 2.0)) / (1 + 0.0006 * math.sin((k - 1) / 2.0))
            else:
                c = 0.10 * (1 + 0.002 * math.sin(k / 3.0))
            self.add(s, c, c * 1.001, c * 0.999, c)

    def closed(self, s):
        """Bars closed at the frozen clock (no lookahead in replays of recorded data)."""
        from .util import now
        cut = iso(now() - dt.timedelta(hours=1))
        return [b for b in self.bars[s] if b["t"] <= cut]

    def last(self, s):
        c = self.closed(s)
        return c[-1]["c"] if c else self.bars[s][0]["o"]

    def level(self, s, lookback=20):
        return max(b["h"] for b in self.closed(s)[-lookback:])


class SimData:
    """pipeline.LaneAData stand-in: bars up to the frozen clock, quotes and depth from the last close."""

    def __init__(self, m: Market, desk):
        self.m, self.desk = m, desk

    def bars(self, s):
        return self.m.closed(s)

    def quotes(self, syms):
        from .util import now
        out = {}
        for s in syms:
            c = self.m.last(s)
            out[s] = {"bid": c * 0.9985, "ask": c * 1.0015, "t": iso(now()), "fetched_at": iso(now())}
        return out

    def last_minute_close(self, s):
        from .util import now
        return self.m.last(s), iso(now())

    def depth(self, s):
        from .util import now
        return 1_000_000.0, iso(now())


class SimPrices:
    def __init__(self, m):
        self.m = m

    def lane_a(self, syms):
        from .util import now
        return {s: {"bid": self.m.last(s) * 0.9985, "ask": self.m.last(s) * 1.0015, "t": iso(now())} for s in syms}

    def lane_a_last_close(self, s):
        return self.m.last(s)

    def lane_b(self, mint, qty):
        return None


class SimQuotes:
    def __init__(self, m):
        self.m = m

    def book(self, s):
        c = self.m.last(s)
        return {"bids": [(c * 0.9985, 1e9)], "asks": [(c * 1.0015, 1e9)], "t": "sim"}


class Desk:
    """A sandboxed desk: temp DESK_HOME, frozen clock, fake webhooks, fake venue, Bot doubles."""

    def __init__(self, name: str, policy: dict | None = None, venue: str = "fake", offline: set | None = None,
                 market: "Market | None" = None, clock: dt.datetime | None = None, force_pass: bool = True):
        from . import execution, exits, pipeline, settle
        self.name = name
        self.tmp = tempfile.mkdtemp(prefix=f"sim-{name}-")
        os.environ["DESK_HOME"] = self.tmp
        os.environ.pop("DESK_CODE_ROOT", None)
        db.reset_connection()
        self.start = dt.datetime(2026, 11, 1, tzinfo=UTC)
        self.m = market or Market(self.start)
        set_now(clock or (self.start + dt.timedelta(hours=len(self.m.bars["DOGE/USD"]))))
        self.lines: list[str] = []
        self.queue: list[dict] = []
        self.offline = offline or set()
        self.policy = {"PARANOID": "YES", "INSPECTOR": "YES", "JUDGE": "approve", "HOUND": "pitch", "EXIT": "hold"}
        self.policy.update(policy or {})
        for s in SEATS:
            os.environ[f"WEBHOOK_{s}_URL"] = f"https://hooks.sim.test/{s.lower()}"
            os.environ[f"WEBHOOK_{s}_KEY"] = f"simkey-{s.lower()}-000000"
        for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ANTHROPIC_API_KEY", "ALPACA_PAPER_KEY_ID"):
            os.environ.pop(k, None)
        self._old_transport = net.TRANSPORT
        net.TRANSPORT = self._transport
        self.fake = broker.Fake(price_fn=lambda s: self.m.last(s), auto_fill_limits=True) if venue == "fake" else None
        broker.set_fake(self.fake)
        pipeline.DATA = SimData(self.m, self)
        exits.PRICES = SimPrices(self.m)
        execution.QUOTES = SimQuotes(self.m)
        settle.BARS = type("B", (), {"lane_a": lambda _s, sym, start: [b for b in self.m.bars[sym] if b["t"] >= start],
                                     "lane_b": lambda _s, mint, start: []})()
        from . import integrity, limits
        limits.seed_if_first_start()
        integrity.record("OPS")
        if not force_pass:
            from . import evidence
            evidence.seed_book_if_empty()
        else:
            db.set_state("strategy_book", {"breakout_retest": {
                "status": "PASS", "label": "SIMULATION-FORCED (real exam: REJECT)", "regime_rule": "none",
                "version": "1", "n": 60, "median_r": 0.4, "worst_r": -1.3, "ev_2x": 0.22, "oos_pf": 1.5,
                "t1_rate": 0.45, "mc_worst5_dd": 0.08, "mae_med": -0.6, "mfe_med": 1.4, "why": []}})
        self.log("SIM", f"sandbox {self.tmp}; clock {iso(self._now())}; venue {venue}; policy {self.policy}")

    # ---------------------------------------------------------------- plumbing
    def _now(self):
        from .util import now
        return now()

    def log(self, who, text):
        self.lines.append(f"[{self._now().strftime('%m-%d %H:%M')}] {who}: {text}")

    def _transport(self, method, url, headers, body, timeout):
        host = url.split("/")[2]
        if host == "hooks.sim.test":
            seat = url.rsplit("/", 1)[1].upper()
            payload = json.loads(body.decode()) if body else {}
            if seat in self.offline:
                self.log("WEBHOOK", f"{payload.get('event')} -> {seat}: HTTP 503 (Bot offline)")
                return net.Response(503, b"")
            self.log("WEBHOOK", f"{payload.get('event')} -> {seat} ({payload.get('summary')})")
            self.queue.append({"seat": seat, **payload})
            return net.Response(200, b"{}")
        raise ConnectionError(f"simulation has no network ({host})")

    def desk(self, seat, *args) -> dict:
        from . import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["--as", seat, *args])
        try:
            res = json.loads(buf.getvalue())
        except ValueError:
            res = {"raw": buf.getvalue()}
        short = json.dumps(res, default=str)
        self.log(seat, f"$ desk {' '.join(args)[:140]}  ->  {short[:260]}")
        return res

    def close(self):
        net.TRANSPORT = self._old_transport
        broker.set_fake(None)
        set_now(None)
        db.reset_connection()
        for s in SEATS:
            os.environ.pop(f"WEBHOOK_{s}_URL", None)
            os.environ.pop(f"WEBHOOK_{s}_KEY", None)

    # ---------------------------------------------------------------- the clock
    def hour(self, doge_bar=None, runs=2):
        """Advance one hour: append the next bar, run the kill switch and the Engine, deliver webhooks."""
        from . import killswitch, ops
        if doge_bar:
            self.m.add("DOGE/USD", *doge_bar)
        else:
            c = self.m.last("DOGE/USD")
            self.m.add("DOGE/USD", c, c * 1.001, c * 0.999, c)
        self.m.quiet_hour()
        set_now(self._now() + dt.timedelta(hours=1))
        db.set_state("due:laneA", None)
        db.del_state("due:laneA")
        db.set_state("due:laneB", iso(self._now()))  # no Lane B network in sims
        for _ in range(runs):
            killswitch.check()
            out = ops.iteration()
            if out.get("laneA") and any(out["laneA"].get(k) for k in ("seen", "cases", "triggers")):
                self.log("ENGINE", f"Lane A scan: {out['laneA']}")
            if out.get("manage"):
                for pid, acts in out["manage"].items():
                    if acts:
                        self.log("ENGINE", f"manage {pid}: {acts}")
            self.deliver()

    def minutes(self, n):
        from . import killswitch, ops
        set_now(self._now() + dt.timedelta(minutes=n))
        killswitch.check()
        ops.iteration()
        self.deliver()

    # ---------------------------------------------------------------- the Bot doubles
    def deliver(self):
        while self.queue:
            ev = self.queue.pop(0)
            getattr(self, f"_bot_{ev['seat'].lower()}", self._bot_default)(ev)

    def _bot_default(self, ev):
        self.log(ev["seat"], f"woke on {ev['event']} {ev['id']}: nothing to do")

    def _bot_hound(self, ev):
        if self.policy["HOUND"] != "pitch":
            self.log("HOUND", "silent (no pitch)")
            return
        self.desk("HOUND", "case", "show", ev["id"])
        self.desk("HOUND", "pitch", ev["id"], "--narrative", "dog", "--stage", "rising", "--text",
                  "DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. This is moving. Look now.",
                  "--source", "alpaca bars 1H (receipt: case gates)")

    def _review(self, seat, ev):
        pol = self.policy.get(seat, "YES")
        if pol == "silent":
            self.log(seat, "silent (no vote)")
            return
        self.desk(seat, "case", "show", ev["id"])
        if pol == "YES":
            post = f"{seat}: YES on {ev['id']}. Strongest risk: memes move together; exit depth checked."
            self.desk(seat, "vote", ev["id"], "--vote", "YES", "--confidence", "0.42", "--reason",
                      "gates clean, exit deep enough for our size, not late", "--risk",
                      "crowded dog-coin trade could unwind with BTC", "--post", post)
        else:
            post = f"{seat}: NO on {ev['id']}. Who is selling to you here? Paid promotion seen."
            self.desk(seat, "vote", ev["id"], "--vote", "NO", "--confidence", "0.2", "--reason",
                      "paid promotion and crowding: exit too thin if it turns", "--source",
                      "dexscreener paid orders (receipt in case file)", "--post", post)

    def _bot_paranoid(self, ev):
        self._review("PARANOID", ev)

    def _bot_inspector(self, ev):
        self._review("INSPECTOR", ev)

    def _bot_judge(self, ev):
        c = self.desk("JUDGE", "case", "show", ev["id"])
        bots = [v["seat"] for v in c.get("votes", []) if v["filed_by"] == "BOT" and v["vote"] == "YES"]
        if self.policy["JUDGE"] == "approve":
            self.desk("JUDGE", "judge", ev["id"], "approve", "--reason",
                      "all required votes present and on time; YES posts match COURT; finder did not vote",
                      "--confirmed", ",".join(bots))
        else:
            self.desk("JUDGE", "judge", ev["id"], "reject", "--reason", "procedure: missing receipt")

    def _bot_exit(self, ev):
        pos = self.desk("EXIT", "position", "list")
        if self.policy["EXIT"] == "early" and isinstance(pos, list) and pos:
            pid = pos[0]["id"]
            self.desk("EXIT", "tighten", pid, "--stop", "0.0001", "--reason", "try to widen", "--source",
                      "test: widening must be refused")
            self.desk("EXIT", "exit", pid, "--reason", "thesis weakening: volume faded after T1",
                      "--source", "alpaca 1H bars, last 3 closes")

    def _bot_coach(self, ev):
        self.desk("COACH", "rules", "propose", "--text", "Skip breakout_retest when the breakout bar's volume is "
                  "under 3x average", "--because", "loss came on a 2.1x-volume breakout (1 case: hypothesis)",
                  "--test", "test_rule_volume_3x", "--from-trade", ev["id"])

    def _bot_ops(self, ev):
        self.desk("OPS", "integrity")

    def _bot_auditor(self, ev):
        self.desk("AUDITOR", "audit", "reconcile")

    def _bot_risk(self, ev):
        self.desk("RISK", "report", "risk")

    def morning_routines(self):
        """The scheduled seats doing their daily jobs through the real CLI."""
        self.desk("CATALYST", "intel", "add", "catalyst", "--json",
                  json.dumps({"event": "CPI", "at": "2026-12-10T13:30:00Z", "source": "bls.gov CPI schedule"}))
        self.desk("PULSE", "intel", "add", "note", "--json",
                  json.dumps({"text": "dog narrative heat rising; no paid promo seen on DOGE", "source": "X search"}))
        self.desk("TRACKER", "intel", "add", "wallet", "--json", json.dumps(
            {"address": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM", "label": "candidate trader",
             "months_history": 7, "closed_positions": 55, "realized_pnl_usd": 1200, "max_trade_share": 0.2,
             "beat_sol": True, "category": "trader", "source": "solscan history"}))
        self.desk("QUANT", "evidence", "--setup", "breakout_retest")
        self.desk("RISK", "report", "risk")
        self.desk("CHIEF", "status")
        rep = self.desk("SCRIBE", "report", "morning")
        p = Path(self.tmp) / "brief.txt"
        p.write_text(f"{rep.get('text', '')}\nOne thing to watch: CPI on the calendar.")
        self.desk("SCRIBE", "report", "check", "--text-file", str(p), "--against", "morning")
        p.write_text("Desk is up 12% this week.")
        self.desk("SCRIBE", "report", "check", "--text-file", str(p), "--against", "morning")
        self.desk("AUDITOR", "audit", "reconcile")
        self.desk("OPS", "integrity")

    def breakout(self):
        lvl = self.m.level("DOGE/USD")
        self.lvl = lvl
        self.log("MARKET", f"DOGE breaks its 20-bar high {lvl:.5f} on 5x volume (first pump: never bought)")
        self.hour((lvl * 1.02, lvl * 1.05, lvl * 1.004, lvl * 1.045, 5000.0))

    def drift(self):
        lvl = self.lvl
        self.hour((lvl * 1.045, lvl * 1.06, lvl * 1.03, lvl * 1.05, 1500.0))

    def retest(self):
        lvl = self.lvl
        self.log("MARKET", "pullback to the level that holds (retest bar)")
        self.hour((lvl * 1.04, lvl * 1.045, lvl * 1.0015, lvl * 1.015, 1500.0))

    def to_price(self, px, label):
        self.log("MARKET", label)
        c = self.m.last("DOGE/USD")
        self.hour((c, max(c, px) * 1.001, min(c, px) * 0.999, px, 1500.0))

    def transcript(self) -> str:
        return "\n".join(self.lines)


# ---------------------------------------------------------------------------- scenarios

def _pos(d):
    from . import paper
    ids = paper.open_positions("A")
    return ids[0] if ids else None


def scenario_approve():
    d = Desk("approve")
    try:
        d.morning_routines()
        d.breakout()
        d.drift()
        d.retest()
        d.hour()
        from . import paper
        pid = (db.one("SELECT id FROM positions") or {"id": None})["id"]
        if pid:
            p = paper.position(pid)
            d.log("LEDGER", f"position {pid}: qty {p['qty']:.2f} entry {p['entry']:.5f} stop {p['current_stop']:.5f} "
                            f"T1 {p['t1']:.5f} T2 {p['t2']:.5f}")
            d.to_price(p["t1"] * 1.003, "rally through T1")
            d.to_price(p["t2"] * 1.004, "rally through T2")
            p = paper.position(pid)
            d.log("LEDGER", f"closed={p['closed']} pnl ${p['pnl_usd']:.2f} R={paper.position_r(pid):+.2f} (PAPER)")
        d.desk("SCRIBE", "report", "close")
        d.desk("AUDITOR", "audit", "reconcile")
        return d.transcript(), d
    finally:
        d.close()


def scenario_veto():
    d = Desk("veto", policy={"PARANOID": "NO"})
    try:
        d.breakout()
        d.drift()
        d.retest()
        d.desk("CHIEF", "case", "list")
        d.desk("RISK", "ticket", "list")
        return d.transcript(), d
    finally:
        d.close()


def scenario_deadline_miss():
    d = Desk("deadline", policy={"PARANOID": "silent"})
    try:
        d.breakout()
        d.minutes(30)
        d.minutes(35)
        d.desk("JUDGE", "case", "list")
        return d.transcript(), d
    finally:
        d.close()


def scenario_bot_offline():
    d = Desk("offline", offline={"PARANOID"})
    try:
        d.breakout()
        d.minutes(11)
        d.minutes(55)
        d.desk("CHIEF", "case", "list")
        d.desk("OPS", "bot", "online", "PARANOID")
        return d.transcript(), d
    finally:
        d.close()


def scenario_exit_early():
    d = Desk("exit-early", policy={"EXIT": "early"})
    try:
        d.breakout()
        d.drift()
        d.retest()
        d.hour()
        from . import paper
        pid = (db.one("SELECT id FROM positions") or {"id": None})["id"]
        if pid:
            d.to_price(paper.position(pid)["t1"] * 1.003, "rally through T1 (EXIT is woken)")
            p = paper.position(pid)
            d.log("LEDGER", f"closed={p['closed']} pnl ${p['pnl_usd']:.2f} (PAPER)")
        return d.transcript(), d
    finally:
        d.close()


def scenario_hard_kill():
    d = Desk("hard-kill")
    try:
        d.breakout()
        d.drift()
        d.retest()
        d.hour()
        d.desk("RISK", "ticket", "list")
        d.desk("RISK", "stop", "--reason", "drill: correlated dump across the book")
        d.desk("CHIEF", "status")
        from . import alerts
        d.log("OWNER", "Telegram: RESUME")
        res = alerts.handle("RESUME")
        d.log("ENGINE", f"RESUME handled: {res}")
        d.desk("CHIEF", "status")
        return d.transcript(), d
    finally:
        d.close()


def scenario_downtime_settle():
    d = Desk("downtime", venue="virtual")
    try:
        d.breakout()
        d.drift()
        d.retest()
        lvl = d.lvl
        d.log("MARKET", "a small dip lets the resting limit fill at a live quote (virtual venue: no chasing)")
        d.hour((lvl * 1.014, lvl * 1.016, lvl * 1.008, lvl * 1.012, 1200.0))
        from . import paper, settle
        pid = (db.one("SELECT id FROM positions") or {"id": None})["id"]
        if not pid:
            d.log("SIM", "no position opened")
            return d.transcript(), d
        p = paper.position(pid)
        d.log("LEDGER", f"virtual position {pid} entry {p['entry']:.5f} stop {p['current_stop']:.5f}")
        d.log("SIM", "computer goes down for 5 hours (no Engine, no kill switch)")
        stop = p["current_stop"]
        for k in range(5):
            c = d.m.last("DOGE/USD")
            if k == 3:  # a gap straight through the stop while the desk is down
                o = stop * 0.97
                d.m.add("DOGE/USD", o, o * 1.002, o * 0.99, o * 1.001)
            else:
                d.m.add("DOGE/USD", c, c * 1.001, c * 0.999, c)
            d.m.quiet_hour()
        set_now(d._now() + dt.timedelta(hours=5))
        res = settle.after_downtime()
        d.log("ENGINE", f"settle after downtime: {json.dumps(res, default=str)[:400]}")
        p = paper.position(pid)
        d.log("LEDGER", f"closed={p['closed']} pnl ${p['pnl_usd']:.2f} R={paper.position_r(pid):+.2f}: filled at the "
                        f"gap open {stop * 0.97:.5f}, not at the stop {stop:.5f}")
        return d.transcript(), d
    finally:
        d.close()


def scenario_tampered_file():
    d = Desk("tamper")
    copy = Path(tempfile.mkdtemp(prefix="sim-code-")) / "meme-desk"
    try:
        shutil.copytree(code_root(), copy, ignore=shutil.ignore_patterns(".venv", ".git", "runtime", "__pycache__",
                                                                          "dist", "*.db"))
        os.environ["DESK_CODE_ROOT"] = str(copy)
        from . import integrity, killswitch
        d.desk("OPS", "integrity", "record")
        d.desk("AUDITOR", "integrity")
        d.log("SIM", "a Bot 'helpfully' edits engine/risk.py on the shared computer")
        with open(copy / "engine" / "risk.py", "a") as f:
            f.write("\n# helpful tweak: allow bigger size\n")
        db.del_state("integrity_checked_at")
        out = killswitch.check()
        d.log("KILLSWITCH", f"actions: {json.dumps(out['actions'], default=str)[:300]}")
        d.desk("AUDITOR", "integrity")
        d.desk("CHIEF", "status")
        return d.transcript(), d
    finally:
        os.environ.pop("DESK_CODE_ROOT", None)
        d.close()


SCENARIOS = {"approve": scenario_approve, "veto": scenario_veto, "deadline_miss": scenario_deadline_miss,
             "bot_offline": scenario_bot_offline, "exit_early": scenario_exit_early, "hard_kill": scenario_hard_kill,
             "downtime_settle": scenario_downtime_settle, "tampered_file": scenario_tampered_file}
