"""The simulated night: everything the desk's tools can see.

The desk prompt needs data that Cody's base market does not carry:

* deployer wallets and who funded them (GUARD traces 3 hops back),
* a roster of smart-money wallets with 30-day hit rates (WHALE tracks 140),
* posts and the accounts behind them (PULSE counts people, not posts),
* two RPC endpoints with latency spikes and stale data (TRIP races them).

`NightWorld` builds all of it from one seed on top of Cody's `SyntheticToken`,
so the same seed always gives the same night. Agents never touch this object
directly: they call it through the desk's tool runner, which is where broken
tools are caught.

Ground truth (a token's `kind`) lives here and is used to generate the data.
Nothing the agents receive exposes it.
"""
from __future__ import annotations

import bisect
import math
import random
from dataclasses import dataclass, field

from ..backtest.market import SyntheticToken, _make_token
from ..models import TokenSnapshot
from .config import NightConfig

TOKEN_LIFE_S = 6 * 3600


class ToolFailure(RuntimeError):
    """A tool call failed. The desk retries a bounded number of times."""


@dataclass
class NightToken(SyntheticToken):
    """Cody's synthetic token with rougher candles. The base market moves in
    smooth +-2% ramps, which flatters any stop or trail; real launches do not."""
    noise_mult: float = 3.0

    def _noise(self, t: float, amp: float = 0.02) -> float:
        return super()._noise(t, amp * self.noise_mult)


def _upside(tok: SyntheticToken) -> float:
    """0..1: how far this pump really runs (hidden from the agents)."""
    return max(0.0, min(1.0, (tok.peak_mult - 1.05) / 2.5))


@dataclass(frozen=True)
class SocialObs:
    posts: int
    accounts: int


@dataclass(frozen=True)
class WalletBuy:
    wallet: str
    ts: float


@dataclass(frozen=True)
class RpcReading:
    name: str
    latency_ms: float
    data_age_s: float


@dataclass
class _SocialProfile:
    organic_accounts: float
    organic_ratio: float
    campaign_accounts: int
    campaign_posts_per_account: float


@dataclass
class _Episode:
    start: float
    end: float
    level: float


@dataclass
class NightWorld:
    config: NightConfig
    tokens: list[SyntheticToken] = field(default_factory=list)
    deployer_of_mint: dict[str, str] = field(default_factory=dict)
    funder: dict[str, str | None] = field(default_factory=dict)
    wallet_created: dict[str, float] = field(default_factory=dict)
    buys_by_mint: dict[str, list[WalletBuy]] = field(default_factory=dict)
    history_by_wallet: dict[str, list[tuple[float, bool]]] = field(default_factory=dict)
    social: dict[str, _SocialProfile] = field(default_factory=dict)
    rpc_a_outages: list[_Episode] = field(default_factory=list)
    rpc_b_stale: list[_Episode] = field(default_factory=list)
    congestion: list[_Episode] = field(default_factory=list)
    start_ts: float = 0.0
    end_ts: float = 0.0
    broken_tools: set[str] = field(default_factory=set)  # fault injection
    _launch_index: list[float] = field(default_factory=list)
    _by_mint: dict[str, SyntheticToken] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------
    @classmethod
    def build(cls, config: NightConfig, nights: int = 1) -> "NightWorld":
        s = config.session
        w = cls(config=config)
        rng = random.Random(s.seed)
        w.start_ts = 0.0
        w.end_ts = (nights - 1) * 86_400.0 + s.hours * 3600.0
        span_lo = -s.history_days * 86_400.0
        span_hi = w.end_ts
        n = int((span_hi - span_lo) / 86_400.0 * s.tokens_per_day)
        for i in range(n):
            base = _make_token(rng, i, rng.uniform(span_lo, span_hi))
            tok = NightToken(**{**base.__dict__, "mint": f"MINT{i:06d}"})
            if tok.kind == "pump":
                # heavy tail: most pumps fizzle, a few run. Median peak 1.7x
                # from launch, so many never pay 1.6x from where the desk buys.
                tok.peak_mult = max(1.05, math.exp(rng.gauss(math.log(1.7), 0.55)))
            w.tokens.append(tok)
        w.tokens.sort(key=lambda t: t.launch_ts)
        w._launch_index = [t.launch_ts for t in w.tokens]
        w._by_mint = {t.mint: t for t in w.tokens}
        w._build_deployers(rng, span_lo)
        w._build_wallets(rng)
        w._build_social(rng)
        w._build_rpcs(rng, span_lo, span_hi)
        return w

    def _new_wallet(self, prefix: str, idx: int, funder: str | None,
                    created: float) -> str:
        addr = f"{prefix}{idx:06d}"
        self.funder[addr] = funder
        self.wallet_created[addr] = created
        return addr

    def _build_deployers(self, rng: random.Random, span_lo: float) -> None:
        """Good and bad funding families. Rugs mostly come from bad families,
        through fresh wallets funded 1-3 hops below a known bad actor; some
        come from brand-new families that no trace can catch."""
        counter = 0
        root_ts = span_lo - 120 * 86_400.0
        good, bad = [], []
        for _ in range(40):
            counter += 1
            good.append([self._new_wallet("DEPG", counter, None, root_ts)])
        for _ in range(12):
            counter += 1
            bad.append([self._new_wallet("DEPB", counter, None, root_ts)])
        for tok in self.tokens:
            scam = tok.kind in ("rug", "honeypot")
            if scam and rng.random() < 0.12:
                counter += 1   # a fresh family: invisible to lineage tracing
                fam = [self._new_wallet("DEPN", counter, None,
                                        tok.launch_ts - rng.uniform(3600, 86_400))]
                bad.append(fam)
            elif scam and rng.random() >= 0.85:
                # a scammer funded straight from a clean family's root (think a
                # shared exchange wallet): one hop, and nobody funds from it
                fam = rng.choice(good)
                counter += 1
                self.deployer_of_mint[tok.mint] = self._new_wallet(
                    "DEP", counter, fam[0], tok.launch_ts - rng.uniform(600, 86_400))
                continue
            elif scam:
                fam = rng.choice(bad)
            else:
                fam = rng.choice(good) if rng.random() < 0.92 else rng.choice(bad)
            reuse = 0.15 if fam in bad else 0.55
            if len(fam) > 1 and rng.random() < reuse:
                dep = rng.choice(fam[1:])
            else:
                parent = rng.choice(fam[-6:])
                counter += 1
                age = (rng.uniform(600, 2 * 86_400) if fam in bad
                       else rng.uniform(86_400, 60 * 86_400))
                dep = self._new_wallet("DEP", counter, parent, tok.launch_ts - age)
                fam.append(dep)
            self.deployer_of_mint[tok.mint] = dep

    def _build_wallets(self, rng: random.Random) -> None:
        """A roster of 420 traders. Skill decides what they buy and how often
        a trade resolves as a hit; hit rates are only known once resolved."""
        roster = [(f"WAL{i:04d}", rng.random() ** 1.3) for i in range(420)]
        sig = self.config.session.signal_strength
        weights = {
            "pump": [0.15 + s for _, s in roster],
            "slow": [0.30 + s for _, s in roster],
            "flat": [1.0 for _ in roster],
            "rug": [1.15 - s for _, s in roster],
            "honeypot": [1.15 - s for _, s in roster],
        }
        hit_p = {
            "pump": lambda s: 0.35 + 0.55 * s,
            "slow": lambda s: 0.55 + 0.30 * s,
            "flat": lambda s: 0.25 + 0.25 * s,
            "rug": lambda s: 0.05 + 0.45 * s,
            "honeypot": lambda s: 0.0,
        }
        for tok in self.tokens:
            k = rng.randint(3, 16)
            wts = weights[tok.kind]
            if tok.kind == "pump" and sig > 0:
                # skilled wallets crowd into the pumps that will really run
                run = _upside(tok)
                wts = [0.15 + s * (1 + sig * 3 * (run - 0.5)) for _, s in roster]
                wts = [max(0.02, x) for x in wts]
            picks = rng.choices(range(len(roster)), weights=wts, k=k)
            buys = []
            for idx in set(picks):
                addr, skill = roster[idx]
                # skilled wallets get in earlier
                entry = tok.launch_ts + rng.uniform(20, 300 + 1500 * (1 - skill))
                buys.append(WalletBuy(addr, entry))
                resolve = entry + rng.uniform(1800, 4 * 3600)
                hit = rng.random() < hit_p[tok.kind](skill)
                self.history_by_wallet.setdefault(addr, []).append((resolve, hit))
            buys.sort(key=lambda b: b.ts)
            self.buys_by_mint[tok.mint] = buys
        for hist in self.history_by_wallet.values():
            hist.sort()

    def _build_social(self, rng: random.Random) -> None:
        campaign_p = {"pump": 0.15, "slow": 0.10, "flat": 0.30,
                      "rug": 0.70, "honeypot": 0.75}
        for tok in self.tokens:
            if rng.random() < campaign_p[tok.kind]:
                prof = _SocialProfile(
                    organic_accounts=rng.uniform(5, 40),
                    organic_ratio=rng.uniform(1.1, 2.0),
                    campaign_accounts=rng.randint(3, 9),
                    campaign_posts_per_account=rng.uniform(8, 25))
            else:
                scale = 0.5 + min(2.0, tok.base_vol_5m / 15_000.0)
                if tok.kind == "pump":
                    sig = self.config.session.signal_strength
                    scale *= max(0.2, 1.0 + sig * 2 * (_upside(tok) - 0.5))
                prof = _SocialProfile(
                    organic_accounts=rng.uniform(30, 260) * scale,
                    organic_ratio=rng.uniform(1.1, 2.6),
                    campaign_accounts=0, campaign_posts_per_account=0.0)
            self.social[tok.mint] = prof

    def _build_rpcs(self, rng: random.Random, lo: float, hi: float) -> None:
        def episodes(mean_gap_s: float, dur_lo: float, dur_hi: float,
                     lvl_lo: float, lvl_hi: float) -> list[_Episode]:
            out, t = [], lo
            while t < hi:
                t += rng.expovariate(1.0 / mean_gap_s)
                d = rng.uniform(dur_lo, dur_hi)
                out.append(_Episode(t, t + d, rng.uniform(lvl_lo, lvl_hi)))
                t += d
            return out
        self.rpc_a_outages = episodes(3 * 3600, 120, 900, 1200, 4000)
        self.rpc_b_stale = episodes(2.5 * 3600, 180, 1200, 3.0, 10.0)
        # chain congestion hits both endpoints at once: this is what trips
        self.congestion = episodes(10 * 3600, 120, 900, 1.0, 1.0)

    # ------------------------------------------------------------------
    # tools (what the agents may call, through the desk's tool runner)
    # ------------------------------------------------------------------
    def _check(self, tool: str) -> None:
        if tool in self.broken_tools:
            raise ToolFailure(f"{tool}: endpoint returned 503")

    def snapshots(self, ts: float) -> dict[str, TokenSnapshot]:
        self._check("snapshots")
        hi = bisect.bisect_right(self._launch_index, ts)
        lo = bisect.bisect_left(self._launch_index, ts - TOKEN_LIFE_S)
        out = {}
        for tok in self.tokens[lo:hi]:
            snap = tok.snapshot(ts)
            if snap.price > 0 and snap.liquidity_usd > 0:
                out[tok.mint] = snap
        return out

    def token_alive(self, mint: str, ts: float) -> bool:
        tok = self._token(mint)
        return tok is not None and 0 <= ts - tok.launch_ts <= TOKEN_LIFE_S

    def _token(self, mint: str) -> SyntheticToken | None:
        return self._by_mint.get(mint)

    def deployer(self, mint: str) -> str:
        self._check("deployer")
        return self.deployer_of_mint[mint]

    def lineage(self, wallet: str, hops: int) -> list[str]:
        """The wallet's funders, nearest first, up to `hops` back."""
        self._check("lineage")
        out, cur = [], self.funder.get(wallet)
        while cur is not None and len(out) < hops:
            out.append(cur)
            cur = self.funder.get(cur)
        return out

    def wallet_age_s(self, wallet: str, ts: float) -> float:
        return max(0.0, ts - self.wallet_created.get(wallet, ts))

    def sell_simulation_ok(self, mint: str, ts: float) -> bool:
        """A simulated sell, as a honeypot checker would run."""
        self._check("sell_sim")
        tok = self._token(mint)
        return not (tok and tok.honeypot)

    def social_obs(self, mint: str, ts: float) -> SocialObs:
        self._check("social")
        tok, prof = self._token(mint), self.social[mint]
        age = max(0.0, ts - tok.launch_ts)
        org_acc = prof.organic_accounts * (1 - math.exp(-age / 900.0))
        org_posts = org_acc * prof.organic_ratio
        camp_acc = prof.campaign_accounts if age > 60 else 0
        camp_posts = (prof.campaign_accounts * prof.campaign_posts_per_account
                      * (1 - math.exp(-age / 300.0)))
        return SocialObs(posts=int(org_posts + camp_posts),
                         accounts=int(org_acc) + camp_acc)

    def wallet_buys(self, mint: str, ts: float) -> list[WalletBuy]:
        self._check("wallets")
        return [b for b in self.buys_by_mint.get(mint, []) if b.ts <= ts]

    def wallet_hit_rates(self, ts: float, lookback_s: float,
                         min_trades: int) -> dict[str, tuple[float, int]]:
        """Hit rate over trades that RESOLVED in [ts - lookback, ts]."""
        self._check("wallets")
        out = {}
        for addr, hist in self.history_by_wallet.items():
            lo = bisect.bisect_left(hist, (ts - lookback_s, False))
            hi = bisect.bisect_right(hist, (ts, True))
            window = hist[lo:hi]
            if len(window) >= min_trades:
                out[addr] = (sum(h for _, h in window) / len(window), len(window))
        return out

    def rpc_race(self, ts: float) -> list[RpcReading]:
        self._check("rpc")
        r = random.Random(f"{self.config.session.seed}:rpc:{int(ts)}")
        a_lat, a_age = r.uniform(80, 260), r.uniform(0.2, 0.8)
        b_lat, b_age = r.uniform(150, 420), r.uniform(0.3, 1.2)
        for ep in self.rpc_a_outages:
            if ep.start <= ts < ep.end:
                a_lat = ep.level
        for ep in self.rpc_b_stale:
            if ep.start <= ts < ep.end:
                b_age = ep.level
        for ep in self.congestion:
            if ep.start <= ts < ep.end:
                a_lat = max(a_lat, r.uniform(950, 2500))
                b_lat = max(b_lat, r.uniform(950, 2500))
        return [RpcReading("rpc-a", a_lat, a_age), RpcReading("rpc-b", b_lat, b_age)]
