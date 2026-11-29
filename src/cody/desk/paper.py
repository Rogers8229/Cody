"""The paper desk: the five agents on live Solana pairs, with a pretend book.

Same agents, same rules, same limits, same log lines and reports as the
backtest. What changes is where the data comes from (DexScreener and a Solana
RPC) and that no transaction is ever signed. Fills are priced at the pool's
live price, with the same slippage and fee model as the backtest.

State is saved to `state.json` after every tick, so stopping and restarting
the process picks up the same book, positions, kill counts and daily stop.
Logs and reports are appended, never rewritten: that append-only trail is
the track record.
"""
from __future__ import annotations

import csv
import json
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .agents import OpenPosition, closer, estimate_slippage, finder, judge, stager
from .dexscreener import DexError, DexScreener, main_pair, pair_fields
from .engine import PRIORITY_FEE_USD, SWAP_FEE, ClosedDeskTrade, Desk
from .discovery import MigrationFeed
from .live import build_view, live_auditor
from .market import PairView
from .rules import DeskRules
from .solana import RpcError, SolanaRPC


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


@dataclass
class PaperState:
    cash: float
    start_equity: float
    positions: dict = field(default_factory=dict)     # mint -> OpenPosition dict
    meta: dict = field(default_factory=dict)          # mint -> {pair, dev, dev_bal, symbol}
    marks: dict = field(default_factory=dict)         # mint -> last price
    seen: list = field(default_factory=list)          # mints the Finder has read
    stopped_out: list = field(default_factory=list)
    entries: list = field(default_factory=list)       # entry timestamps
    day: str = ""
    day_open: float = 0.0
    halted: bool = False
    last_report_slot: str = ""
    kills: dict = field(default_factory=dict)
    report_kills: dict = field(default_factory=dict)
    report_trades: list = field(default_factory=list)
    funnel: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)      # mint -> first seen, waiting on a pool
    feed_last_sig: Optional[str] = None

    @classmethod
    def load(cls, path: Path, funding: float) -> "PaperState":
        if path.exists():
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        return cls(cash=funding, start_equity=funding)

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=1), encoding="utf-8")
        tmp.replace(path)


def _pos(d: dict) -> OpenPosition:
    d = dict(d)
    d["exits"] = [tuple(x) for x in d.get("exits") or []]
    return OpenPosition(**d)


@dataclass
class PaperDesk:
    rules: DeskRules
    out: Path
    dex: DexScreener = field(default_factory=DexScreener)
    rpc: SolanaRPC = field(default_factory=SolanaRPC)
    funding_usd: float = 100.0
    now: Callable[[], float] = time.time
    echo: Callable[[str], None] = print
    feed: Optional[MigrationFeed] = None
    use_dexscreener_lists: bool = True
    index_grace_s: float = 300.0

    def __post_init__(self) -> None:
        self.out = Path(self.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.state_path = self.out / "state.json"
        self.s = PaperState.load(self.state_path,
                                 min(self.funding_usd, self.rules.max_spend_usd))
        rules_path = self.out / "rules.json"
        if not rules_path.exists():
            rules_path.write_text(json.dumps(self.rules.to_dict(), indent=1))

    # -- logs ---------------------------------------------------------------
    def _log(self, line: str, file: str = "desk_log.txt") -> None:
        with open(self.out / file, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        try:
            self.echo(line)
        except UnicodeEncodeError:   # a console that can't show the coin's name
            self.echo(line.encode("ascii", "replace").decode())

    def _kill(self, ts: float, rule: str, reason: str, symbol: str) -> None:
        s = self.s
        s.kills[rule] = s.kills.get(rule, 0) + 1
        s.report_kills[rule] = s.report_kills.get(rule, 0) + 1
        tag = "SKIP" if rule == "limit" else "KILL"
        label = f"rule {rule}" if rule.isdigit() else rule
        self._log(f"{utc(ts)}  {tag}  {label}  {reason}  {symbol}")

    def equity(self) -> float:
        s = self.s
        return s.cash + sum(p["qty"] * s.marks.get(m, p["entry_price"])
                            for m, p in s.positions.items())

    # -- one tick -----------------------------------------------------------
    def tick(self, discover: bool = True) -> None:
        r, s, now = self.rules, self.s, self.now()
        self._roll_day(now)
        self._close(now)
        eq = self.equity()
        if not s.halted and s.day_open and eq <= s.day_open * (1 - r.daily_stop_pct):
            s.halted = True
            self._log(f"{utc(now)}  HALT  daily stop: {eq / s.day_open - 1:+.1%} "
                      f"on the day, no new entries until 00:00 UTC")
        if discover:
            self._discover(now)
        self._maybe_report(now)
        s.save(self.state_path)

    def _roll_day(self, now: float) -> None:
        s, d = self.s, utc_day(now)
        if s.day != d:
            if s.day:
                self._log(f"{utc(now)}  DAY  {s.day} closed at ${self.equity():,.2f} "
                          f"({self.equity() / s.day_open - 1:+.1%})")
            s.day, s.day_open, s.halted = d, self.equity(), False

    # -- CLOSER -------------------------------------------------------------
    def _close(self, now: float) -> None:
        s, r = self.s, self.rules
        if not s.positions:
            return
        try:
            live = {p["baseToken"]["address"]: p for p in
                    self.dex.pairs([s.meta[m]["pair"] for m in s.positions])}
        except DexError as exc:
            self._log(f"{utc(now)}  WARN  price feed: {exc}")
            return
        for mint in list(s.positions):
            m = s.meta[mint]
            p = live.get(mint)
            if not p:
                continue
            f = pair_fields(p, now * 1000)
            s.marks[mint] = f["price"]
            dev_sent = False
            try:
                bal = self.rpc.balance_of(m["dev"], mint)
                # Any drop in the dev's balance counts: a sell into the pool
                # or a transfer out. The stricter reading of rule 7.
                dev_sent = bal < m["dev_bal"] * 0.999
                m["dev_bal"] = bal
            except RpcError as exc:
                self._log(f"{utc(now)}  WARN  dev balance unread: {exc}")
            v = PairView(mint=mint, symbol=m["symbol"], ts=now, age_s=f["age_s"],
                         price=f["price"], liquidity_usd=f["liquidity_usd"],
                         top10_pct=0, dev_pct=0, mint_renounced=True,
                         lp_locked=True, holders=0, buy_pressure=0,
                         vol_liq_ratio=0, change_15m=0,
                         dev_sent_to_exchange=dev_sent)
            pos = _pos(s.positions[mint])
            for ins in closer(r, pos, v):
                if ins.qty > 0:
                    self._sell(pos, ins, f, now)
            if pos.qty <= 1e-12:
                self._finish(mint, pos, now)
            else:
                s.positions[mint] = asdict(pos)

    def _sell(self, pos: OpenPosition, ins, f: dict, now: float) -> None:
        mid = f["price"]
        slip = estimate_slippage(ins.qty * mid, f["liquidity_usd"])
        fill = mid * max(0.0, 1 - slip)
        gross = ins.qty * fill
        fee = gross * SWAP_FEE + PRIORITY_FEE_USD
        net = max(0.0, gross - fee)
        self.s.cash += net
        pos.qty -= ins.qty
        pos.proceeds_usd += net
        pos.fees_usd += fee
        pos.exits.append((now, ins.qty, fill, ins.cause))
        self._log(f"{utc(now)}  EXIT  {pos.symbol} {ins.cause}  qty "
                  f"{ins.qty / pos.qty0:.0%} at {fill / pos.entry_price - 1:+.0%}  "
                  f"${net:,.2f}")

    def _finish(self, mint: str, pos: OpenPosition, now: float) -> None:
        s = self.s
        causes = [c for *_, c in pos.exits]
        stop_fills = [f / pos.stop_price for (_, _, f, c) in pos.exits
                      if c == "rule 6 stop"]
        t = ClosedDeskTrade(mint=mint, symbol=pos.symbol, entry_ts=pos.entry_ts,
                            exit_ts=now, cost_usd=pos.cost_usd,
                            proceeds_usd=pos.proceeds_usd, score=pos.score,
                            causes=causes,
                            worst_exit_vs_stop=min(stop_fills) if stop_fills else 1.0,
                            kind="live")
        row = asdict(t)
        s.trades.append(row)
        s.report_trades.append(row)
        if "rule 6 stop" in causes:
            s.stopped_out.append(mint)
        del s.positions[mint]
        new = not (self.out / "trades.csv").exists()
        with open(self.out / "trades.csv", "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["symbol", "mint", "entry_utc", "exit_utc", "cost_usd",
                            "proceeds_usd", "pnl_usd", "pnl_pct", "score",
                            "exits", "loss_cause"])
            w.writerow([t.symbol, mint, utc(t.entry_ts), utc(t.exit_ts),
                        f"{t.cost_usd:.4f}", f"{t.proceeds_usd:.4f}",
                        f"{t.pnl_usd:.4f}", f"{t.pnl_pct:.4f}", f"{t.score:.1f}",
                        "|".join(causes), t.loss_cause()])

    # -- FINDER -> AUDITOR -> JUDGE -> STAGER -------------------------------
    def _discover(self, now: float) -> None:
        s, r = self.s, self.rules
        fresh: list[str] = []
        if self.feed is not None:
            try:
                self.feed.last_sig = s.feed_last_sig or self.feed.last_sig
                for m in self.feed.poll():
                    if m not in s.seen and m not in s.pending and m not in fresh:
                        fresh.append(m)
                s.feed_last_sig = self.feed.last_sig
            except RpcError as exc:
                self._log(f"{utc(now)}  WARN  migration feed: {exc}")
        if self.use_dexscreener_lists:
            try:
                for m in self.dex.new_solana_tokens():
                    if m not in s.seen and m not in s.pending and m not in fresh:
                        fresh.append(m)
            except DexError as exc:
                self._log(f"{utc(now)}  WARN  discovery: {exc}")
        for m in fresh:
            s.pending[m] = now
        candidates = list(s.pending)
        if not candidates:
            return
        try:
            pairs = self.dex.pairs_for_tokens(candidates)
        except DexError as exc:
            self._log(f"{utc(now)}  WARN  discovery: {exc}")
            return
        for mint in candidates:
            p = main_pair(pairs, mint)
            if p is None and now - s.pending[mint] < self.index_grace_s:
                continue          # DexScreener has not listed the pool yet
            s.pending.pop(mint, None)
            s.seen.append(mint)
            s.funnel["scanned"] = s.funnel.get("scanned", 0) + 1
            if p is None:
                self._kill(now, "1", "no pool found (if unsure, skip)", mint[:8])
                continue
            f = pair_fields(p, now * 1000)
            pre = build_view(f, mint, now, None, f["dex"])
            kill = finder(r, pre)
            if kill:
                self._kill(now, kill.rule, kill.reason, f["symbol"])
                continue
            s.funnel["finder"] = s.funnel.get("finder", 0) + 1
            kill, rep = live_auditor(r, self.rpc, mint, f["pair"], f["dex"])
            if kill:
                self._kill(now, kill.rule, kill.reason, f["symbol"])
                continue
            s.funnel["auditor"] = s.funnel.get("auditor", 0) + 1
            v = build_view(f, mint, now, rep, f["dex"])
            kill, score, why = judge(r, v)
            # live stand-in: the "holders" input is the 24h buy count
            why = why.replace(" holders,", " buyers 24h,", 1)
            if kill:
                self._kill(now, kill.rule, kill.reason, f["symbol"])
                continue
            s.funnel["judge"] = s.funnel.get("judge", 0) + 1
            entries = deque(t for t in s.entries if t > now - 3600)
            positions = {m: None for m in s.positions}
            kill = Desk._limits(r, positions, entries, s.halted, now, mint,
                                set(s.stopped_out))
            ticket = None
            if kill is None:
                kill, ticket = stager(r, self.equity(), v)
            if kill:
                self._kill(now, kill.rule, kill.reason, f["symbol"])
                continue
            self._enter(mint, f, rep, ticket, score, why, now)

    def _enter(self, mint, f, rep, ticket, score, why, now) -> None:
        s, r = self.s, self.rules
        notional = min(ticket.notional_usd, s.cash)
        if notional < 1.0:
            return
        fill = f["price"] * (1 + estimate_slippage(notional, f["liquidity_usd"]))
        fee = notional * SWAP_FEE + PRIORITY_FEE_USD
        qty = (notional - fee) / fill
        stop = fill * ticket.stop_frac          # set before the position exists
        s.cash -= notional
        pos = OpenPosition(mint=mint, symbol=f["symbol"], entry_ts=now,
                           entry_price=fill, qty0=qty, qty=qty, stop_price=stop,
                           peak=fill, cost_usd=notional, score=score, why=why,
                           fees_usd=fee)
        s.positions[mint] = asdict(pos)
        s.meta[mint] = {"pair": f["pair"], "dev": rep.dev, "symbol": f["symbol"],
                        "dev_bal": rep.dev_pct * rep.supply}
        s.marks[mint] = f["price"]
        s.entries = [t for t in s.entries if t > now - 3600] + [now]
        s.funnel["trades"] = s.funnel.get("trades", 0) + 1
        self._log(f"{utc(now)}  TRADE  {f['symbol']}  entry {fill:.6g}  stop "
                  f"{stop:.6g} (-{r.stop_pct:.0%})  size ${notional:,.2f}  "
                  f"reason: score {score:.0f}, {why}"
                  + (f"  NOT READ: {', '.join(rep.not_read)}" if rep.not_read else "")
                  + f"  [{mint}]")

    # -- REPORT at 08:00 and 20:00 UTC ---------------------------------------
    def _maybe_report(self, now: float) -> None:
        s = self.s
        dt = datetime.fromtimestamp(now, tz=timezone.utc)
        slot = None
        if dt.hour >= 20:
            slot = f"{utc_day(now)} 20:00"
        elif dt.hour >= 8:
            slot = f"{utc_day(now)} 08:00"
        if not s.last_report_slot:
            # First tick: start the clock. If we're already past a slot, that
            # slot is considered done; the next one reports.
            s.last_report_slot = slot or "start"
            return
        if slot is None or slot == s.last_report_slot:
            return
        trades = [ClosedDeskTrade(**t) for t in s.report_trades]
        line = Desk._report(now, now, self.equity(), trades,
                            Counter(s.report_kills), 0)
        line = f"{slot}  " + line.split("  ", 1)[1]
        self._log(line, "reports.txt")
        s.last_report_slot = slot
        s.report_trades, s.report_kills = [], {}

    # -- loop ---------------------------------------------------------------
    def run(self, hours: Optional[float], tick_s: float = 30.0,
            discover_every_s: float = 60.0) -> None:
        end = None if hours is None else self.now() + hours * 3600
        last_disc = 0.0
        self._log(f"{utc(self.now())}  START  paper desk, book "
                  f"${self.equity():,.2f}, {len(self.s.positions)} open")
        while end is None or self.now() < end:
            t0 = self.now()
            disc = t0 - last_disc >= discover_every_s
            try:
                self.tick(discover=disc)
            except (RpcError, DexError) as exc:
                self._log(f"{utc(t0)}  WARN  tick failed: {exc}")
            if disc:
                last_disc = t0
            time.sleep(max(0.0, tick_s - (self.now() - t0)))
