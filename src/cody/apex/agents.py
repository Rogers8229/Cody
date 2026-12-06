"""The six APEX-MICRO agents. Five of them live here; the Judge is in judge.py.

Each agent returns an ``AgentReport``. ``rejects`` are hard gates: any entry
there sends the token home whatever the other agents say.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional

try:                                    # optional: same numbers, ~20x faster
    import numpy as _np
except ImportError:                     # pragma: no cover - numpy is optional
    _np = None

from .config import ApexConfig, ExecutorCfg, ForensicsCfg, QuantCfg
from .intel import TokenIntel


@dataclass
class AgentReport:
    name: str
    triggered: bool
    lines: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    rejects: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 1. Scout
# ---------------------------------------------------------------------------
def volume_velocity_pct(intel: TokenIntel) -> Optional[float]:
    """Last 5 minutes of volume against the hour's 5-minute average, in %.
    +150% means the last 5 minutes traded 2.5x the hourly pace.

    A pool younger than an hour has less than an hour of volume, so the pace
    is measured over its real age; dividing by 12 regardless would make every
    young token look like a surge."""
    if intel.volume_1h_usd <= 0:
        return None
    window = 60.0 if intel.age_min is None else min(intel.age_min, 60.0)
    if window < 10.0:
        return None                                  # too new to have a pace
    avg_5m = intel.volume_1h_usd * 5.0 / window
    return (intel.volume_5m_usd / avg_5m - 1.0) * 100.0


def scout(intel: TokenIntel, cfg: ApexConfig) -> AgentReport:
    c = cfg.scout
    r = AgentReport("SCOUT", False)
    vv = volume_velocity_pct(intel)
    wallets = intel.unique_wallets_15m
    r.metrics.update(volume_velocity_pct=vv, unique_wallets_15m=wallets,
                     market_cap_usd=intel.market_cap_usd)
    mc = intel.market_cap_usd
    if not (c.min_market_cap_usd <= mc <= c.max_market_cap_usd):
        r.rejects.append(f"market cap ${mc:,.0f} outside "
                         f"${c.min_market_cap_usd:,.0f}-${c.max_market_cap_usd:,.0f}")
    vv_txt = "n/a" if vv is None else f"{vv:+.0f}%"
    w_txt = "n/a" if wallets is None else (
        f"{wallets}" + (" (proxy: 5m buy count x3)" if intel.unique_wallets_is_proxy else ""))
    r.lines.append(f"Volume velocity (5m vs 1h pace): **{vv_txt}**. "
                   f"Buyers 15m: **{w_txt}**. MC: **${mc:,.0f}**.")
    # min_unique_wallets_15m <= 0 switches the buyer-count condition off
    # (the backtest does this: historical buyer counts are not available)
    wallets_on = c.min_unique_wallets_15m > 0
    wallets_ok = (not wallets_on) or (wallets is not None
                                      and wallets > c.min_unique_wallets_15m)
    r.triggered = vv is not None and vv > c.min_volume_velocity_pct and wallets_ok
    need = f"velocity > {c.min_volume_velocity_pct:.0f}%" + (
        f" and buyers > {c.min_unique_wallets_15m}" if wallets_on else
        " (buyer-count condition off)")
    r.lines.append("Trigger: " + ("**FIRED**" if r.triggered else
                                  f"not fired (needs {need})"))
    return r


# ---------------------------------------------------------------------------
# 2. Forensicist
# ---------------------------------------------------------------------------
def _fmt_bool(v: Optional[bool], yes: str, no: str) -> str:
    return "UNVERIFIED" if v is None else (yes if v else no)


def forensicist(intel: TokenIntel, cfg: ApexConfig) -> AgentReport:
    f: ForensicsCfg = cfg.forensics
    r = AgentReport("FORENSICIST", False)
    rej = r.rejects
    score = 0.0

    # --- hard gates: must be known and must pass ---
    if intel.honeypot is None:
        rej.append("honeypot status unverified")
    elif intel.honeypot:
        rej.append("honeypot: sells can be blocked")
    if intel.sell_tax is None:
        rej.append("sell tax unverified")
    elif intel.sell_tax > f.max_sell_tax:
        rej.append(f"sell tax {intel.sell_tax:.1%} > {f.max_sell_tax:.0%}")
    if intel.mint_frozen is None:
        rej.append("mint authority unverified")
    elif not intel.mint_frozen:
        rej.append("mint authority live: supply can be inflated")
    if intel.owner_controls is None:
        rej.append("owner controls unverified")
    elif intel.owner_controls:
        rej.append("owner can pause, blacklist or change fees")
    if intel.lp_locked_pct is None:
        rej.append("LP lock status unverified")
    elif intel.lp_locked_pct < f.min_lp_locked_pct:
        rej.append(f"LP unlocked: only {intel.lp_locked_pct:.0%} burned/locked "
                   f"(need {f.min_lp_locked_pct:.0%})")
    if intel.lp_lock_days is not None and intel.lp_lock_days < f.min_lp_lock_days \
            and intel.lp_status == "locked":
        rej.append(f"LP lock ends in {intel.lp_lock_days:.0f} days (< 1 year)")
    if intel.top10_holder_pct is None:
        rej.append("holder distribution unverified")
    elif intel.top10_holder_pct > f.max_top10_pct:
        rej.append(f"top 10 hold {intel.top10_holder_pct:.0%} (> {f.max_top10_pct:.0%})")
    if intel.insider_clustering:
        rej.append("insider clustering: top wallets linked")
    if intel.insider_supply_pct is not None and \
            intel.insider_supply_pct > f.max_insider_supply_pct:
        rej.append(f"insider network holds {intel.insider_supply_pct:.1%} of supply")
    if intel.dev_rugged_before:
        rej.append("deployer has rugged before")

    # --- score: how worried we are about what passed ---
    if intel.top10_holder_pct is not None:
        score += min(intel.top10_holder_pct / f.max_top10_pct, 2.0) * 10
    if intel.lp_locked_pct is not None:
        score += (1.0 - min(intel.lp_locked_pct, 1.0)) * 20
    tax = max(intel.sell_tax or 0.0, intel.buy_tax or 0.0)
    if tax > f.ideal_tax:
        score += min(tax / f.max_sell_tax, 2.0) * 10
    if intel.insider_supply_pct is not None:
        score += min(intel.insider_supply_pct / f.max_insider_supply_pct, 2.0) * 8
    else:
        score += 5          # unknown insider picture
    if intel.dev_rugged_before is None:
        score += 5          # unknown deployer history
    if intel.external_risk_score is not None:
        score += min(max(intel.external_risk_score, 0.0), 100.0) * 0.25
    for flag in intel.risk_flags:
        score += 12 if flag.startswith("danger") else 2
    if rej:
        score = max(score, 100.0)
    score = round(min(score, 100.0), 1)
    r.metrics["rug_risk"] = score

    r.lines += [
        f"Honeypot: {_fmt_bool(intel.honeypot, '**TRUE**', 'False')}. "
        f"Tax buy/sell: {_pct(intel.buy_tax)}/{_pct(intel.sell_tax)}.",
        f"Mint: {_fmt_bool(intel.mint_frozen, 'Frozen', '**LIVE**')}. "
        f"Owner controls: {_fmt_bool(intel.owner_controls, '**YES**', 'None')}.",
        f"LP: {intel.lp_status or 'UNVERIFIED'} ({_pct(intel.lp_locked_pct)} burned/locked"
        + (f", lock {intel.lp_lock_days:.0f}d" if intel.lp_lock_days is not None else "")
        + ").",
        f"Top 10 holders: {_pct(intel.top10_holder_pct)}. Insider network: "
        f"{_pct(intel.insider_supply_pct)} of supply. Dev history: "
        f"{_fmt_bool(intel.dev_rugged_before, '**RUGGED BEFORE**', 'clean')}.",
    ]
    if intel.risk_flags:
        r.lines.append("Flags: " + "; ".join(intel.risk_flags[:6]))
    level = "LOW" if score <= 10 else "MEDIUM" if score <= 20 else "HIGH"
    r.lines.append(f"**Rug Risk Score: {score:.0f}/100 ({level})**")
    if score > cfg.bankroll.max_rug_risk and not rej:
        rej.append(f"rug risk {score:.0f} > {cfg.bankroll.max_rug_risk:.0f}")
    r.triggered = not rej
    return r


def _pct(v: Optional[float]) -> str:
    return "n/a" if v is None else f"{v:.1%}"


# ---------------------------------------------------------------------------
# 3. Oracle
# ---------------------------------------------------------------------------
def oracle(intel: TokenIntel, cfg: ApexConfig) -> AgentReport:
    c = cfg.oracle
    r = AgentReport("ORACLE", False)
    has_data = intel.narrative_alignment is not None or intel.influencer_tier is not None
    r.metrics.update(narrative_alignment=intel.narrative_alignment,
                     influencer_tier=intel.influencer_tier,
                     x_mentions_1h=intel.x_mentions_1h)
    if not has_data:
        r.lines.append("**NO SOCIAL DATA.** No X/Telegram feed is connected; narrative "
                       "and influencer checks were not run.")
        if intel.socials:
            r.lines.append("Listed socials: " + ", ".join(intel.socials))
        return r
    r.lines.append(f"Narrative: **{intel.narrative or 'n/a'}** (alignment "
                   f"{intel.narrative_alignment if intel.narrative_alignment is not None else 'n/a'}). "
                   f"Mentions/1h: {intel.x_mentions_1h if intel.x_mentions_1h is not None else 'n/a'}. "
                   f"Polarity: {intel.sentiment_polarity if intel.sentiment_polarity is not None else 'n/a'}.")
    if intel.top_influencers:
        r.lines.append("Influencers: " + ", ".join(intel.top_influencers)
                       + f" (best tier {intel.influencer_tier})")
    r.triggered = (intel.narrative_alignment is not None
                   and intel.narrative_alignment > c.min_narrative_alignment
                   and intel.influencer_tier is not None
                   and intel.influencer_tier <= c.min_influencer_tier)
    r.lines.append("Trigger: " + ("**FIRED**" if r.triggered else "not fired"))
    return r


# ---------------------------------------------------------------------------
# 4. Quant
# ---------------------------------------------------------------------------
def rsi(closes: list[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for a, b in zip(closes[-period - 1:-1], closes[-period:]):
        d = b - a
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


@lru_cache(maxsize=8)
def _shock_sums(paths: int, horizon: int, df: float, seed: int) -> tuple[list, Any]:
    """Running sums of unit-variance Student-t shocks, one row per path.

    Drawn once per setting and reused, so every estimate sees the same random
    paths (common random numbers): two estimates differ only because their
    inputs differ. Returned as lists, plus a numpy copy when numpy is present.
    """
    rng = random.Random(seed)
    t_scale = math.sqrt((df - 2) / df) if df > 2 else 1.0
    rows: list[list[float]] = []
    for _ in range(paths):
        s, row = 0.0, []
        for _ in range(horizon):
            z = rng.gauss(0.0, 1.0)
            chi = rng.gammavariate(df / 2.0, 2.0)
            s += t_scale * z / math.sqrt(chi / df)
            row.append(s)
        rows.append(row)
    return rows, (_np.array(rows) if _np is not None else None)


def _first_touch_counts(drift: float, scale: float, up_l: float, down_l: float,
                        cfg: QuantCfg) -> tuple[int, int]:
    rows, arr = _shock_sums(cfg.paths, cfg.horizon_min, cfg.student_t_df, cfg.seed)
    h = cfg.horizon_min
    if arr is not None and _np is not None:
        x = drift * _np.arange(1, h + 1, dtype=float) + scale * arr
        up, dn = x >= up_l, x <= down_l
        first_up = _np.where(up.any(axis=1), up.argmax(axis=1), h)
        first_dn = _np.where(dn.any(axis=1), dn.argmax(axis=1), h)
        return int((first_up < first_dn).sum()), int((first_dn < first_up).sum())
    wins = losses = 0
    for row in rows:
        for k in range(h):
            x = drift * (k + 1) + scale * row[k]
            if x >= up_l:
                wins += 1
                break
            if x <= down_l:
                losses += 1
                break
    return wins, losses


def barrier_probability(closes: list[float], up: float, down: float, cfg: QuantCfg
                        ) -> Optional[dict[str, float]]:
    """Monte Carlo: chance price touches +up before -down within the horizon.

    Per-minute log returns are fitted from the candles. Innovations are
    Student-t (fat tails), scaled to the measured volatility. Drift is the
    measured trend times ``drift_shrink``: recent momentum partly persists.
    """
    px = [c for c in closes if c and c > 0]
    if len(px) < cfg.min_candles:
        return None
    rets = [math.log(b / a) for a, b in zip(px[:-1], px[1:])]
    n = len(rets)
    mu = sum(rets) / n
    var = sum((x - mu) ** 2 for x in rets) / max(n - 1, 1)
    sigma = math.sqrt(var)
    wins, losses = _first_touch_counts(mu * cfg.drift_shrink, sigma, math.log(1 + up),
                                       math.log(1 - down), cfg)
    return {"win_probability": 100.0 * wins / cfg.paths,
            "stop_probability": 100.0 * losses / cfg.paths,
            "sigma_1m": sigma, "mu_1m": mu}


def quant(intel: TokenIntel, cfg: ApexConfig) -> AgentReport:
    r = AgentReport("QUANT", False)
    closes = intel.closes_1m
    r1 = rsi(closes)
    closes_5m = closes[4::5] if len(closes) >= 5 else []
    r5 = rsi(closes_5m)
    tot = intel.buys_5m + intel.sells_5m
    imbalance = intel.buys_5m / tot if tot else None
    divergence = None
    if len(closes) >= 30 and len(intel.volumes_1m) >= 30:
        p_up = closes[-1] > closes[-15]
        v_recent = sum(intel.volumes_1m[-15:])
        v_prior = sum(intel.volumes_1m[-30:-15])
        divergence = bool(p_up and v_prior > 0 and v_recent < 0.7 * v_prior)
    mc = barrier_probability(closes, cfg.judge.tp1_gain, cfg.judge.stop_loss_pct, cfg.quant)
    wp = None if mc is None else round(mc["win_probability"], 1)
    r.metrics.update(rsi_1m=r1, rsi_5m=r5, buy_share_5m=imbalance,
                     volume_price_divergence=divergence, win_probability=wp,
                     monte_carlo=mc)
    r.lines.append(f"RSI 1m/5m: {_num(r1)}/{_num(r5)}. Buy share 5m: {_pct(imbalance)}. "
                   f"Price-up-on-falling-volume: "
                   f"{'n/a' if divergence is None else ('**YES**' if divergence else 'no')}.")
    if intel.whale_buys_5m is not None:
        r.lines.append(f"Whale buys (>0.5% supply) in 5m: {intel.whale_buys_5m}")
    if mc is None:
        r.lines.append(f"Monte Carlo: **not run** (needs {cfg.quant.min_candles}+ "
                       f"one-minute candles, have {len(closes)}).")
    else:
        r.lines.append(
            f"Monte Carlo ({cfg.quant.paths} paths, {cfg.quant.horizon_min}m, "
            f"sigma {mc['sigma_1m']:.2%}/min): P(+{cfg.judge.tp1_gain:.0%} before "
            f"-{cfg.judge.stop_loss_pct:.0%}) = **{wp:.1f}%**, P(stop first) = "
            f"{mc['stop_probability']:.1f}%.")
    r.lines.append(f"**Win Probability: {'n/a' if wp is None else f'{wp:.1f}%'}**")
    r.triggered = wp is not None and wp >= cfg.bankroll.min_win_probability
    return r


def _num(v: Optional[float]) -> str:
    return "n/a" if v is None else f"{v:.0f}"


# ---------------------------------------------------------------------------
# 5. Executor
# ---------------------------------------------------------------------------
@dataclass
class ExecutionPlan:
    slippage_tolerance: float
    expected_impact: float
    entry_cost_pct: float
    twap_slices: int
    abort: bool
    reason: str


def slippage_for_pool(liquidity_usd: float, c: ExecutorCfg) -> float:
    if liquidity_usd > c.deep_pool_usd:
        return c.slippage_deep
    if liquidity_usd >= c.shallow_pool_usd:
        return c.slippage_mid
    return c.slippage_shallow


def plan_execution(size_usd: float, liquidity_usd: float, c: ExecutorCfg) -> ExecutionPlan:
    """Expected cost of getting in: constant-product price impact on half the
    pool's liquidity, plus one transaction's gas. Slippage *tolerance* is the
    worst fill we accept; the 5% abort rule is on *expected* cost."""
    tol = slippage_for_pool(liquidity_usd, c)
    if size_usd <= 0 or liquidity_usd <= 0:
        return ExecutionPlan(tol, 0.0, 0.0, 0, True, "no size or no liquidity")
    quote_reserve = liquidity_usd / 2.0
    impact = size_usd / (quote_reserve + size_usd)
    cost = impact + c.gas_usd_per_tx / size_usd
    slices = max(1, math.ceil(size_usd / (c.twap_pool_frac * liquidity_usd)))
    abort = cost > c.max_entry_cost_pct
    reason = (f"expected entry cost {cost:.1%} (impact {impact:.2%} + gas "
              f"${c.gas_usd_per_tx:.2f}) {'>' if abort else '<='} "
              f"{c.max_entry_cost_pct:.0%}")
    return ExecutionPlan(tol, impact, cost, slices, abort, reason)
