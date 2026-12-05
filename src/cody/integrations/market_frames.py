"""Cody's synthetic market as pandas OHLCV bars, one DataFrame per token.

Cody's simulator sees one price per token per step. Bar-based libraries want
Open/High/Low/Close, so each bar here samples the token's price
``sub_samples`` times inside the bar. Bar close times sit on the simulator's
own clock (``start_ts + k * step_s``), so the features on a bar's close row
are exactly the features the simulator's Gambler saw at that moment.

Columns: Open, High, Low, Close, Volume, plus every field the Gambler and the
contract gate use, plus two precomputed booleans:

* ``signal``      — the Gambler entry rule (``signals.gambler_entry``)
* ``contract_ok`` — the contract gate (``signals.contract_ok``)
"""
from __future__ import annotations

from ..backtest.market import MarketData, SyntheticMarket, SyntheticToken
from ..config import Config
from ..signals import contract_ok, gambler_entry
from . import require


def generate_market(cfg: Config, seed: int | None = None) -> MarketData:
    """Build the same synthetic market the simulator would build."""
    return SyntheticMarket(
        days=cfg.backtest.days,
        step_s=cfg.backtest.step_s,
        seed=cfg.backtest.seed if seed is None else seed,
        tokens_per_day=cfg.backtest.tokens_per_day,
    ).generate()


def _token_rows(tok: SyntheticToken, md: MarketData, step: float,
                horizon_s: float, sub_samples: int) -> list[dict]:
    lo = max(md.start_ts, tok.launch_ts)
    hi = min(md.end_ts, tok.launch_ts + horizon_s)
    # first simulator grid point at or after `lo`
    k0 = int(-(-(lo - md.start_ts) // step))
    rows: list[dict] = []
    t = md.start_ts + k0 * step
    while t <= hi + 1e-9:
        if not tok.is_alive(t):
            t += step
            continue
        snap = tok.snapshot(t)
        if snap.price <= 0 or snap.liquidity_usd <= 0:
            t += step
            continue
        sub = [tok.price_at(t - step + step * (j + 1) / sub_samples)
               for j in range(sub_samples)]
        sub = [p for p in sub if p > 0] or [snap.price]
        rows.append({
            "ts": t,
            "Open": sub[0],
            "High": max(sub + [snap.price]),
            "Low": min(sub + [snap.price]),
            "Close": snap.price,
            "Volume": snap.volume_5m_usd * step / 300.0,
            "buy_pressure": snap.buy_pressure,
            "volume_surge": snap.volume_surge,
            "change_5m": snap.change_5m,
            "age_s": snap.age_s,
            "liquidity_usd": snap.liquidity_usd,
            "top10_holder_pct": snap.top10_holder_pct,
            "mint_authority_revoked": snap.mint_authority_revoked,
            "lp_locked": snap.lp_locked,
            "honeypot": snap.honeypot,
        })
        t += step
    return rows


def token_frames(cfg: Config, md: MarketData | None = None,
                 sub_samples: int = 4, min_bars: int = 10) -> dict:
    """Return ``{mint: DataFrame}`` for every token the Gambler could trade.

    Only the slice of each token's life that matters is built: from launch to
    the end of the entry window plus one full max-hold, so a 30-day run stays
    small (a few hundred frames of ~100 rows).
    """
    pd = require("pandas")
    md = md or generate_market(cfg)
    step = cfg.backtest.step_s
    horizon = (cfg.gambler.launch_window_s + cfg.risk.max_hold_s
               + 2 * step)
    frames: dict = {}
    for tok in md.tokens:
        if tok.launch_ts + cfg.gambler.launch_window_s < md.start_ts:
            continue
        if tok.launch_ts > md.end_ts:
            continue
        rows = _token_rows(tok, md, step, horizon, sub_samples)
        if len(rows) < min_bars:
            continue
        df = pd.DataFrame(rows)
        df.index = pd.to_datetime(df.pop("ts"), unit="s")
        df.index.name = "time"
        df["signal"] = gambler_entry(
            df["buy_pressure"], df["volume_surge"], df["change_5m"],
            df["age_s"], cfg.gambler)
        df["contract_ok"] = contract_ok(
            df["mint_authority_revoked"], df["lp_locked"], df["honeypot"],
            df["top10_holder_pct"], df["liquidity_usd"], df["age_s"],
            cfg.risk)
        df.attrs["mint"] = tok.mint
        df.attrs["symbol"] = tok.symbol
        df.attrs["kind"] = tok.kind
        frames[tok.mint] = df
    return frames
