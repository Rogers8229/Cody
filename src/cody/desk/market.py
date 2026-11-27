"""A deterministic tape of new Solana pairs for the five-agent desk.

The existing `backtest.market` models a dozen launches a day. This desk claims
to scan ~1,500 a day, so it needs a different universe: most pairs never get
real liquidity, many are found hours late, and the ones that survive the
contract checks still mostly bleed out.

What each pair hides (`kind`, `quality`) the agents never see. What they see is
a `PairView`: liquidity, age, holder concentration, dev share, mint authority,
and a few noisy activity features that are *correlated* with the hidden outcome,
not equal to it. The Judge has an edge only to the degree those features carry
one.

Pair kinds:

* runner   — pumps to a heavy-tailed peak, then decays.
* fade     — a small bump, then a slow bleed. The common case.
* slow     — a grind upward with little volatility.
* rug      — liquidity pulled with no warning. Stops gap straight through.
* dev_dump — the dev wallet sends tokens toward an exchange, then the price
             craters a minute or two later. Rule 7 exists for this one.

Same seed in, same tape out.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Optional

KINDS = ("runner", "fade", "slow", "rug", "dev_dump")


@dataclass(frozen=True)
class PairView:
    """Everything an agent is allowed to read about a pair at one moment."""

    mint: str
    symbol: str
    ts: float
    age_s: float
    price: float
    liquidity_usd: float
    top10_pct: float
    dev_pct: float
    mint_renounced: bool
    lp_locked: bool
    holders: int
    buy_pressure: float     # share of recent trades that are buys, 0..1
    vol_liq_ratio: float    # 1h volume / liquidity
    change_15m: float
    dev_sent_to_exchange: bool


@dataclass
class Pair:
    mint: str
    symbol: str
    launch_ts: float
    discovered_age_s: float
    kind: str
    quality: float
    liq0: float
    top10_pct: float
    dev_pct: float
    mint_renounced: bool
    lp_locked: bool
    holders: int
    buy_pressure: float
    vol_liq_ratio: float
    peak_age_s: float
    peak_mult: float
    decay_per_h: float
    event_age_s: float          # rug pull / dev transfer / dev profit-take
    crash_lag_s: float
    noise_seed: int
    dev_takes_profit: bool = False

    @property
    def discovered_ts(self) -> float:
        return self.launch_ts + self.discovered_age_s

    # -- hidden price process ------------------------------------------------
    def _noise(self, t: float) -> float:
        """Minute-level chop. Memecoins wick; stops get tested."""
        r = random.Random(self.noise_seed * 1_000_003 + int(t // 60))
        return 1.0 + r.uniform(-0.05, 0.05)

    def _chop(self, age: float) -> float:
        return 1.0 + 0.10 * math.sin(age / 900.0 + (self.noise_seed % 97))

    def price_at(self, t: float) -> float:
        age = t - self.launch_ts
        if age < 0:
            return 0.0
        base = self._base_price(age)
        return max(1e-9, base * self._chop(age) * self._noise(t))

    def _base_price(self, age: float) -> float:
        h = age / 3600.0
        if self.kind == "runner":
            if age <= self.peak_age_s:
                x = age / self.peak_age_s
                p = 1.0 + (self.peak_mult - 1.0) * x * x
            else:
                p = self.peak_mult * math.exp(
                    -self.decay_per_h * (age - self.peak_age_s) / 3600.0)
            if self.dev_takes_profit and age >= self.event_age_s + self.crash_lag_s:
                p *= 0.35
            return p
        if self.kind == "slow":
            return 1.0 + 0.5 * (1.0 - math.exp(-h / 8.0))
        if self.kind == "fade":
            bump = 1.0 + (self.peak_mult - 1.0) * math.exp(
                -((age - self.peak_age_s) / max(self.peak_age_s, 60.0)) ** 2)
            return bump * math.exp(-self.decay_per_h * h)
        if self.kind in ("rug", "dev_dump"):
            crash_at = self.event_age_s + (
                self.crash_lag_s if self.kind == "dev_dump" else 0.0)
            pre = 1.0 + (self.peak_mult - 1.0) * min(1.0, age / max(self.event_age_s, 1.0))
            if age >= crash_at:
                return pre * (0.03 if self.kind == "rug" else 0.09)
            return pre
        raise ValueError(self.kind)

    def liquidity_at(self, t: float) -> float:
        age = t - self.launch_ts
        if age < 0:
            return 0.0
        if self.kind == "rug" and age >= self.event_age_s:
            return self.liq0 * 0.02
        rel = self._base_price(age)
        return self.liq0 * max(0.05, math.sqrt(max(rel, 1e-9)))

    def dev_sent_at(self, t: float) -> bool:
        age = t - self.launch_ts
        if self.kind == "dev_dump" or (self.kind == "runner" and self.dev_takes_profit):
            return age >= self.event_age_s
        return False

    def view(self, t: float) -> PairView:
        age = max(0.0, t - self.launch_ts)
        p = self.price_at(t)
        p15 = self.price_at(max(self.launch_ts, t - 900))
        return PairView(
            mint=self.mint, symbol=self.symbol, ts=t, age_s=age, price=p,
            liquidity_usd=self.liquidity_at(t), top10_pct=self.top10_pct,
            dev_pct=self.dev_pct, mint_renounced=self.mint_renounced,
            lp_locked=self.lp_locked, holders=self.holders,
            buy_pressure=self.buy_pressure, vol_liq_ratio=self.vol_liq_ratio,
            change_15m=(p / p15 - 1.0) if p15 > 0 else 0.0,
            dev_sent_to_exchange=self.dev_sent_at(t),
        )


def _sym(rng: random.Random) -> str:
    return "$" + "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
                         for _ in range(rng.randint(3, 6)))


def _kind_for(q: float, rng: random.Random) -> str:
    # Better hidden quality shifts the odds; it never guarantees the outcome.
    w = {
        "runner": 0.04 + 0.16 * q,
        "fade": 0.58 - 0.18 * q,
        "slow": 0.05 + 0.06 * q,
        "rug": 0.17 - 0.10 * q,
        "dev_dump": 0.16 - 0.10 * q,
    }
    return rng.choices(list(w), weights=list(w.values()))[0]


def make_pair(rng: random.Random, idx: int, launch_ts: float) -> Pair:
    q = rng.random()
    kind = _kind_for(q, rng)
    scammy = kind in ("rug", "dev_dump")

    # Most launches never reach real liquidity. Median ~ $3k.
    liq0 = math.exp(rng.gauss(math.log(3_000), 1.15))
    # Discovery lag: most are seen within the hour, a tail is found hours late
    # (indexed after a migration, or after it first trends).
    if rng.random() < 0.80:
        discovered = rng.expovariate(1 / 1200.0)
    else:
        discovered = rng.uniform(3600.0, 20 * 3600.0)

    if scammy:
        top10 = rng.uniform(0.22, 0.75)
        dev = rng.uniform(0.01, 0.20)
        renounced = rng.random() < 0.55
        lp_locked = rng.random() < 0.40
    else:
        top10 = rng.uniform(0.12, 0.55)
        dev = rng.uniform(0.0, 0.09)
        renounced = rng.random() < 0.85
        lp_locked = rng.random() < 0.75

    def noisy(x: float, sd: float) -> float:
        return min(1.0, max(0.0, x + rng.gauss(0, sd)))

    # Observable activity carries a noisy read of q. Scams fake activity well.
    signal_q = noisy(q, 0.25) if not scammy else noisy(0.55, 0.25)
    holders = int(80 + 2400 * signal_q * rng.uniform(0.6, 1.4))
    buy_pressure = noisy(0.42 + 0.30 * signal_q, 0.08)
    vol_liq = max(0.05, rng.gauss(0.5 + 2.5 * signal_q, 0.6))

    peak_mult = {
        "runner": 1.8 + math.exp(rng.gauss(math.log(2.2), 0.9)),
        "fade": rng.uniform(1.0, 1.35),
        "slow": 1.0,
        "rug": rng.uniform(1.05, 1.6),
        "dev_dump": rng.uniform(1.05, 1.8),
    }[kind]
    return Pair(
        mint=f"PAIR{idx:06d}", symbol=_sym(rng), launch_ts=launch_ts,
        discovered_age_s=discovered, kind=kind, quality=q, liq0=liq0,
        top10_pct=top10, dev_pct=dev, mint_renounced=renounced,
        lp_locked=lp_locked, holders=holders, buy_pressure=buy_pressure,
        vol_liq_ratio=vol_liq,
        peak_age_s=rng.uniform(1200, 4 * 3600) if kind == "runner"
        else rng.uniform(300, 1800),
        peak_mult=peak_mult,
        decay_per_h=rng.uniform(0.15, 0.6) if kind != "fade"
        else rng.uniform(0.05, 0.25),
        event_age_s=discovered + rng.uniform(300, 4 * 3600),
        crash_lag_s=rng.uniform(40, 150),
        noise_seed=rng.randint(1, 1 << 30),
        dev_takes_profit=(kind == "runner" and rng.random() < 0.25),
    )


@dataclass
class PairTape:
    pairs: list[Pair]
    start_ts: float
    end_ts: float

    def discovered_between(self, lo: float, hi: float) -> list[Pair]:
        return [p for p in self.pairs if lo <= p.discovered_ts < hi]


@dataclass
class PairMarket:
    days: int = 9
    pairs_per_day: int = 1_578        # 14,200 over 9 days, as in the article
    seed: int = 7
    start_ts: float = 0.0

    def generate(self) -> PairTape:
        rng = random.Random(self.seed)
        span = self.days * 86_400.0
        n = self.days * self.pairs_per_day
        pairs = [make_pair(rng, i, self.start_ts + rng.uniform(0, span))
                 for i in range(n)]
        # The runner's dev profit-take fires after its peak, not before.
        for p in pairs:
            if p.dev_takes_profit:
                p.event_age_s = p.peak_age_s * rng.uniform(1.0, 1.6)
        pairs.sort(key=lambda p: p.discovered_ts)
        return PairTape(pairs=pairs, start_ts=self.start_ts,
                        end_ts=self.start_ts + span)


def find(tape: PairTape, mint: str) -> Optional[Pair]:
    return next((p for p in tape.pairs if p.mint == mint), None)
