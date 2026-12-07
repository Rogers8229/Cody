"""The Bull, the Bear and the Judge.

"One bot finds the case for buying. One bot tries to kill it. A third one
decides. The Bear has veto power, and the Judge can't overrule it."

The Bear's nine layers are listed in ``LAYERS``. Layer 9 (BLOCK0 CHECK) and
the decoy rule come from the article; the article does not list layers 1-8,
so they are built from the first post's rug-check rule ("dev holds too much,
liquidity is thin, or the contract looks copied") and the Judge's own words
("clean contract, real holders, no dev sells").
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable, Optional

from ..config import NightConfig
from .block0 import analyze_block0
from .models import (
    Block0Evidence,
    BearVerdict,
    BullCase,
    JudgeDecision,
    LayerResult,
    MarketView,
    RugReport,
    Status,
)

LAYERS = {
    1: "CONTRACT",
    2: "LIQUIDITY",
    3: "HOLDERS",
    4: "DEV BAG",
    5: "DEV SOLD",
    6: "COPYCAT",
    7: "DECOYS",
    8: "SELLABLE",
    9: "BLOCK0 CHECK",
}


# ---------------------------------------------------------------------------
# What the desk knows about one coin
# ---------------------------------------------------------------------------
@dataclass
class Dossier:
    mv: MarketView
    rug: Optional[RugReport] = None
    rug_error: str = ""
    pool_reserve_usd: Optional[float] = None
    tracked_buyers: list[str] = field(default_factory=list)

    def liquidity_usd(self) -> Optional[float]:
        for v in (self.mv.liquidity_usd, self.pool_reserve_usd,
                  self.rug.liquidity_usd if self.rug else None):
            if v is not None and v > 0:
                return v
        return None


@dataclass
class LaunchRecord:
    mint: str
    symbol: str
    creator: Optional[str]
    creator_funder: Optional[str]
    seen_ts: float


def normalize_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", symbol.upper())


def similar_symbols(a: str, b: str) -> bool:
    a, b = normalize_symbol(a), normalize_symbol(b)
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 3 and (a in b or b in a)):
        return True
    if abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 4:
        return False
    # one edit apart
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


@dataclass
class LaunchRegistry:
    """Every launch the desk has looked at, with who made it. Feeds the decoy
    layer: 'Three similar tickers from linked wallets in a day is not a
    coincidence.'"""

    records: dict[str, LaunchRecord] = field(default_factory=dict)

    def add(self, rec: LaunchRecord) -> None:
        old = self.records.get(rec.mint)
        if old is None or (rec.creator and not old.creator) or \
                (rec.creator_funder and not old.creator_funder):
            self.records[rec.mint] = rec

    def linked(self, mint: str, creator: Optional[str],
               creator_funder: Optional[str], now: float,
               window_s: float = 86_400.0) -> list[LaunchRecord]:
        keys = {creator, creator_funder} - {None}
        out = []
        for r in self.records.values():
            if r.mint == mint or now - r.seen_ts > window_s:
                continue
            if {r.creator, r.creator_funder} & keys:
                out.append(r)
        return out

    def to_list(self) -> list[dict]:
        return [r.__dict__.copy() for r in self.records.values()]

    @classmethod
    def from_list(cls, rows: list[dict]) -> "LaunchRegistry":
        reg = cls()
        for r in rows or []:
            reg.records[r["mint"]] = LaunchRecord(**r)
        return reg


# ---------------------------------------------------------------------------
# The Bull
# ---------------------------------------------------------------------------
def last_settled_minute(now: float, settle_s: float) -> int:
    """Start of the newest one-minute candle that ended at least ``settle_s``
    ago. GeckoTerminal publishes candles a minute or two late, and the newest
    ones are still filling in: seen live, one minute read $14 and then $1,180
    fifty seconds later. A half-filled minute is not a quiet minute."""
    return int((now - settle_s) // 60) * 60 - 60


def volume_spike(candles: list[tuple[int, float]], now: float, lookback_min: int,
                 created_ts: Optional[float] = None,
                 settle_s: float = 90.0) -> Optional[float]:
    """Newest settled minute's volume divided by the average minute before it.
    Minutes with no trades count as zero. None if there is not enough history
    (fewer than 5 minutes) to call anything a spike."""
    by_minute = dict(candles or [])
    last = last_settled_minute(now, settle_s)
    start = last - 60 * lookback_min
    if created_ts is not None:
        start = max(start, int(created_ts // 60) * 60)
    previous = range(start, last, 60)
    if len(previous) < 5:
        return None
    avg = sum(by_minute.get(m, 0.0) for m in previous) / len(previous)
    latest = by_minute.get(last, 0.0)
    if avg <= 0:
        return 99.0 if latest > 0 else 0.0
    return min(99.0, latest / avg)


def _clip(x: float) -> float:
    return max(0.0, min(1.0, x))


def bull_case(d: Dossier, candles: Optional[list[tuple[int, float]]],
              cfg: NightConfig, now: float) -> BullCase:
    mv = d.mv
    reasons: list[str] = []
    against: list[str] = []
    spike = None
    if candles is None:
        against.append("no 1-minute volume data")
    else:
        spike = volume_spike(candles, now, cfg.volume_lookback_min,
                             mv.pair_created_ts, cfg.candle_settle_s)
        if spike is None:
            against.append("too new for a 1-minute volume average")
        elif spike < cfg.min_volume_spike:
            against.append(f"1m volume {spike:.1f}x average "
                           f"(needs {cfg.min_volume_spike:g}x)")
        else:
            reasons.append(f"1m volume {spike:.1f}x average")
    share = mv.buy_share_m5
    if share < cfg.min_buy_share:
        against.append(f"only {share:.0%} buys in 5m")
    else:
        reasons.append(f"{share:.0%} buys in 5m")
    if mv.change_m5 <= cfg.min_change_m5:
        against.append(f"price {mv.change_m5:+.0%} in 5m")
    else:
        reasons.append(f"{mv.change_m5:+.0%} in 5m")
    if d.tracked_buyers:
        reasons.append(f"tracked wallet in: {', '.join(w[:6] for w in d.tracked_buyers)}")
    elif cfg.require_tracked_wallet:
        against.append("no tracked wallet bought it")

    score = 0.0
    if spike is not None:
        score += 0.4 * _clip((spike - cfg.min_volume_spike) / (2 * cfg.min_volume_spike))
    score += 0.3 * _clip((share - cfg.min_buy_share) / max(1e-9, 1 - cfg.min_buy_share))
    score += 0.3 * _clip(mv.change_m5 / 0.30)
    if d.tracked_buyers:
        score = min(1.0, score + 0.2)
    return BullCase(mint=mv.mint, symbol=mv.symbol, ok=not against,
                    score=round(score, 3), reasons=against or reasons,
                    volume_spike=spike, tracked_wallets=list(d.tracked_buyers))


# ---------------------------------------------------------------------------
# The Bear
# ---------------------------------------------------------------------------
def _unverified(n: int, why: str) -> LayerResult:
    return LayerResult(n, LAYERS[n], Status.UNVERIFIED, f"unverified: {why}")


def _fail(n: int, why: str, **metrics) -> LayerResult:
    return LayerResult(n, LAYERS[n], Status.FAIL, why, metrics)


def _pass(n: int, why: str, **metrics) -> LayerResult:
    return LayerResult(n, LAYERS[n], Status.PASS, why, metrics)


def layer_contract(d: Dossier, cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None:
        return _unverified(1, d.rug_error or "no RugCheck report")
    fails = []
    if r.mint_authority:
        fails.append("mint authority not revoked: more can be printed")
    if r.freeze_authority:
        fails.append("freeze authority not revoked: your tokens can be frozen")
    fails += [f"dangerous token setting: {x}" for x in r.dangerous_extensions]
    if r.rugged:
        fails.append("RugCheck marks it rugged")
    return _fail(1, "; ".join(fails)) if fails else _pass(1, "clean contract")


def layer_liquidity(d: Dossier, cfg: NightConfig) -> LayerResult:
    liq = d.liquidity_usd()
    if liq is None:
        return _unverified(2, "pool liquidity unknown")
    if liq < cfg.min_liquidity_usd:
        return _fail(2, f"liquidity ${liq:,.0f} is thin "
                        f"(needs ${cfg.min_liquidity_usd:,.0f})", liquidity_usd=liq)
    return _pass(2, f"liquidity ${liq:,.0f}", liquidity_usd=liq)


def layer_holders(d: Dossier, cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None:
        return _unverified(3, d.rug_error or "no RugCheck report")
    people = sorted(r.holders_excluding_pools(), key=lambda h: h.pct, reverse=True)
    top10 = sum(h.pct for h in people[:10])
    biggest = people[0].pct if people else 0.0
    fails = []
    if top10 > cfg.max_top10_pct:
        fails.append(f"top 10 wallets hold {top10:.0%} (limit {cfg.max_top10_pct:.0%})")
    if biggest > cfg.max_single_holder_pct:
        fails.append(f"one wallet holds {biggest:.0%} "
                     f"(limit {cfg.max_single_holder_pct:.0%})")
    if r.total_holders is not None and r.total_holders < cfg.min_holders:
        fails.append(f"only {r.total_holders} holders (needs {cfg.min_holders})")
    if fails:
        return _fail(3, "; ".join(fails), top10_pct=round(top10, 4))
    return _pass(3, f"real holders: {r.total_holders or '?'} wallets, "
                    f"top 10 hold {top10:.0%}", top10_pct=round(top10, 4))


def layer_dev_bag(d: Dossier, cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None or r.creator_pct is None:
        return _unverified(4, d.rug_error or "creator holdings unknown")
    if r.creator_pct > cfg.max_creator_pct:
        return _fail(4, f"dev holds {r.creator_pct:.1%} "
                        f"(limit {cfg.max_creator_pct:.0%})")
    return _pass(4, f"dev holds {r.creator_pct:.1%}")


def layer_dev_sold(d: Dossier, ev: Optional[Block0Evidence],
                   cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None or r.creator_pct is None:
        return _unverified(5, d.rug_error or "creator holdings unknown")
    if ev is None or not ev.complete or ev.supply_raw <= 0:
        why = "; ".join(ev.problems) if ev and ev.problems else "launch data unavailable"
        return _unverified(5, f"can't see the dev's launch buy: {why}")
    bought = ev.creator_bought_raw() / ev.supply_raw
    if bought <= 0.001:
        return _pass(5, "no dev sells (dev did not buy at launch)")
    if r.creator_pct < bought * 0.5:
        return _fail(5, f"DEVSOLD: dev bought {bought:.1%} at launch and holds "
                        f"{r.creator_pct:.1%} now")
    return _pass(5, f"no dev sells: dev bought {bought:.1%}, "
                    f"still holds {r.creator_pct:.1%}")


def layer_copycat(d: Dossier, cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None:
        return _unverified(6, d.rug_error or "no RugCheck report")
    if r.has_risk("Copycat token"):
        return _fail(6, "contract looks copied: it uses a verified token's symbol")
    return _pass(6, "not a copycat")


def layer_decoys(d: Dossier, registry: LaunchRegistry, creator_funder: Optional[str],
                 cfg: NightConfig, now: float) -> LayerResult:
    creator = d.rug.creator if d.rug else None
    if not creator:
        return _unverified(7, "creator wallet unknown")
    others = registry.linked(d.mv.mint, creator, creator_funder, now)
    similar = [r for r in others if similar_symbols(r.symbol, d.mv.symbol)]
    if len(others) >= cfg.max_linked_launches_24h:
        names = ", ".join(r.symbol for r in others[:4])
        kind = "similar tickers" if len(similar) >= cfg.max_linked_launches_24h \
            else "launches"
        return _fail(7, f"decoys: {len(others) + 1} {kind} from linked wallets "
                        f"in 24h ({names}, {d.mv.symbol})",
                     linked_launches=len(others))
    return _pass(7, f"no decoys among {len(registry.records)} launches seen "
                    f"in 24h", linked_launches=len(others))


def layer_sellable(d: Dossier, cfg: NightConfig) -> LayerResult:
    r = d.rug
    if r is None:
        return _unverified(8, d.rug_error or "no RugCheck report")
    fails = []
    if r.insiders_detected > cfg.max_insiders:
        fails.append(f"{r.insiders_detected} insider wallets detected")
    if d.mv.sells_h1 < cfg.min_sells_h1:
        fails.append(f"only {d.mv.sells_h1} sells in the last hour: "
                     "can people sell?")
    if fails:
        return _fail(8, "; ".join(fails))
    return _pass(8, f"{d.mv.sells_h1} sells in the last hour, no insiders")


class Bear:
    """Runs the layers, cheapest first. The first failure is a veto, and the
    remaining layers are not run: the answer is already no."""

    def __init__(self, cfg: NightConfig, registry: LaunchRegistry) -> None:
        self.cfg = cfg
        self.registry = registry

    def _keep(self, r: LayerResult) -> LayerResult:
        if r.status is Status.UNVERIFIED and not self.cfg.unverified_fails:
            return LayerResult(r.layer, r.name, Status.PASS,
                               f"not checked ({r.reason})", r.metrics)
        return r

    def examine(self, d: Dossier, now: float,
                block0: Callable[[], Block0Evidence]) -> BearVerdict:
        cfg = self.cfg
        creator = d.rug.creator if d.rug else None
        if creator:  # every launch the Bear sees feeds the decoy memory
            self.registry.add(LaunchRecord(d.mv.mint, d.mv.symbol, creator,
                                           None, now))
        cheap = [
            lambda: layer_contract(d, cfg),
            lambda: layer_liquidity(d, cfg),
            lambda: layer_holders(d, cfg),
            lambda: layer_dev_bag(d, cfg),
            lambda: layer_copycat(d, cfg),
            lambda: layer_sellable(d, cfg),
        ]
        done: list[LayerResult] = []
        for run in cheap:
            done.append(self._keep(run()))
            if not done[-1].passed:
                return self._verdict(done)
        ev = block0()  # the expensive part: dozens of chain reads
        if creator and ev.creator_funder:
            self.registry.add(LaunchRecord(d.mv.mint, d.mv.symbol, creator,
                                           ev.creator_funder, now))
        for run in (lambda: layer_decoys(d, self.registry, ev.creator_funder, cfg, now),
                    lambda: layer_dev_sold(d, ev, cfg),
                    lambda: analyze_block0(ev, cfg)):
            done.append(self._keep(run()))
            if not done[-1].passed:
                break
        return self._verdict(done)

    @staticmethod
    def _verdict(done: list[LayerResult]) -> BearVerdict:
        ran = {r.layer for r in done}
        skipped = [LAYERS[n] for n in sorted(LAYERS) if n not in ran]
        return BearVerdict(sorted(done, key=lambda r: r.layer), skipped)


# ---------------------------------------------------------------------------
# The Judge
# ---------------------------------------------------------------------------
def in_paranoid_window(now: float, token_created_ts: Optional[float],
                       cfg: NightConfig) -> bool:
    """'Tokens created after December 4 get max half the normal position cap
    for their first 2 weeks.' The Judge is paranoid for the two weeks after
    the Block0 fee starts; a token whose start time is unknown is treated as
    new."""
    d = date.fromisoformat(cfg.paranoid_from)
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
    end = start + cfg.paranoid_days * 86_400
    if not (start <= now < end):
        return False
    return token_created_ts is None or token_created_ts >= start


def _clean_line(bear: BearVerdict) -> str:
    words = {1: "clean contract", 3: "real holders", 5: "no dev sells",
             9: "no block-0 bundle"}
    return ", ".join(w for n, w in words.items()
                     if any(r.layer == n and r.passed for r in bear.layers))


def judge(bull: BullCase, bear: BearVerdict, mv: MarketView, cash_usd: float,
          open_positions: int, cfg: NightConfig, now: float) -> JudgeDecision:
    def skip(line: str) -> JudgeDecision:
        return JudgeDecision(now, mv.mint, mv.symbol, "SKIP", 0.0, 0.0,
                             f"SKIP {mv.symbol}: {line}", False, bull, bear)

    if bear.veto:
        f = bear.first_failure()
        return skip(f"Bear veto (final) - {f.name}: {f.reason}")
    if not bull.ok:
        return skip("no case - " + "; ".join(bull.reasons))
    if open_positions >= cfg.max_open_positions:
        return skip(f"already holding {open_positions} coins")

    pct = cfg.size_min_pct + (cfg.size_max_pct - cfg.size_min_pct) * bull.score
    paranoid = in_paranoid_window(now, mv.pair_created_ts, cfg)
    cap = cfg.size_max_pct * (cfg.paranoid_cap_mult if paranoid else 1.0)
    pct = min(pct, cap)
    notional = round(cash_usd * pct, 2)
    if notional < cfg.min_order_usd:
        return skip(f"order ${notional:.2f} is below ${cfg.min_order_usd:.2f}")
    why = "; ".join(x for x in (_clean_line(bear), "; ".join(bull.reasons)) if x)
    cap_note = " (paranoid half cap)" if paranoid else ""
    line = (f"BUY {mv.symbol} with {pct:.0%} of the balance{cap_note} "
            f"(${notional:.2f}): {why}")
    return JudgeDecision(now, mv.mint, mv.symbol, "BUY", pct, notional, line,
                         paranoid, bull, bear)
