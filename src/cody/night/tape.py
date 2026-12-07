"""Record a live night to a tape; replay it later with any settings.

There is no honest way to backtest this bot on old data from free sources:
today's rug reports already know which coins rugged, and old candle data
only exists for coins that survived long enough to be listed. So the desk
records what it actually saw, when it saw it, and replays that.

A replay serves each answer only at or after the moment it was recorded.
Nothing from later in the night can leak into an earlier decision. A replay
with looser settings may ask about a coin the live run never checked; that
answer is not on the tape, so the coin fails as unverified, exactly as it
would have with the API down.
"""
from __future__ import annotations

import bisect
import gzip
import json
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Optional

from .http import FeedError
from .models import Block0Evidence, EarlyTx, Holder, MarketView, RugReport
from .watch import WatchEntry


# ---------------------------------------------------------------------------
# Turning models into JSON and back
# ---------------------------------------------------------------------------
def rug_to_dict(r: RugReport) -> dict:
    d = asdict(r)
    d["pool_owners"] = sorted(r.pool_owners)
    return d


def rug_from_dict(d: dict) -> RugReport:
    d = dict(d)
    d["top_holders"] = tuple(Holder(**h) for h in d.get("top_holders") or [])
    d["pool_owners"] = frozenset(d.get("pool_owners") or [])
    d["risks"] = tuple(tuple(x) for x in d.get("risks") or [])
    d["dangerous_extensions"] = tuple(d.get("dangerous_extensions") or [])
    d["creator_tokens"] = tuple(d.get("creator_tokens") or [])
    return RugReport(**d)


def evidence_to_dict(ev: Block0Evidence) -> dict:
    d = asdict(ev)
    d["pool_owners"] = sorted(ev.pool_owners)
    d["established"] = sorted(ev.established)
    return d


def evidence_from_dict(d: dict) -> Block0Evidence:
    d = dict(d)
    d["pool_owners"] = set(d.get("pool_owners") or [])
    d["established"] = set(d.get("established") or [])
    d["early_txs"] = [EarlyTx(**{**t, "signers": tuple(t.get("signers") or [])})
                      for t in d.get("early_txs") or []]
    return Block0Evidence(**d)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------
class TapeWriter:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = gzip.open(self.path, "at", encoding="utf-8")

    def write(self, kind: str, t: float, **payload: Any) -> None:
        self._fh.write(json.dumps({"kind": kind, "t": t, **payload},
                                  separators=(",", ":"), default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


def start_tape(path: Path | str, start_ts: float, end_ts: float,
               config: dict) -> TapeWriter:
    writer = TapeWriter(path)
    writer.write("night", start_ts, end_ts=end_ts, config=config)
    return writer


class RecordingFeeds:
    """Wraps any feeds object and writes every answer to the tape.

    Every answer is stamped with the time of the step that asked for it (the
    ``now`` of the scan or price check), so a replay at that same moment gets
    the same answer the live run acted on.
    """

    def __init__(self, inner, writer: TapeWriter, clock: Callable[[], float]) -> None:
        self.inner, self.writer, self.clock = inner, writer, clock
        self._now = clock()

    def discover(self, now: float) -> list[WatchEntry]:
        self._now = now
        out = self.inner.discover(now)
        self.writer.write("discover", now, data=[asdict(e) for e in out])
        return out

    def tracked_buys(self, wallets: list[str], now: float):
        self._now = now
        out = self.inner.tracked_buys(wallets, now)
        self.writer.write("tracked", now, data=[list(x) for x in out])
        return out

    def markets(self, mints: list[str], now: float) -> dict[str, MarketView]:
        self._now = now
        out = self.inner.markets(mints, now)
        self.writer.write("markets", now, data={m: asdict(v) for m, v in out.items()})
        return out

    def minute_candles(self, pool: str):
        out = self.inner.minute_candles(pool)
        self.writer.write("candles", self._now, pool=pool, data=out)
        return out

    def rug_report(self, mint: str) -> RugReport:
        try:
            out = self.inner.rug_report(mint)
        except FeedError as exc:
            self.writer.write("rug", self._now, mint=mint, error=str(exc))
            raise
        self.writer.write("rug", self._now, mint=mint, data=rug_to_dict(out))
        return out

    def block0(self, mint: str, rug: Optional[RugReport], pools: list[str]):
        out = self.inner.block0(mint, rug, pools)
        self.writer.write("block0", self._now, mint=mint,
                          data=evidence_to_dict(out))
        return out

    def health(self) -> dict:
        return self.inner.health() if hasattr(self.inner, "health") else {}


# ---------------------------------------------------------------------------
# Replaying
# ---------------------------------------------------------------------------
class _Series:
    """Answers for one key, in time order; ``at(t)`` never looks ahead."""

    def __init__(self) -> None:
        self.ts: list[float] = []
        self.values: list[Any] = []

    def add(self, t: float, value: Any) -> None:
        i = bisect.bisect_right(self.ts, t)
        self.ts.insert(i, t)
        self.values.insert(i, value)

    def at(self, t: float, max_age_s: Optional[float] = None) -> Any:
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0:
            return None
        if max_age_s is not None and t - self.ts[i] > max_age_s:
            return None
        return self.values[i]


def read_tape(path: Path | str) -> list[dict]:
    rows = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    break  # a cut-off last line from a crash: stop there
    return rows


class TapeFeeds:
    """Serves a recorded night back, answer by answer, with no lookahead."""

    PRICE_MAX_AGE_S = 180.0
    CANDLE_MAX_AGE_S = 90.0
    RUG_MAX_AGE_S = 600.0

    def __init__(self, path: Path | str, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.header: dict = {}
        self.discoveries: list[tuple[float, list[dict]]] = []
        self.tracked: list[tuple[float, list]] = []
        self.prices: dict[str, _Series] = defaultdict(_Series)
        self.candles: dict[str, _Series] = defaultdict(_Series)
        self.rugs: dict[str, _Series] = defaultdict(_Series)
        self.evidence: dict[str, _Series] = defaultdict(_Series)
        for row in read_tape(path):
            kind, t = row.get("kind"), float(row.get("t", 0.0))
            if kind == "night":
                self.header = self.header or row  # a resumed night adds another
            elif kind == "discover":
                self.discoveries.append((t, row.get("data") or []))
            elif kind == "tracked":
                self.tracked.append((t, row.get("data") or []))
            elif kind == "markets":
                for mint, mv in (row.get("data") or {}).items():
                    self.prices[mint].add(t, mv)
            elif kind == "candles":
                self.candles[row["pool"]].add(t, row.get("data"))
            elif kind == "rug":
                self.rugs[row["mint"]].add(t, row)
            elif kind == "block0":
                self.evidence[row["mint"]].add(t, row.get("data"))
        self._last_discover = float("-inf")
        self._last_tracked = float("-inf")
        self.event_times = sorted({t for t, _ in self.discoveries} |
                                  {t for s in self.prices.values() for t in s.ts})

    @property
    def start_ts(self) -> float:
        return float(self.header.get("t", 0.0))

    @property
    def end_ts(self) -> float:
        return float(self.header.get("end_ts", 0.0))

    def discover(self, now: float) -> list[WatchEntry]:
        out: dict[str, WatchEntry] = {}
        for t, rows in self.discoveries:
            if self._last_discover < t <= now:
                for e in rows:
                    out.setdefault(e["mint"], WatchEntry(**{**e, "first_seen": now}))
        self._last_discover = now
        return list(out.values())

    def tracked_buys(self, wallets: list[str], now: float):
        out = [tuple(x) for t, rows in self.tracked
               if self._last_tracked < t <= now for x in rows]
        self._last_tracked = now
        return out

    def markets(self, mints: list[str], now: float) -> dict[str, MarketView]:
        out = {}
        for m in mints:
            mv = self.prices[m].at(now, self.PRICE_MAX_AGE_S) if m in self.prices else None
            if mv is not None:
                out[m] = MarketView(**mv)
        return out

    def minute_candles(self, pool: str):
        if pool not in self.candles:
            return None
        got = self.candles[pool].at(self.clock(), self.CANDLE_MAX_AGE_S)
        return [tuple(x) for x in got] if got else None

    def rug_report(self, mint: str) -> RugReport:
        row = self.rugs[mint].at(self.clock(), self.RUG_MAX_AGE_S) \
            if mint in self.rugs else None
        if row is None:
            raise FeedError("not on the tape: the live run never checked this coin")
        if row.get("error"):
            raise FeedError(row["error"])
        return rug_from_dict(row["data"])

    def block0(self, mint: str, rug: Optional[RugReport], pools: list[str]):
        data = self.evidence[mint].at(self.clock()) if mint in self.evidence else None
        if data is None:
            return Block0Evidence(mint=mint, creator=None, creation_slot=None,
                                  supply_raw=0, complete=False,
                                  problems=["not on the tape"])
        return evidence_from_dict(data)

    def health(self) -> dict:
        return {"replay_of": self.header.get("night", "")}


# ---------------------------------------------------------------------------
# Running a replay
# ---------------------------------------------------------------------------
class ReplayClock:
    """Simulated time that steps to the moments the live run acted, so the
    replay checks prices exactly when the live night did."""

    SNAP_S = 45.0

    def __init__(self, t: float, events: list[float]) -> None:
        self.t = t
        self.events = events

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        target = self.t + max(dt, 0.0)
        i = bisect.bisect_left(self.events, target - 1e-6)
        if i < len(self.events) and self.events[i] - target <= self.SNAP_S:
            self.t = self.events[i]
        else:
            self.t = target


def tape_settings(tape_path: Path | str):
    """The settings the live run used, as recorded in the tape's header.
    Settings added since the tape was made keep their defaults."""
    from dataclasses import fields

    from ..config import NightConfig

    header = TapeFeeds(tape_path, clock=lambda: 0.0).header
    recorded = header.get("config") or {}
    known = {f.name for f in fields(NightConfig)}
    cfg = NightConfig(**{k: v for k, v in recorded.items() if k in known})
    cfg.validate()
    return cfg


def replay_night(tape_path: Path | str, cfg, out_dir: Path | str,
                 echo: Callable[[str], None] = print) -> dict:
    """Run the night desk over a recorded night. With ``cfg=None`` it uses
    the live run's own settings and should make the same trades; any other
    settings make it a what-if."""
    from .session import NightSession

    if cfg is None:
        cfg = tape_settings(tape_path)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("state.json", "trades.log", "decisions.jsonl", "night.log"):
        (out / stale).unlink(missing_ok=True)
    probe = TapeFeeds(tape_path, clock=lambda: 0.0)
    if not probe.header:
        raise ValueError(f"{tape_path} has no night header; is it a Cody tape?")
    # the live loop's first step comes a moment after the recorded start
    first = probe.event_times[0] if probe.event_times else probe.start_ts
    clock = ReplayClock(max(first, probe.start_ts), probe.event_times)
    feeds = TapeFeeds(tape_path, clock)
    session = NightSession(cfg, feeds, out, feeds.start_ts, feeds.end_ts,
                           clock=clock, sleep=clock.sleep, echo=echo)
    return session.run()
