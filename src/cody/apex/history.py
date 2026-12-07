"""Minute-bar history for the APEX-MICRO backtest.

Two sources, one format (``TokenBars``):

* ``collect_geckoterminal`` downloads real 1-minute candles for a sample of
  young Solana pools, plus the leader asset (WIF) for the correlation exit,
  and saves them as one gzipped JSON file so a backtest can be re-run offline.
* ``synthetic_tokens`` turns Cody's deterministic synthetic market into the
  same format.

Selection bias, stated once: GeckoTerminal only lists pools by *current*
activity (its "new pools" list reaches back a few minutes). The real sample
is therefore "the most-traded young pools at collection time". Tokens that
died quietly without volume are missing, which flatters a long-only strategy.
"""
from __future__ import annotations

import gzip
import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import feeds

GT = "https://api.geckoterminal.com/api/v2"
MAJORS = {
    "So11111111111111111111111111111111111111112",   # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"

# Forensic profile used when replaying real candles. Historical contract and
# holder data does not exist for free, so the backtest assumes every token
# passed the gates with a typical clean score: top 10 at 15% (5 points) and
# unknown deployer history (5 points) give rug risk 10, i.e. Tier 2 at best.
ASSUMED_CLEAN = dict(honeypot=False, buy_tax=0.0, sell_tax=0.0, mint_frozen=True,
                     owner_controls=False, lp_status="assumed", lp_locked_pct=1.0,
                     top10_holder_pct=0.15, insider_clustering=False,
                     insider_supply_pct=0.0, dev_rugged_before=None)


@dataclass
class TokenBars:
    """Gap-filled 1-minute bars for one token. Bar ``i`` opens at t0 + 60*i."""
    symbol: str
    address: str
    pool: str
    chain: str
    t0: int
    o: list[float]
    h: list[float]
    l: list[float]
    c: list[float]
    v: list[float]
    supply: float                          # market cap = price * supply
    liq_ref_usd: float = 0.0               # pool liquidity when price was price_ref
    price_ref: float = 0.0
    liq: Optional[list[float]] = None      # explicit liquidity per bar (synthetic)
    forensics: dict[str, Any] = field(default_factory=lambda: dict(ASSUMED_CLEAN))
    source: str = ""
    _cv: list[float] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        cv, s = [0.0], 0.0
        for x in self.v:
            s += x
            cv.append(s)
        self._cv = cv

    def __len__(self) -> int:
        return len(self.c)

    @property
    def t_end(self) -> int:
        return self.t0 + 60 * (len(self.c) - 1)

    def index(self, ts: int) -> Optional[int]:
        i = (ts - self.t0) // 60
        return i if 0 <= i < len(self.c) else None

    def volume(self, i: int, n: int) -> float:
        """Volume of the last ``n`` bars ending at bar ``i`` (inclusive)."""
        return self._cv[i + 1] - self._cv[max(0, i + 1 - n)]

    def liquidity(self, i: int) -> float:
        if self.liq is not None:
            return self.liq[i]
        if self.price_ref <= 0 or self.c[i] <= 0:
            return self.liq_ref_usd
        # constant-product pool with no adds or removes: liquidity ~ sqrt(price)
        return self.liq_ref_usd * math.sqrt(self.c[i] / self.price_ref)


def gap_fill(rows: list[list[float]]) -> tuple[int, list[float], list[float],
                                                list[float], list[float], list[float]]:
    """Sort candles, align to the minute, fill silent minutes with flat bars."""
    by_ts: dict[int, list[float]] = {}
    for r in rows:
        by_ts[int(r[0]) // 60 * 60] = [float(x) for x in r[1:6]]
    if not by_ts:
        raise ValueError("no candles")
    ts = sorted(by_ts)
    t0, o, h, l, c, v = ts[0], [], [], [], [], []
    prev = by_ts[ts[0]][0]
    for t in range(ts[0], ts[-1] + 60, 60):
        bar = by_ts.get(t)
        if bar is None:
            bar = [prev, prev, prev, prev, 0.0]
        o.append(bar[0]); h.append(bar[1]); l.append(bar[2]); c.append(bar[3])
        v.append(bar[4])
        prev = bar[3]
    return t0, o, h, l, c, v


# ---------------------------------------------------------------------------
# Dataset file
# ---------------------------------------------------------------------------
def dataset_addresses(path: str | Path) -> set[str]:
    """Token addresses in a saved dataset."""
    with gzip.open(Path(path), "rt", encoding="utf-8") as fh:
        return {t["address"] for t in json.load(fh)["tokens"]}


def save_dataset(path: str | Path, data: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        json.dump(data, fh)


def load_dataset(path: str | Path) -> tuple[list[TokenBars], Optional[TokenBars], dict]:
    tokens, leader, metas = load_datasets([path])
    return tokens, leader, metas[0]


def load_datasets(paths: list[str | Path]
                  ) -> tuple[list[TokenBars], Optional[TokenBars], list[dict]]:
    """Load and pool several datasets. A token that appears in more than one is
    kept once (first file wins). The leader's candles are merged by minute."""
    tokens: list[TokenBars] = []
    metas: list[dict] = []
    seen: set[str] = set()
    leader_rec: Optional[dict[str, Any]] = None
    leader_rows: list[list[float]] = []
    for path in paths:
        with gzip.open(Path(path), "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        for r in data["tokens"]:
            if r.get("bars") and r.get("address") not in seen:
                seen.add(r.get("address"))
                tokens.append(bars_from_record(r))
        lead = data.get("leader")
        if lead and lead.get("bars"):
            leader_rec = leader_rec or dict(lead)
            leader_rows += lead["bars"]
        metas.append(data.get("meta", {}))
    leader = None
    if leader_rec is not None:
        leader = bars_from_record({**leader_rec, "bars": leader_rows})
    return tokens, leader, metas


def bars_from_record(r: dict[str, Any]) -> TokenBars:
    t0, o, h, l, c, v = gap_fill(r["bars"])
    price_now = float(r.get("price_usd_now") or 0) or c[-1]
    fdv = float(r.get("fdv_usd_now") or 0)
    supply = fdv / price_now if price_now > 0 and fdv > 0 else 0.0
    return TokenBars(symbol=r.get("symbol", "?"), address=r.get("address", ""),
                     pool=r.get("pool", ""), chain=r.get("chain", "solana"), t0=t0,
                     o=o, h=h, l=l, c=c, v=v, supply=supply,
                     liq_ref_usd=float(r.get("reserve_usd_now") or 0),
                     price_ref=price_now, source=r.get("source", "geckoterminal"))


# ---------------------------------------------------------------------------
# GeckoTerminal collection
# ---------------------------------------------------------------------------
class Throttle:
    def __init__(self, min_interval_s: float) -> None:
        self.min_interval_s = min_interval_s
        self._last = 0.0

    def wait(self) -> None:
        gap = time.monotonic() - self._last
        if gap < self.min_interval_s:
            time.sleep(self.min_interval_s - gap)
        self._last = time.monotonic()


def _gt_get(url: str, throttle: Throttle, log: Callable[[str], None],
            fetch: Callable[[str], Any] | None = None, tries: int = 6) -> Any:
    fetch = fetch or (lambda u: feeds.http_json(u, retries=0))
    for _ in range(tries):
        throttle.wait()
        try:
            data = fetch(url)
        except RuntimeError as exc:
            if "429" in str(exc):
                log("  rate limited, waiting 65s")
                time.sleep(65)
                continue
            raise
        if isinstance(data, dict) and (data.get("status") or {}).get("error_code") == 429:
            log("  rate limited, waiting 65s")
            time.sleep(65)
            continue
        return data
    raise RuntimeError(f"gave up after {tries} rate-limited tries: {url}")


def _iso_to_ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _pool_row(p: dict[str, Any]) -> Optional[dict[str, Any]]:
    a = p.get("attributes") or {}
    rel = p.get("relationships") or {}
    base_id = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
    if not a.get("pool_created_at") or "_" not in base_id:
        return None
    return {
        "pool": a.get("address"), "name": a.get("name", ""),
        "symbol": (a.get("name", "?").split(" / ")[0]).strip(),
        "address": base_id.split("_", 1)[1],
        "dex": ((rel.get("dex") or {}).get("data") or {}).get("id", ""),
        "created": _iso_to_ts(a["pool_created_at"]),
        "price_usd_now": float(a.get("base_token_price_usd") or 0),
        "fdv_usd_now": float(a.get("fdv_usd") or 0),
        "reserve_usd_now": float(a.get("reserve_in_usd") or 0),
    }


def _fetch_bars(network: str, pool: str, start: int, end: int, throttle: Throttle,
                log: Callable[[str], None], fetch=None) -> list[list[float]]:
    rows: dict[int, list[float]] = {}
    before = end + 60
    for _ in range(math.ceil((end - start) / 60000) + 2):
        data = _gt_get(f"{GT}/networks/{network}/pools/{pool}/ohlcv/minute"
                       f"?aggregate=1&limit=1000&before_timestamp={before}",
                       throttle, log, fetch)
        page = (((data or {}).get("data") or {}).get("attributes") or {}).get(
            "ohlcv_list") or []
        if not page:
            break
        for r in page:
            if start - 60 <= r[0] <= end:
                rows[int(r[0])] = r
        earliest = min(int(r[0]) for r in page)
        if earliest <= start or len(page) < 1000:
            break
        before = earliest
    return [rows[t] for t in sorted(rows)]


def _read_json(p: Path) -> Any:
    return json.loads(p.read_text())


def _write_json(p: Path, data: Any) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(p)                                   # never leave half a file


def collect_geckoterminal(out: str | Path, network: str = "solana", max_pools: int = 60,
                          max_hours: float = 48.0, min_age_h: float = 2.0,
                          max_age_h: float = 72.0, top_pages: int = 4,
                          dex_pages: Optional[dict[str, int]] = None,
                          interval_s: float = 7.0, log: Callable[[str], None] = print,
                          fetch=None, fresh: bool = False,
                          exclude: Optional[set[str]] = None) -> dict[str, Any]:
    """Resumable: the pool list and each pool's candles are cached next to
    ``out`` (``<name>.cache/``) as they arrive, so an interrupted run picks up
    where it stopped. ``fresh=True`` starts over with a new pool list.
    ``exclude`` is a set of token addresses to skip, e.g. every token in an
    earlier dataset, so a second sample shares no tokens with the first."""
    dex_pages = dex_pages if dex_pages is not None else {
        "pumpswap": 5, "meteora-damm-v2": 2, "raydium": 2}
    throttle = Throttle(interval_s)
    out = Path(out)
    cache = out.parent / (out.name.split(".")[0] + ".cache")
    cache.mkdir(parents=True, exist_ok=True)
    pools_file = cache / "pools.json"
    if fresh:
        for f in cache.glob("*.json"):
            f.unlink()
    if pools_file.exists():
        listed = _read_json(pools_file)
        now, chosen = int(listed["listed_at"]), listed["pools"]
        log(f"resuming: {len(chosen)} pools listed at "
            f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(now))} UTC")
    else:
        now = int(time.time())
        chosen = _list_pools(network, now, max_pools, min_age_h, max_age_h, top_pages,
                             dex_pages, throttle, log, fetch, exclude or set())
        _write_json(pools_file, {"listed_at": now, "pools": chosen})
    return _download(out, cache, network, now, chosen, max_hours, min_age_h, max_age_h,
                     throttle, log, fetch)


def _list_pools(network: str, now: int, max_pools: int, min_age_h: float,
                max_age_h: float, top_pages: int, dex_pages: dict[str, int],
                throttle: Throttle, log: Callable[[str], None], fetch,
                exclude: set[str]) -> list[dict]:
    urls = [f"{GT}/networks/{network}/pools?page={p}&sort=h24_tx_count_desc"
            for p in range(1, top_pages + 1)]
    for dex, pages in dex_pages.items():
        urls += [f"{GT}/networks/{network}/dexes/{dex}/pools?page={p}"
                 f"&sort=h24_tx_count_desc" for p in range(1, pages + 1)]
    best: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for u in urls:
        try:
            data = _gt_get(u, throttle, log, fetch)
        except Exception as exc:                      # noqa: BLE001
            log(f"  listing failed: {exc}")
            continue
        for p in (data or {}).get("data") or []:
            row = _pool_row(p)
            if row is None or row["address"] in MAJORS or row["address"] in exclude:
                continue
            age_h = (now - row["created"]) / 3600.0
            if not (min_age_h <= age_h <= max_age_h) or row["fdv_usd_now"] > 1e9:
                continue
            prev = best.get(row["address"])
            if prev is None:
                order.append(row["address"])
            if prev is None or row["reserve_usd_now"] > prev["reserve_usd_now"]:
                best[row["address"]] = row
    chosen = [best[a] for a in order][:max_pools]
    log(f"{len(best)} young pools found"
        + (f" (after skipping {len(exclude)} known tokens)" if exclude else "")
        + f"; downloading candles for {len(chosen)}")
    return chosen


def _download(out: Path, cache: Path, network: str, now: int, chosen: list[dict],
              max_hours: float, min_age_h: float, max_age_h: float, throttle: Throttle,
              log: Callable[[str], None], fetch) -> dict[str, Any]:
    tokens = []
    for n, row in enumerate(chosen, 1):
        f = cache / f"{row['pool']}.json"
        if f.exists():
            tokens.append(_read_json(f))
            continue
        start = row["created"]
        end = min(now, int(start + max_hours * 3600))
        try:
            bars = _fetch_bars(network, row["pool"], start, end, throttle, log, fetch)
        except Exception as exc:                      # noqa: BLE001
            log(f"  [{n}/{len(chosen)}] {row['symbol']}: failed ({exc})")
            continue
        log(f"  [{n}/{len(chosen)}] {row['symbol']:<12} {row['dex']:<16} "
            f"{len(bars):>5} candles")
        rec = {**row, "chain": network, "source": "geckoterminal", "bars": bars}
        _write_json(f, rec)
        tokens.append(rec)

    leader = None
    lf = cache / "leader.json"
    with_bars = [t for t in tokens if t["bars"]]
    if lf.exists():
        leader = _read_json(lf)
    elif with_bars and network == "solana":
        t_lo = min(t["bars"][0][0] for t in with_bars)
        t_hi = max(t["bars"][-1][0] for t in with_bars)
        try:
            pools = _gt_get(f"{GT}/networks/{network}/tokens/{WIF}/pools?page=1",
                            throttle, log, fetch)
            rows = [r for r in (_pool_row(p) for p in pools.get("data") or []) if r]
            top = max(rows, key=lambda r: r["reserve_usd_now"])
            lbars = _fetch_bars(network, top["pool"], int(t_lo), int(t_hi), throttle,
                                log, fetch)
            leader = {**top, "chain": network, "source": "geckoterminal", "bars": lbars}
            _write_json(lf, leader)
            log(f"  leader WIF: {len(lbars)} candles")
        except Exception as exc:                      # noqa: BLE001
            log(f"  leader WIF failed: {exc}")

    data = {"meta": {"source": "geckoterminal", "network": network,
                     "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                   time.gmtime(now)),
                     "selection": (f"most-traded pools (24h tx count) created "
                                   f"{min_age_h:g}-{max_age_h:g}h before collection; "
                                   f"first {max_hours:g}h of each pool's life"),
                     "pools": len(tokens)},
            "tokens": tokens, "leader": leader}
    save_dataset(out, data)
    log(f"saved {len(tokens)} tokens to {out}")
    return data


# ---------------------------------------------------------------------------
# Cody's synthetic market in the same format
# ---------------------------------------------------------------------------
def synthetic_tokens(days: int = 30, seed: int = 7, tokens_per_day: float = 12.0,
                     mc_to_liquidity: float = 4.0) -> list[TokenBars]:
    """Each synthetic token becomes six hours of minute bars. The synthetic
    market has no supply, so market cap is set to ``mc_to_liquidity`` x the
    launch liquidity and moves with price. Holder-network and deployer data
    are not modelled and stay unknown (10 rug-risk points)."""
    from ..backtest.market import SyntheticMarket
    md = SyntheticMarket(days=days, seed=seed, tokens_per_day=tokens_per_day,
                         warmup_days=0).generate()
    out: list[TokenBars] = []
    for tok in md.tokens:
        t0 = int(math.ceil(tok.launch_ts / 60.0) * 60)
        ts = range(t0, int(tok.launch_ts + 6 * 3600), 60)
        px = [tok.price_at(t) for t in ts]
        if len(px) < 2 or min(px) <= 0:
            continue
        vol = [tok.volume_5m_at(t) / 5.0 for t in ts]
        liq = [tok.liquidity_at(t) for t in ts]
        forensics = dict(honeypot=tok.honeypot, buy_tax=0.0, sell_tax=0.0,
                         mint_frozen=tok.mint_revoked, owner_controls=False,
                         lp_status="burned_or_locked" if tok.lp_locked else "unlocked",
                         lp_locked_pct=1.0 if tok.lp_locked else 0.0,
                         top10_holder_pct=tok.top10, insider_clustering=None,
                         insider_supply_pct=None, dev_rugged_before=None)
        out.append(TokenBars(symbol=tok.symbol.lstrip("$"), address=tok.mint,
                             pool=tok.mint, chain="synthetic", t0=t0, o=px, h=px,
                             l=px, c=px, v=vol,
                             supply=mc_to_liquidity * tok.liq0 / tok.p0, liq=liq,
                             forensics=forensics, source=f"synthetic:{tok.kind}"))
    return out
