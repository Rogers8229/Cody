"""The desk: one event loop that runs the five agents over a pair tape.

It owns the book, the limits (max open, entries per hour, daily stop), the log
lines the prompt asks for, and the twice-daily report. Nothing here can make a
rule looser; the rules object is frozen and only `RuleBook.amend` replaces it,
between days.
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Optional

from .agents import (
    ExitInstruction,
    Kill,
    OpenPosition,
    auditor,
    closer,
    estimate_slippage,
    finder,
    judge,
    stager,
)
from .market import Pair, PairTape
from .rules import RuleBook

SWAP_FEE = 0.0025      # DEX fee per swap
PRIORITY_FEE_USD = 0.02  # fixed per swap; matters at $4 tickets


def clock(ts: float, start: float) -> str:
    s = int(ts - start)
    d, s = divmod(s, 86_400)
    return f"d{d + 1} {s // 3600:02d}:{(s % 3600) // 60:02d}"


@dataclass
class ClosedDeskTrade:
    mint: str
    symbol: str
    entry_ts: float
    exit_ts: float
    cost_usd: float
    proceeds_usd: float
    score: float
    causes: list[str]
    worst_exit_vs_stop: float  # fill / stop price on a stop exit, else 1.0
    kind: str                  # hidden pair kind, post-hoc attribution only

    @property
    def pnl_usd(self) -> float:
        return self.proceeds_usd - self.cost_usd

    @property
    def pnl_pct(self) -> float:
        return self.pnl_usd / self.cost_usd if self.cost_usd else 0.0

    @property
    def is_win(self) -> bool:
        return self.pnl_usd > 0

    def loss_cause(self) -> str:
        if self.is_win:
            return ""
        if "rule 7" in self.causes:
            return "rule 7 dev exit (sold before the crash)"
        if "rule 6 stop" in self.causes and self.worst_exit_vs_stop < 0.97:
            return "stop gapped: filled below the -25% line"
        if "rule 6 stop" in self.causes:
            return "rule 6 stop"
        if "trail" in self.causes:
            return "trail setting gave back the gain"
        if "time stop" in self.causes:
            return "time stop"
        return "fees and slippage"


@dataclass
class DayRow:
    day: int
    open_equity: float
    close_equity: float
    trades_opened: int
    halted: bool

    @property
    def change(self) -> float:
        return self.close_equity / self.open_equity - 1.0 if self.open_equity else 0.0


@dataclass
class DeskResult:
    start_equity: float
    end_equity: float
    funnel: dict[str, int]
    kills: Counter
    trades: list[ClosedDeskTrade]
    days: list[DayRow]
    log: list[str]
    reports: list[str]
    rule_breaks: int
    still_open: int
    max_open_seen: int = 0
    entry_times: list = field(default_factory=list)

    @property
    def wins(self) -> int:
        return sum(t.is_win for t in self.trades)

    @property
    def losses(self) -> int:
        return len(self.trades) - self.wins


@dataclass
class Desk:
    tape: PairTape
    book: RuleBook = field(default_factory=RuleBook)
    funding_usd: float = 100.0
    step_s: float = 60.0
    amendments: dict[int, tuple[str, object]] = field(default_factory=dict)
    verbose_kills: bool = True

    def run(self) -> DeskResult:
        r = self.book.rules
        start = self.tape.start_ts
        cash = min(self.funding_usd, r.max_spend_usd)  # never more than the cap
        start_equity = cash
        positions: dict[str, OpenPosition] = {}
        pairs_by_mint: dict[str, Pair] = {}
        stopped_out: set[str] = set()
        entries: deque[float] = deque()
        trades: list[ClosedDeskTrade] = []
        log: list[str] = []
        reports: list[str] = []
        kills: Counter = Counter()
        funnel = Counter()
        days: list[DayRow] = []
        rule_breaks = 0
        max_open_seen = 0
        entry_times: list[float] = []

        report_kills: Counter = Counter()
        report_trades: list[ClosedDeskTrade] = []
        last_report_idx = 0

        def equity(t: float) -> float:
            return cash + sum(p.qty * pairs_by_mint[m].price_at(t)
                              for m, p in positions.items())

        day = 0
        day_open = cash
        day_opened = 0
        halted = False
        disc = self.tape.pairs
        di = 0
        t = start
        end = self.tape.end_ts

        def sell(pos: OpenPosition, pair: Pair, ins: ExitInstruction, now: float) -> None:
            nonlocal cash
            mid = pair.price_at(now)
            liq = pair.liquidity_at(now)
            gross_mid = ins.qty * mid
            slip = estimate_slippage(gross_mid, liq)
            fill = mid * max(0.0, 1 - slip)
            gross = ins.qty * fill
            fee = gross * SWAP_FEE + PRIORITY_FEE_USD
            net = max(0.0, gross - fee)
            cash += net
            pos.qty -= ins.qty
            pos.proceeds_usd += net
            pos.fees_usd += fee
            pos.exits.append((now, ins.qty, fill, ins.cause))
            pnl_line = f"{fill / pos.entry_price - 1:+.0%}"
            log.append(f"{clock(now, start)}  EXIT  {pos.symbol} {ins.cause}  "
                       f"qty {ins.qty / pos.qty0:.0%} at {pnl_line}  ${net:,.2f}")

        while t < end:
            # ---- day boundary: close the row, apply at most one amendment ----
            d = int((t - start) // 86_400)
            if d != day:
                days.append(DayRow(day + 1, day_open, equity(t), day_opened, halted))
                day, day_open, day_opened, halted = d, equity(t), 0, False
                if d + 1 in self.amendments:
                    key, val = self.amendments[d + 1]
                    ch = self.book.amend(key, val, day=f"day {d + 1}")
                    r = self.book.rules
                    log.append(f"{clock(t, start)}  {ch.line()}")

            # ---- CLOSER first: exits free slots and protect capital ----
            for mint in list(positions):
                pos, pair = positions[mint], pairs_by_mint[mint]
                v = pair.view(t)
                for ins in closer(r, pos, v):
                    if ins.qty <= 0:
                        continue
                    sell(pos, pair, ins, t)
                if pos.qty <= 1e-12:
                    causes = [c for *_, c in pos.exits]
                    stop_fills = [f / pos.stop_price for (_, _, f, c) in pos.exits
                                  if c == "rule 6 stop"]
                    ct = ClosedDeskTrade(
                        mint=mint, symbol=pos.symbol, entry_ts=pos.entry_ts,
                        exit_ts=t, cost_usd=pos.cost_usd,
                        proceeds_usd=pos.proceeds_usd, score=pos.score,
                        causes=causes,
                        worst_exit_vs_stop=min(stop_fills) if stop_fills else 1.0,
                        kind=pair.kind)
                    trades.append(ct)
                    report_trades.append(ct)
                    if "rule 6 stop" in causes:
                        stopped_out.add(mint)
                    del positions[mint]

            # ---- DAILY STOP ----
            eq = equity(t)
            if not halted and eq <= day_open * (1 - r.daily_stop_pct):
                halted = True
                log.append(f"{clock(t, start)}  HALT  daily stop: "
                           f"{eq / day_open - 1:+.1%} on the day, no new entries "
                           f"until 00:00 UTC")

            # ---- FINDER -> AUDITOR -> JUDGE -> STAGER for new pairs ----
            while di < len(disc) and disc[di].discovered_ts < t + self.step_s:
                pair = disc[di]
                di += 1
                if pair.discovered_ts < start:
                    continue
                funnel["scanned"] += 1
                v = pair.view(max(t, pair.discovered_ts))
                kill: Optional[Kill] = finder(r, v)
                if kill is None:
                    funnel["finder"] += 1
                    kill = auditor(r, v)
                score, why = 0.0, ""
                if kill is None:
                    funnel["auditor"] += 1
                    kill, score, why = judge(r, v)
                if kill is None:
                    funnel["judge"] += 1
                    kill = self._limits(r, positions, entries, halted, t,
                                        pair.mint, stopped_out)
                ticket = None
                if kill is None:
                    kill, ticket = stager(r, eq, v)
                if kill is not None:
                    kills[kill.rule] += 1
                    report_kills[kill.rule] += 1
                    if self.verbose_kills or kill.rule not in ("1", "2"):
                        tag = "KILL" if kill.rule not in ("limit",) else "SKIP"
                        rule = (f"rule {kill.rule}" if kill.rule.isdigit()
                                else kill.rule)
                        log.append(f"{clock(t, start)}  {tag}  {rule}  "
                                   f"{kill.reason}  {pair.symbol}")
                    continue

                # ---- entry: stop is computed before the order exists ----
                assert ticket is not None
                notional = min(ticket.notional_usd, cash)
                if notional < 1.0:
                    continue
                mid = v.price
                fill = mid * (1 + estimate_slippage(notional, v.liquidity_usd))
                fee = notional * SWAP_FEE + PRIORITY_FEE_USD
                qty = (notional - fee) / fill
                stop_price = fill * ticket.stop_frac
                if stop_price <= 0 or notional > r.position_pct * eq * 1.0001:
                    rule_breaks += 1
                cash -= notional
                positions[pair.mint] = OpenPosition(
                    mint=pair.mint, symbol=pair.symbol, entry_ts=t,
                    entry_price=fill, qty0=qty, qty=qty, stop_price=stop_price,
                    peak=fill, cost_usd=notional, score=score, why=why,
                    fees_usd=fee)
                pairs_by_mint[pair.mint] = pair
                entries.append(t)
                entry_times.append(t)
                max_open_seen = max(max_open_seen, len(positions))
                day_opened += 1
                funnel["trades"] += 1
                log.append(f"{clock(t, start)}  TRADE  {pair.symbol}  "
                           f"entry {fill:.6g}  stop {stop_price:.6g} "
                           f"(-{r.stop_pct:.0%})  size ${notional:,.2f}  "
                           f"reason: score {score:.0f}, {why}")

            # ---- 08:00 and 20:00 report ----
            sod = (t - start) % 86_400
            if sod in (8 * 3600, 20 * 3600):
                reports.append(self._report(
                    t, start, equity(t), report_trades, report_kills,
                    rule_breaks))
                report_trades, report_kills = [], Counter()
            t += self.step_s

        days.append(DayRow(day + 1, day_open, equity(t), day_opened, halted))
        return DeskResult(
            start_equity=start_equity, end_equity=equity(t),
            funnel=dict(funnel), kills=kills, trades=trades, days=days,
            log=log, reports=reports, rule_breaks=rule_breaks,
            still_open=len(positions), max_open_seen=max_open_seen,
            entry_times=entry_times)

    @staticmethod
    def _limits(r, positions, entries: deque, halted: bool, t: float,
                mint: str, stopped_out: set) -> Optional[Kill]:
        while entries and entries[0] <= t - 3600:
            entries.popleft()
        if halted:
            return Kill("stager", "limit", "daily stop active")
        if mint in stopped_out:
            return Kill("stager", "limit", "never re-enter a stopped coin")
        if mint in positions:
            return Kill("stager", "limit", "never average down")
        if len(positions) >= r.max_open:
            return Kill("stager", "limit", f"max {r.max_open} open")
        if len(entries) >= r.max_entries_per_hour:
            return Kill("stager", "limit", f"max {r.max_entries_per_hour}/hour")
        return None

    @staticmethod
    def _report(t, start, bal, trades, kills: Counter, rule_breaks: int) -> str:
        wins = sum(x.is_win for x in trades)
        losses = len(trades) - wins
        top = ", ".join(
            (f"rule {k}" if k.isdigit() else k) + f" ({n})"
            for k, n in kills.most_common(3)) or "none"
        causes = Counter(x.loss_cause() for x in trades if not x.is_win)
        if rule_breaks:
            honesty = f"{rule_breaks} rule break(s) on the book. Investigate."
        elif causes:
            c, _ = causes.most_common(1)[0]
            honesty = f"Losses came from: {c}. Not a rule break."
        else:
            honesty = "No losses this period."
        return (f"{clock(t, start)}  REPORT  Balance ${bal:,.2f}. "
                f"Trades {len(trades)}, wins {wins}, losses {losses}. "
                f"Top kills: {top}. HONESTY: {honesty}")
