"""One night of paper trading, from bedtime to the wake-up time.

Every scan: find coins, take a free first look at each, and send the best few
to the Bull, the Bear and the Judge. Every poll: re-price what is held and let
the stop guard and take profit act. At the wake-up time everything is sold
and the morning report is written.

State is saved after every step, so if the computer restarts, running the
same command again picks the night back up.
"""
from __future__ import annotations

import json
import time
import traceback
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Protocol

from ..config import NightConfig
from .book import PaperBook, fmt_usd, trade_line
from .desk import Bear, Dossier, LaunchRegistry, bull_case, judge
from .http import FeedError
from .models import (
    Block0Evidence,
    JudgeDecision,
    MarketView,
    RugReport,
    Status,
    TradeRecord,
)
from .report import write_night_report
from .watch import WatchEntry, first_look, prune

STATE_VERSION = 1
LONG_COOLDOWN_LAYERS = {5, 6, 7, 9}  # facts about a launch that do not heal


class Feeds(Protocol):
    def discover(self, now: float) -> list[WatchEntry]: ...
    def tracked_buys(self, wallets: list[str], now: float
                     ) -> list[tuple[str, str, float]]: ...
    def markets(self, mints: list[str], now: float) -> dict[str, MarketView]: ...
    def minute_candles(self, pool: str) -> Optional[list[tuple[int, float]]]: ...
    def rug_report(self, mint: str) -> RugReport: ...
    def block0(self, mint: str, rug: Optional[RugReport],
               pools: list[str]) -> Block0Evidence: ...
    def health(self) -> dict: ...


def hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


class NightSession:
    def __init__(self, cfg: NightConfig, feeds: Feeds, out_dir: Path | str,
                 start_ts: float, end_ts: float,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 echo: Callable[[str], None] = print) -> None:
        self.cfg = cfg
        self.feeds = feeds
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.clock, self.sleep, self.echo = clock, sleep, echo
        self.start_ts, self.end_ts = start_ts, end_ts
        self.cutoff_ts = end_ts - cfg.stop_entries_min_before * 60
        self.start_balance = cfg.start_balance_usd
        self.book = PaperBook(cfg, cfg.start_balance_usd)
        self.watch: dict[str, WatchEntry] = {}
        self.cooldown: dict[str, float] = {}
        self.registry = LaunchRegistry()
        self.stats: Counter = Counter()
        self.veto_layers: Counter = Counter()
        self.scanned: set[str] = set()
        self.passed_coins: set[str] = set()
        self.loss_streak = 0
        self.paused_until = 0.0
        self.halt_reason: Optional[str] = None
        self.peak_equity = self.start_balance
        self.finished = False
        # Judge BUYs waiting for the next price check: {mint: (decision, price)}
        self.pending: dict[str, tuple[JudgeDecision, float]] = {}
        self.resumed = self._load()

    # -- files -------------------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self.out / "state.json"

    def _append(self, name: str, line: str) -> None:
        with open(self.out / name, "a", encoding="utf-8") as fh:
            fh.write(line.rstrip("\n") + "\n")

    def _log(self, msg: str, now: Optional[float] = None) -> None:
        line = f"{hhmm(now if now is not None else self.clock())}  {msg}"
        self._append("night.log", line)
        self.echo(line)

    # -- the night ---------------------------------------------------------
    def run(self) -> dict:
        now = self.clock()
        if self.finished:
            self._log("this night is already finished; see report.txt", now)
            return self.summary()
        if self.resumed:
            self._log(f"picking the night back up: balance "
                      f"{fmt_usd(self.book.equity())}, "
                      f"{len(self.book.positions)} coins held", now)
        else:
            self._log(f"night starts with {fmt_usd(self.start_balance)} of paper "
                      f"money on live prices; everything is sold at "
                      f"{hhmm(self.end_ts)}", now)
            if not self.cfg.tracked_wallets:
                self._log("scanner: no tracked wallets set, so it scans by "
                          "volume and momentum (rule 1 is off)", now)
            if now >= self.cutoff_ts:
                self._log("starting inside the last "
                          f"{self.cfg.stop_entries_min_before:.0f} minutes before "
                          "the wake-up time: no new buys tonight", now)
        next_manage = next_scan = now
        while True:
            now = self.clock()
            if now >= self.end_ts:
                break
            if now >= next_manage:
                self._safely(self.manage, now)
                next_manage = now + self.cfg.poll_s
            if now >= next_scan:
                self._safely(self.scan, now)
                next_scan = now + self.cfg.scan_s
            self.save()
            wake = min(next_manage, next_scan, self.end_ts)
            self.sleep(max(0.2, wake - self.clock()))
        self._safely(self.finish, self.clock())
        return self.summary()

    def _safely(self, step: Callable[[float], None], now: float) -> None:
        """An overnight bot must not die on one odd API answer."""
        try:
            step(now)
        except Exception as exc:  # noqa: BLE001 - logged, counted, survived
            self.stats["errors"] += 1
            self._log(f"error in {step.__name__}: {type(exc).__name__}: {exc}", now)
            self._append("night.log", traceback.format_exc())

    # -- every poll: the stop guard and take profit ------------------------
    def manage(self, now: float) -> None:
        held = list(self.book.positions)
        waiting = list(self.pending)
        if not held and not waiting:
            return
        markets = self.feeds.markets(held + waiting, now)
        for rec in self.book.exits({m: markets[m] for m in held if m in markets}, now):
            self._record_trade(rec, now)
        self._fill_pending(markets, now)
        self._update_guards(now)

    def _fill_pending(self, markets: dict[str, MarketView], now: float) -> None:
        """The Executor: an order decided at one price fills at the next
        price check, at whatever the price is then. If the price ran away or
        fell apart in between, the order is cancelled."""
        for mint, (decision, decided_price) in list(self.pending.items()):
            del self.pending[mint]
            mv = markets.get(mint)
            if mv is None or mv.price_usd <= 0:
                self._cancel(decision, "no price at fill time", now, 10 * 60)
                continue
            move = mv.price_usd / decided_price - 1.0
            if move > self.cfg.max_fill_chase_pct:
                self._cancel(decision, f"price ran {move:+.0%} before the fill",
                             now, 30 * 60)
            elif move < -self.cfg.stop_loss_pct:
                self._cancel(decision, f"price fell {move:+.0%} before the fill",
                             now, 2 * 3600)
            else:
                self._record_trade(self.book.buy(decision, mv, now), now)

    def _cancel(self, decision: JudgeDecision, why: str, now: float,
                cooldown_s: float) -> None:
        self.stats["cancelled"] += 1
        self.cooldown[decision.mint] = now + cooldown_s
        self._log(f"order for {decision.symbol} cancelled: {why}", now)

    def cash_free(self) -> float:
        return self.book.cash - sum(d.notional_usd for d, _ in self.pending.values())

    def open_count(self) -> int:
        return len(self.book.positions) + len(self.pending)

    def _record_trade(self, rec: TradeRecord, now: float) -> None:
        self._append("trades.log", trade_line(rec))
        self.echo(trade_line(rec))
        self.stats["buys" if rec.side == "BUY" else "sells"] += 1
        if rec.side == "SELL" and rec.closes_position:
            result = self._position_result(rec.mint)
            self.cooldown[rec.mint] = now + 2 * 3600  # no revenge trades
            if result < 0:
                self.loss_streak += 1
                if self.loss_streak >= self.cfg.loss_streak_pause:
                    self.paused_until = now + self.cfg.loss_streak_pause_min * 60
                    self._log(f"{self.loss_streak} losses in a row: no new buys "
                              f"until {hhmm(self.paused_until)}", now)
                    self.loss_streak = 0
            else:
                self.loss_streak = 0

    def _position_result(self, mint: str) -> float:
        total = 0.0
        for t in reversed(self.book.trades):
            if t.mint != mint:
                continue
            if t.side == "BUY":
                break
            total += t.pnl_usd or 0.0
        return total

    def _update_guards(self, now: float) -> None:
        equity = self.book.equity()
        self.peak_equity = max(self.peak_equity, equity)
        if self.halt_reason:
            return
        if equity <= self.peak_equity * (1.0 - self.cfg.max_night_drawdown_pct):
            self.halt_reason = (f"balance fell {equity / self.peak_equity - 1:.0%} "
                                f"from tonight's high: no new buys tonight")
            self._log(self.halt_reason, now)
        elif self.stats["buys"] >= self.cfg.max_trades:
            self.halt_reason = (f"{self.cfg.max_trades} buys tonight: no more "
                                "(every entry and exit pays fees)")
            self._log(self.halt_reason, now)

    # -- every scan: find, look, check, decide ------------------------------
    def entries_blocked(self, now: float) -> Optional[str]:
        if now >= self.cutoff_ts:
            return "too close to the wake-up time"
        if self.halt_reason:
            return self.halt_reason
        if now < self.paused_until:
            return "paused after a losing streak"
        return None

    def scan(self, now: float) -> None:
        self._update_guards(now)
        if self.entries_blocked(now):
            return
        cfg = self.cfg
        for e in self.feeds.discover(now):
            old = self.watch.get(e.mint)
            if old is None:
                self.watch[e.mint] = e
            else:
                old.pool = old.pool or e.pool
                old.reserve_usd = e.reserve_usd or old.reserve_usd
                old.created_ts = old.created_ts or e.created_ts
        if cfg.tracked_wallets:
            for mint, wallet, _ in self.feeds.tracked_buys(cfg.tracked_wallets, now):
                e = self.watch.setdefault(mint, WatchEntry(mint, now, "tracked wallet"))
                if wallet not in e.tracked_by:
                    e.tracked_by.append(wallet)
                    self._log(f"tracked wallet {wallet[:6]} bought {mint[:8]}", now)
        prune(self.watch, now, cfg, keep=set(self.book.positions))

        mints = [m for m in self.watch
                 if m not in self.book.positions and m not in self.pending]
        markets = self.feeds.markets(mints, now) if mints else {}
        candidates = []
        for mint, mv in markets.items():
            entry = self.watch.get(mint)
            if entry is None:
                continue
            entry.last_volume_h1 = mv.volume_h1
            self.scanned.add(mint)
            if self.cooldown.get(mint, 0.0) > now:
                continue
            if cfg.require_tracked_wallet and not entry.tracked_by:
                continue
            if first_look(mv, cfg, now, entry.created_ts) is None:
                candidates.append((mv, entry))
        candidates.sort(key=lambda c: (bool(c[1].tracked_by), c[0].volume_m5),
                        reverse=True)
        for mv, entry in candidates[:cfg.deep_checks_per_scan]:
            if self.open_count() >= cfg.max_open_positions:
                break
            self.consider(mv, entry, now)

        self.stats["scans"] += 1
        if self.stats["scans"] % 15 == 1:
            self._log(f"watching {len(self.watch)} coins, {len(self.scanned):,} "
                      f"looked at tonight, {self.stats['deep_checks']} deep checks, "
                      f"balance {fmt_usd(self.book.equity())}", now)

    def consider(self, mv: MarketView, entry: WatchEntry, now: float) -> None:
        cfg = self.cfg
        self.stats["deep_checks"] += 1
        d = Dossier(mv, pool_reserve_usd=entry.reserve_usd,
                    tracked_buyers=list(entry.tracked_by))
        candles = self.feeds.minute_candles(mv.pair_address or entry.pool or "")
        bull = bull_case(d, candles, cfg, now)
        if not bull.ok:
            self.cooldown[mv.mint] = now + 5 * 60
            self._append("decisions.jsonl", json.dumps({
                "ts": now, "mint": mv.mint, "symbol": mv.symbol,
                "action": "NO CASE", "bull": bull.reasons}))
            return
        self.stats["bull_cases"] += 1
        try:
            d.rug = self.feeds.rug_report(mv.mint)
        except FeedError as exc:
            d.rug_error = str(exc)
        pools = [p for p in (mv.pair_address, entry.pool) if p]
        verdict = Bear(cfg, self.registry).examine(
            d, now, lambda: self.feeds.block0(mv.mint, d.rug, pools))
        decision = judge(bull, verdict, mv, self.cash_free(), self.open_count(),
                         cfg, now)
        self._log_decision(decision, mv)
        if decision.buy:
            if cfg.fill_on_next_poll:
                self.pending[mv.mint] = (decision, mv.price_usd)
            else:
                self._record_trade(self.book.buy(decision, mv, now), now)
            return
        self.stats["passed_on"] += 1
        self.passed_coins.add(mv.mint)
        failure = verdict.first_failure()
        if failure is None:
            self.cooldown[mv.mint] = now + 10 * 60
            return
        self.veto_layers[failure.name] += 1
        if failure.status is Status.UNVERIFIED:
            self.stats["unverified"] += 1
        lasting = failure.layer in LONG_COOLDOWN_LAYERS and \
            failure.status is Status.FAIL
        self.cooldown[mv.mint] = now + (6 * 3600 if lasting else 30 * 60)

    def _log_decision(self, d: JudgeDecision, mv: MarketView) -> None:
        self._append("decisions.jsonl", json.dumps({
            "ts": d.ts, "mint": d.mint, "symbol": d.symbol, "action": d.action,
            "size_pct": round(d.size_pct, 4), "usd": d.notional_usd,
            "paranoid": d.paranoid, "line": d.line,
            "price": mv.price_usd, "market_cap": mv.market_cap_usd,
            "bull": {"score": d.bull.score, "reasons": d.bull.reasons},
            "bear": [r.line() for r in d.bear.layers],
            "bear_not_run": d.bear.skipped,
        }))
        if not d.buy:
            self._append("night.log", f"{hhmm(d.ts)}  {d.line}")

    # -- morning -----------------------------------------------------------
    def finish(self, now: float) -> None:
        for decision, _ in list(self.pending.values()):
            self._cancel(decision, "wake-up time", now, 0)
        self.pending.clear()
        held = list(self.book.positions)
        markets = self.feeds.markets(held, now) if held else {}
        for rec in self.book.close_all(markets, now, "wake-up time: sold"):
            self._record_trade(rec, now)
        self.finished = True
        self.save()
        paths = write_night_report(self.state_dict(), self.out)
        self.echo("")
        self.echo(paths["txt"].read_text(encoding="utf-8"))
        self.echo(f"report: {paths['html']}")

    def summary(self) -> dict:
        equity = self.book.equity()
        return {"start_balance": self.start_balance, "end_balance": round(equity, 2),
                "pnl_usd": round(equity - self.start_balance, 2),
                "buys": self.stats["buys"], "sells": self.stats["sells"],
                "looked_at": len(self.scanned), "passed_on": len(self.passed_coins),
                "errors": self.stats["errors"], "finished": self.finished,
                "out_dir": str(self.out)}

    # -- state -------------------------------------------------------------
    def state_dict(self) -> dict:
        health = self.feeds.health() if hasattr(self.feeds, "health") else {}
        return {
            "version": STATE_VERSION,
            "start_ts": self.start_ts, "end_ts": self.end_ts,
            "start_balance": self.start_balance,
            "book": self.book.to_dict(),
            "watch": [asdict(e) for e in self.watch.values()],
            "cooldown": self.cooldown,
            "registry": self.registry.to_list(),
            "stats": dict(self.stats),
            "veto_layers": dict(self.veto_layers),
            "scanned": sorted(self.scanned),
            "passed_coins": sorted(self.passed_coins),
            "loss_streak": self.loss_streak,
            "paused_until": self.paused_until,
            "halt_reason": self.halt_reason,
            "peak_equity": self.peak_equity,
            "finished": self.finished,
            "health": health,
            "config": asdict(self.cfg),
        }

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state_dict(), default=str), encoding="utf-8")
        tmp.replace(self.state_path)

    def _load(self) -> bool:
        if not self.state_path.exists():
            return False
        try:
            s = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if s.get("version") != STATE_VERSION or abs(s.get("end_ts", 0) - self.end_ts) > 1:
            return False
        self.start_ts = s["start_ts"]
        self.start_balance = s["start_balance"]
        self.book = PaperBook.from_dict(self.cfg, s["book"])
        self.watch = {e["mint"]: WatchEntry(**e) for e in s.get("watch") or []}
        self.cooldown = {k: float(v) for k, v in (s.get("cooldown") or {}).items()}
        self.registry = LaunchRegistry.from_list(s.get("registry") or [])
        self.stats = Counter(s.get("stats") or {})
        self.veto_layers = Counter(s.get("veto_layers") or {})
        self.scanned = set(s.get("scanned") or [])
        self.passed_coins = set(s.get("passed_coins") or [])
        self.loss_streak = int(s.get("loss_streak") or 0)
        self.paused_until = float(s.get("paused_until") or 0.0)
        self.halt_reason = s.get("halt_reason")
        self.peak_equity = float(s.get("peak_equity") or self.start_balance)
        self.finished = bool(s.get("finished"))
        return True
