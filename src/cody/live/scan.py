"""``cody scan``: live Solana memecoins through Cody's own gates.

The desk's rule is that contract checks are gates that reject the order, not
scores that lower it. This module applies that rule to the live market:

    discover -> prefilter -> deep check -> gate -> rank

* discover:   Jupiter top lists, GeckoTerminal trending pools and DexScreener
              boosted tokens (Solana only).
* prefilter:  liquidity and 24h-volume floors, so the slow checks are spent on
              tokens that could actually be traded.
* deep check: mint and freeze authority read from the chain itself, Token-2022
              extensions, holder concentration and LP lock from Rugcheck,
              organic volume from Jupiter, and a live Jupiter quote for selling
              ``scan.exit_test_usd`` of the token.
* gate:       ``risk.ContractGate``, the same gate the simulator runs, plus the
              exit-liquidity test. Data that cannot be read fails closed.
* rank:       a momentum score orders the tokens that passed. A score never
              rescues a token that failed a gate.
"""
from __future__ import annotations

import dataclasses
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..config import Config, RiskConfig
from ..models import GateResult, TokenSnapshot
from ..portfolio import fixed_fraction_size
from ..risk import ContractGate
from ..signals import gambler_entry
from . import feeds
from .feeds import FetchError, HttpClient

WINDOWS = ("m5", "h1", "h6", "h24")

# Majors, stablecoins and liquid-staking tokens are not memecoins. This is a
# convenience filter, not a safety check: spoofed tickers still face the gates.
SKIP_SYMBOLS = frozenset({
    "SOL", "WSOL", "USDC", "USDT", "USD1", "PYUSD", "USDE", "USDS", "USDG",
    "FDUSD", "DAI", "EURC", "ETH", "WETH", "BTC", "WBTC", "CBBTC", "JITOSOL",
    "MSOL", "BSOL", "JUPSOL", "INF", "HSOL", "BNSOL", "DSOL", "JSOL", "SSOL",
    "VSOL", "PSOL", "BBSOL", "STSOL", "JLP", "XAUT", "PAXG",
})

# Momentum score. Constants, not config, for the same reason as the Gambler's
# weights: a parameter sweep must not be able to quietly overfit them.
W_TREND = 0.35
W_VELOCITY = 0.25
W_ORGANIC = 0.25
W_BUYS = 0.15
TREND_FULL = 0.30     # a +30% blended 6h/24h move scores 1.0
VELOCITY_FULL = 3.0   # last hour at 3x the 24h hourly average scores 1.0
ORGANIC_FULL = 0.20   # 20% organic volume scores 1.0 (most trending coins: 0-2%)
EXTENDED_24H = 1.0    # flag (never gate) a coin up more than 100% in 24h


def _skip_symbol(symbol: str) -> bool:
    s = symbol.upper()
    return s in SKIP_SYMBOLS or "USD" in s  # stablecoin look-alikes too


def _f(x: Any) -> float:
    try:
        return float(x) if x is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return min(max(x, lo), hi)


# ---------------------------------------------------------------------------
# On-chain mint account
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MintInfo:
    program: str
    mint_authority: Optional[str]
    freeze_authority: Optional[str]
    decimals: int
    extensions: tuple[str, ...] = ()
    extension_risks: tuple[str, ...] = ()


def _extension_risk(ext: dict) -> Optional[str]:
    """Token-2022 extensions that let someone other than the holder block,
    seize or tax a transfer. Benign ones (metadata, pointers) return None."""
    name = ext.get("extension")
    state = ext.get("state") or {}
    if name == "nonTransferable":
        return "token is non-transferable"
    if name == "permanentDelegate" and state.get("delegate"):
        return "permanent delegate can move holders' tokens"
    if name == "transferHook" and state.get("programId"):
        return "transfer hook runs a program on every transfer"
    if name == "pausableConfig" and state.get("authority"):
        return "transfers can be paused"
    if name == "defaultAccountState" and state.get("accountState") == "frozen":
        return "new token accounts start frozen"
    if name == "transferFeeConfig":
        fees = [state.get(k) or {} for k in ("olderTransferFee", "newerTransferFee")]
        if any(_f(fee.get("transferFeeBasisPoints")) > 0 for fee in fees):
            return "transfer fee is charged"
        if state.get("transferFeeConfigAuthority"):
            return "transfer fee can be switched on"
    return None


def parse_mint_account(value: Any) -> Optional[MintInfo]:
    """``getMultipleAccounts`` jsonParsed value -> MintInfo, or None if the
    account is missing or is not a token mint."""
    if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
        return None
    parsed = value["data"].get("parsed") or {}
    if parsed.get("type") != "mint":
        return None
    info = parsed.get("info") or {}
    try:
        decimals = int(info["decimals"])
    except (KeyError, TypeError, ValueError):
        return None
    exts = [e for e in info.get("extensions") or [] if isinstance(e, dict)]
    return MintInfo(
        program=str(value.get("owner") or ""),
        mint_authority=info.get("mintAuthority"),
        freeze_authority=info.get("freezeAuthority"),
        decimals=decimals,
        extensions=tuple(str(e.get("extension")) for e in exts),
        extension_risks=tuple(r for r in map(_extension_risk, exts) if r),
    )


# ---------------------------------------------------------------------------
# Rugcheck: holder concentration and LP lock
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HolderView:
    top10_pct: float                  # 0..1, pools and lockers excluded
    lp_locked_share: Optional[float]  # 0..1, weighted by pool liquidity
    lp_total_usd: float
    score_normalised: Optional[float]
    rugged: bool
    dangers: tuple[str, ...]
    total_holders: Optional[int]


def parse_rugcheck(report: dict) -> HolderView:
    """Top-10 share counts real holders only: AMM pools, their vaults and
    lockers are excluded. Exchange custody wallets are *not* excluded, because
    none of these sources label them; a listed coin can fail on that alone."""
    excluded: set[str] = set()
    for addr, meta in (report.get("knownAccounts") or {}).items():
        if isinstance(meta, dict) and meta.get("type") in ("AMM", "LOCKER"):
            excluded.add(addr)
    markets = [m for m in report.get("markets") or [] if isinstance(m, dict)]
    for m in markets:
        for key in ("pubkey", "liquidityA", "liquidityB"):
            if isinstance(m.get(key), str):
                excluded.add(m[key])
        for key in ("liquidityAAccount", "liquidityBAccount"):
            acct = m.get(key)
            if isinstance(acct, dict) and isinstance(acct.get("owner"), str):
                excluded.add(acct["owner"])
    for locker in (report.get("lockers") or {}).values():
        if isinstance(locker, dict):
            for key in ("tokenAccount", "owner"):
                if isinstance(locker.get(key), str):
                    excluded.add(locker[key])

    holders = sorted(
        (h for h in report.get("topHolders") or []
         if isinstance(h, dict) and h.get("address") not in excluded
         and h.get("owner") not in excluded),
        key=lambda h: -_f(h.get("pct")))
    top10 = sum(_f(h.get("pct")) for h in holders[:10]) / 100.0

    locked_usd = total_usd = 0.0
    for m in markets:
        lp = m.get("lp") or {}
        usd = _f(lp.get("baseUSD")) + _f(lp.get("quoteUSD"))
        total_usd += usd
        locked_usd += usd * _clip(_f(lp.get("lpLockedPct")) / 100.0)
    dangers = tuple(str(r.get("name")) for r in report.get("risks") or []
                    if isinstance(r, dict) and r.get("level") == "danger")
    total = report.get("totalHolders")
    score = report.get("score_normalised")
    return HolderView(
        top10_pct=_clip(top10),
        lp_locked_share=locked_usd / total_usd if total_usd > 0 else None,
        lp_total_usd=total_usd,
        score_normalised=float(score) if isinstance(score, (int, float)) else None,
        rugged=bool(report.get("rugged")),
        dangers=dangers,
        total_holders=int(total) if isinstance(total, (int, float)) else None,
    )


def price_impact(quote: dict) -> Optional[float]:
    """Jupiter's ``priceImpactPct`` is a fraction as a string ("0.0123" = 1.23%)."""
    if not quote or "outAmount" not in quote:
        return None
    try:
        return abs(float(quote.get("priceImpactPct")))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------
@dataclass
class Candidate:
    mint: str
    symbol: str
    name: str
    sources: set[str]
    price: float
    market_cap: float
    liquidity_usd: float
    volume: dict[str, float]
    change: dict[str, Optional[float]]  # fractions: 0.12 = +12%
    txns: dict[str, tuple[int, int]]    # (buys, sells)
    age_s: float                        # -1 when unknown (fails the gate)
    boosted: bool
    pair_address: str
    dex: str
    jup: Optional[dict] = None
    mint_info: Optional[MintInfo] = None
    holders: Optional[HolderView] = None
    exit_impact: Optional[float] = None
    notes: list[str] = field(default_factory=list)
    snapshot: Optional[TokenSnapshot] = None
    verdict: Optional[GateResult] = None
    score: float = 0.0
    gambler_signal: bool = False
    max_notional_usd: Optional[float] = None

    @classmethod
    def from_pairs(cls, mint: str, pairs: list[dict], sources: set[str],
                   now: float) -> "Candidate":
        pairs = sorted(pairs, key=lambda p: -_f((p.get("liquidity") or {}).get("usd")))
        main = pairs[0]
        base = main.get("baseToken") or {}
        pc = main.get("priceChange") or {}
        created = [_f(p.get("pairCreatedAt")) for p in pairs if p.get("pairCreatedAt")]

        def tx(window: str, side: str) -> int:
            return sum(int(_f(((p.get("txns") or {}).get(window) or {}).get(side)))
                       for p in pairs)

        return cls(
            mint=mint,
            symbol=str(base.get("symbol") or "?").strip(),
            name=str(base.get("name") or "").strip(),
            sources=set(sources),
            price=_f(main.get("priceUsd")),
            market_cap=_f(main.get("marketCap") or main.get("fdv")),
            liquidity_usd=sum(_f((p.get("liquidity") or {}).get("usd")) for p in pairs),
            volume={w: sum(_f((p.get("volume") or {}).get(w)) for p in pairs)
                    for w in WINDOWS},
            change={w: (_f(pc[w]) / 100.0 if pc.get(w) is not None else None)
                    for w in WINDOWS},
            txns={w: (tx(w, "buys"), tx(w, "sells")) for w in WINDOWS},
            age_s=now - min(created) / 1000.0 if created else -1.0,
            boosted=("dexscreener:boosted" in sources or any(
                _f((p.get("boosts") or {}).get("active")) > 0 for p in pairs)),
            pair_address=str(main.get("pairAddress") or ""),
            dex=str(main.get("dexId") or ""),
        )

    # -- derived -----------------------------------------------------------
    @property
    def velocity(self) -> Optional[float]:
        """Last hour's volume against the 24h hourly average."""
        if self.volume["h24"] <= 0:
            return None
        return self.volume["h1"] * 24.0 / self.volume["h24"]

    @property
    def buy_share_1h(self) -> Optional[float]:
        buys, sells = self.txns["h1"]
        return buys / (buys + sells) if buys + sells else None

    @property
    def organic_share(self) -> Optional[float]:
        """Share of 24h volume Jupiter counts as organic (not bot or wash)."""
        stats = (self.jup or {}).get("stats24h") or {}
        total = _f(stats.get("buyVolume")) + _f(stats.get("sellVolume"))
        if total <= 0:
            return None
        organic = _f(stats.get("buyOrganicVolume")) + _f(stats.get("sellOrganicVolume"))
        return _clip(organic / total)

    @property
    def flags(self) -> list[str]:
        out = []
        if self.boosted:
            out.append("boosted")  # paid promotion: hype that was bought
        if (self.change.get("h24") or 0.0) > EXTENDED_24H:
            out.append("extended")  # up >100% in a day: chasing
        if self.gambler_signal:
            out.append("gambler")  # the Gambler's 5-minute entry rule fires now
        if not self.symbol.isascii():
            out.append("non-ascii-ticker")  # look-alike tickers
        return out


def momentum_score(c: Candidate) -> float:
    """0..1. Orders what passed; it is never an input to a gate."""
    h6 = c.change.get("h6") or 0.0
    h24 = c.change.get("h24") or 0.0
    trend = _clip((0.5 * h6 + 0.5 * h24) / TREND_FULL)
    velocity = _clip((c.velocity or 0.0) / VELOCITY_FULL)
    organic = _clip((c.organic_share or 0.0) / ORGANIC_FULL)
    buys = c.buy_share_1h if c.buy_share_1h is not None else 0.5
    return W_TREND * trend + W_VELOCITY * velocity + W_ORGANIC * organic + W_BUYS * buys


# ---------------------------------------------------------------------------
# Snapshot and gates
# ---------------------------------------------------------------------------
def _price_ago(price: float, change: Optional[float]) -> float:
    if change is None or change <= -1.0:
        return price
    return price / (1.0 + change)


def build_snapshot(c: Candidate, cfg: Config,
                   now: float) -> tuple[TokenSnapshot, list[str]]:
    """Map live data onto Cody's TokenSnapshot. Anything unknown takes its
    worst value, so missing data can only make a token fail."""
    honeypot_why: list[str] = []
    mi = c.mint_info
    if mi is None:
        honeypot_why.append("mint account unreadable")
    else:
        if mi.freeze_authority:
            honeypot_why.append("freeze authority is active")
        honeypot_why.extend(mi.extension_risks)
    h = c.holders
    if h is not None and h.rugged:
        honeypot_why.append("rugcheck marks it rugged")
    buys, sells = c.txns["m5"]
    holder_count = (c.jup or {}).get("holderCount") or (h.total_holders if h else 0)
    snap = TokenSnapshot(
        mint=c.mint, symbol=c.symbol, ts=now, price=c.price,
        liquidity_usd=c.liquidity_usd,
        volume_24h_usd=c.volume["h24"], volume_5m_usd=c.volume["m5"],
        top10_holder_pct=h.top10_pct if h else 1.0,
        mint_authority_revoked=mi is not None and mi.mint_authority is None,
        lp_locked=bool(h and h.lp_locked_share is not None
                       and h.lp_locked_share >= cfg.scan.min_lp_locked_share),
        honeypot=bool(honeypot_why),
        age_s=c.age_s,
        buy_pressure=buys / (buys + sells) if buys + sells else 0.5,
        price_5m_ago=_price_ago(c.price, c.change.get("m5")),
        price_1h_ago=_price_ago(c.price, c.change.get("h1")),
        holder_count=int(_f(holder_count)),
    )
    return snap, honeypot_why


def scan_risk_config(cfg: Config) -> RiskConfig:
    """The ``risk`` gate limits with the scan's age policy. With
    ``scan.max_token_age_s: null`` the launch window is lifted, nothing else."""
    age = cfg.scan.max_token_age_s
    return dataclasses.replace(
        cfg.risk, max_token_age_s=math.inf if age is None else age)


def evaluate(c: Candidate, cfg: Config) -> GateResult:
    assert c.snapshot is not None, "build_snapshot first"
    # ContractGate reads only the snapshot and the risk config.
    res = ContractGate().check(None, c.snapshot, None, {}, 0.0,
                               scan_risk_config(cfg))
    reasons = list(res.reasons)
    scan = cfg.scan
    if c.exit_impact is None:
        reasons.append(f"no exit quote for a ${scan.exit_test_usd:,.0f} sell")
    elif c.exit_impact > scan.max_exit_impact_pct:
        reasons.append(
            f"${scan.exit_test_usd:,.0f} sell moves price {c.exit_impact:.1%} "
            f"> {scan.max_exit_impact_pct:.1%}")
    return GateResult(not reasons, reasons)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
Log = Callable[[str], None]


def discover(client: HttpClient, cfg: Config,
             errors: list[str]) -> tuple[dict[str, set[str]], dict[str, dict]]:
    sources: dict[str, set[str]] = {}
    jup: dict[str, dict] = {}
    base = cfg.scan.jupiter_base_url
    for category in feeds.JUPITER_CATEGORIES:
        for interval in feeds.JUPITER_INTERVALS:
            try:
                rows = feeds.jupiter_top(client, base, category, interval)
            except FetchError as exc:
                errors.append(f"jupiter {category}/{interval}: {exc}")
                continue
            for t in rows:
                if isinstance(t, dict) and t.get("id"):
                    sources.setdefault(t["id"], set()).add(f"jupiter:{category}:{interval}")
                    jup.setdefault(t["id"], t)
    for duration in feeds.GECKO_TRENDING_DURATIONS:
        try:
            pools = feeds.geckoterminal_trending(client, "solana", duration)
        except FetchError as exc:
            errors.append(f"geckoterminal trending/{duration}: {exc}")
            continue
        for p in pools:
            token_id = (((p.get("relationships") or {}).get("base_token") or {})
                        .get("data") or {}).get("id", "")
            if token_id.startswith("solana_"):
                sources.setdefault(token_id[len("solana_"):], set()).add(
                    f"geckoterminal:trending:{duration}")
    try:
        for b in feeds.dexscreener_boosts(client):
            if isinstance(b, dict) and b.get("chainId") == "solana" and b.get("tokenAddress"):
                sources.setdefault(b["tokenAddress"], set()).add("dexscreener:boosted")
    except FetchError as exc:
        errors.append(f"dexscreener boosts: {exc}")
    return sources, jup


def enrich(client: HttpClient, sources: dict[str, set[str]], jup: dict[str, dict],
           now: float, errors: list[str]) -> list[Candidate]:
    mints = [m for m in sources if m != feeds.WSOL_MINT]
    pairs_by_mint: dict[str, list[dict]] = {}
    for batch in feeds.chunks(mints, 30):
        try:
            pairs = feeds.dexscreener_pairs(client, "solana", batch)
        except FetchError as exc:
            errors.append(f"dexscreener pairs: {exc}")
            continue
        for p in pairs:
            if not isinstance(p, dict) or p.get("chainId") != "solana":
                continue
            addr = (p.get("baseToken") or {}).get("address")
            if addr in sources:
                pairs_by_mint.setdefault(addr, []).append(p)
    out: list[Candidate] = []
    for mint in mints:
        if mint not in pairs_by_mint:
            if sources[mint] == {"cli"}:
                errors.append(f"{mint}: no Solana pairs on DexScreener")
            continue
        c = Candidate.from_pairs(mint, pairs_by_mint[mint], sources[mint], now)
        if sources[mint] != {"cli"} and _skip_symbol(c.symbol):
            continue  # a mint you name is always checked
        c.jup = jup.get(mint)
        out.append(c)
    return out


def deep_check(client: HttpClient, cands: list[Candidate], cfg: Config,
               errors: list[str], log: Log) -> None:
    if not cands:
        return
    scan = cfg.scan
    by_mint = {c.mint: c for c in cands}
    try:
        accounts = feeds.solana_mint_accounts(client, scan.rpc_url, list(by_mint))
        for mint, value in accounts.items():
            if mint in by_mint:
                by_mint[mint].mint_info = parse_mint_account(value)
    except FetchError as exc:
        errors.append(f"solana rpc: {exc}")
    missing = [m for m, c in by_mint.items() if c.jup is None]
    if missing:
        try:
            for t in feeds.jupiter_search(client, scan.jupiter_base_url, missing):
                if isinstance(t, dict) and t.get("id") in by_mint:
                    by_mint[t["id"]].jup = t
        except FetchError as exc:
            errors.append(f"jupiter search: {exc}")
    for i, c in enumerate(cands, 1):
        log(f"  [{i}/{len(cands)}] {c.symbol}")
        try:
            c.holders = parse_rugcheck(feeds.rugcheck_report(client, c.mint))
        except FetchError as exc:
            c.notes.append(f"rugcheck unavailable ({exc}): holders and LP "
                           "treated as failing")
        if c.mint_info is None or c.price <= 0:
            c.notes.append("exit not quoted: no mint decimals or no price")
            continue
        amount = int(scan.exit_test_usd / c.price * 10 ** c.mint_info.decimals)
        try:
            c.exit_impact = price_impact(feeds.jupiter_quote(
                client, scan.jupiter_base_url, c.mint, feeds.WSOL_MINT, amount))
        except FetchError as exc:
            c.notes.append(f"exit quote unavailable ({exc})")


def _passed(c: Candidate) -> bool:
    return c.verdict is not None and c.verdict.passed


def _reasons(c: Candidate) -> list[str]:
    return list(c.verdict.reasons) if c.verdict is not None else []


@dataclass
class ScanResult:
    ts: float
    discovered: int
    prefiltered: int
    candidates: list[Candidate]
    errors: list[str]
    equity: Optional[float] = None

    # GateResult is falsy when it rejects, so test `is not None`, never truth.
    @property
    def passed(self) -> list[Candidate]:
        return sorted((c for c in self.candidates if _passed(c)),
                      key=lambda c: -c.score)

    @property
    def rejected(self) -> list[Candidate]:
        return sorted((c for c in self.candidates if not _passed(c)),
                      key=lambda c: -c.score)


def run_scan(cfg: Config, client: Optional[HttpClient] = None,
             mints: Optional[list[str]] = None, limit: Optional[int] = None,
             equity: Optional[float] = None, now: Optional[float] = None,
             log: Optional[Log] = None) -> ScanResult:
    client = client or HttpClient()
    log = log or (lambda _msg: None)
    now = time.time() if now is None else now
    errors: list[str] = []
    if mints:
        sources: dict[str, set[str]] = {m: {"cli"} for m in mints}
        jup: dict[str, dict] = {}
    else:
        sources, jup = discover(client, cfg, errors)
    log(f"discovered {len(sources)} tokens")
    cands = enrich(client, sources, jup, now, errors)
    if not mints:  # explicitly named mints skip the prefilter
        cands = [c for c in cands
                 if c.liquidity_usd >= cfg.scan.prefilter_liquidity_usd
                 and c.volume["h24"] >= cfg.scan.prefilter_volume_24h_usd]
    cands.sort(key=momentum_score, reverse=True)
    checked = cands[:limit or cfg.scan.max_deep_checks]
    log(f"{len(cands)} cleared the prefilter, deep-checking {len(checked)}")
    deep_check(client, checked, cfg, errors, log)

    risk = cfg.risk
    for c in checked:
        c.snapshot, why = build_snapshot(c, cfg, now)
        c.notes.extend(f"honeypot risk: {w}" for w in why)
        c.verdict = evaluate(c, cfg)
        c.score = momentum_score(c)
        c.gambler_signal = bool(gambler_entry(
            c.snapshot.buy_pressure, c.snapshot.volume_surge,
            c.snapshot.change_5m, c.snapshot.age_s, cfg.gambler,
            check_age=False))
        if equity is not None:
            # a rejected token gets no order at any size: a gate, not a score
            c.max_notional_usd = fixed_fraction_size(
                equity, risk.risk_per_trade_pct, risk.max_position_pct,
                c.liquidity_usd, risk.max_liquidity_frac) if c.verdict.passed else 0.0
    return ScanResult(now, len(sources), len(cands), checked, errors, equity)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def _money(x: Optional[float]) -> str:
    if x is None:
        return "-"
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(x) >= div:
            return f"${x / div:.1f}{unit}"
    return f"${x:.0f}"


def _pct(x: Optional[float], signed: bool = True) -> str:
    if x is None:
        return "-"
    return f"{x * 100:+.0f}%" if signed else f"{x * 100:.0f}%"


def format_report(result: ScanResult, show: int = 15) -> str:
    ts = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(result.ts))
    passed, rejected = result.passed, result.rejected
    lines = [
        f"\nCody scan - live Solana tokens through Cody's gates - {ts}",
        "=" * 112,
        f"  discovered {result.discovered} | cleared prefilter {result.prefiltered}"
        f" | deep-checked {len(result.candidates)} | passed every gate {len(passed)}",
    ]
    lines += [f"  source error: {e}" for e in result.errors]
    sized = result.equity is not None
    lines.append("\n  PASSED every gate, ranked by momentum (a rank never rescues a reject)")
    header = (f"  {'symbol':<10} {'price':>10} {'mcap':>7} {'liq':>7} {'vol24h':>7}"
              f" {'1h':>5} {'6h':>5} {'24h':>6} {'vel':>5} {'org':>4} {'top10':>5}"
              f" {'lp':>4} {'exit':>5} {'score':>5}")
    lines.append(header + (f" {'max pos':>8}" if sized else "") + "  flags")
    if not passed:
        lines.append("  (none: nothing on the board clears the gates right now)")
    for c in passed[:show]:
        h = c.holders
        row = (f"  {c.symbol[:10]:<10} {c.price:>10.4g} {_money(c.market_cap):>7}"
               f" {_money(c.liquidity_usd):>7} {_money(c.volume['h24']):>7}"
               f" {_pct(c.change['h1']):>5} {_pct(c.change['h6']):>5}"
               f" {_pct(c.change['h24']):>6}"
               f" {(f'{c.velocity:.1f}x' if c.velocity is not None else '-'):>5}"
               f" {_pct(c.organic_share, False):>4} {_pct(h.top10_pct if h else None, False):>5}"
               f" {_pct(h.lp_locked_share if h else None, False):>4}"
               f" {(f'{c.exit_impact:.1%}' if c.exit_impact is not None else '-'):>5}"
               f" {c.score:>5.2f}")
        if sized:
            row += f" {_money(c.max_notional_usd):>8}"
        lines.append(row + "  " + ",".join(c.flags))
    lines.append(f"\n  REJECTED (top {min(show, len(rejected))} of {len(rejected)} by momentum)"
                 " - the first gates that failed")
    for c in rejected[:show]:
        why = "; ".join(_reasons(c) + [n for n in c.notes
                                       if n.startswith(("honeypot", "rugcheck"))])
        lines.append(f"  {c.symbol[:10]:<10} 24h {_pct(c.change['h24']):>6}"
                     f"  score {c.score:.2f}  {why[:150]}")
    lines.append("\n  vel = last hour vs 24h hourly average | org = organic share of"
                 " 24h volume (Jupiter) | lp = pool liquidity locked/burned"
                 "\n  exit = price impact of selling the exit test size (Jupiter quote)."
                 " Top-10 counts exchange wallets as holders.")
    return "\n".join(lines)


def result_to_dict(result: ScanResult) -> dict:
    def cand(c: Candidate) -> dict:
        mi, h = c.mint_info, c.holders
        return {
            "mint": c.mint, "symbol": c.symbol, "name": c.name,
            "passed": _passed(c),
            "reasons": _reasons(c),
            "notes": c.notes, "flags": c.flags,
            "score": round(c.score, 4), "gambler_signal": c.gambler_signal,
            "max_notional_usd": c.max_notional_usd,
            "price_usd": c.price, "market_cap_usd": c.market_cap,
            "liquidity_usd": c.liquidity_usd, "volume_usd": c.volume,
            "price_change": c.change,
            "txns": {w: {"buys": b, "sells": s} for w, (b, s) in c.txns.items()},
            "age_days": round(c.age_s / 86400.0, 2) if c.age_s >= 0 else None,
            "velocity": c.velocity, "buy_share_1h": c.buy_share_1h,
            "organic_share_24h": c.organic_share,
            "organic_score": (c.jup or {}).get("organicScore"),
            "top10_holder_pct": h.top10_pct if h else None,
            "lp_locked_share": h.lp_locked_share if h else None,
            "lp_total_usd": h.lp_total_usd if h else None,
            "rugcheck_score": h.score_normalised if h else None,
            "rugcheck_dangers": list(h.dangers) if h else None,
            "holders": c.snapshot.holder_count if c.snapshot else None,
            "exit_impact": c.exit_impact,
            "mint_authority": mi.mint_authority if mi else "unknown",
            "freeze_authority": mi.freeze_authority if mi else "unknown",
            "token_program": mi.program if mi else None,
            "extensions": list(mi.extensions) if mi else None,
            "sources": sorted(c.sources), "pair": c.pair_address, "dex": c.dex,
        }

    return {
        "ts": result.ts,
        "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(result.ts)),
        "discovered": result.discovered, "prefiltered": result.prefiltered,
        "deep_checked": len(result.candidates), "passed": len(result.passed),
        "errors": result.errors, "equity": result.equity,
        "candidates": [cand(c) for c in result.passed + result.rejected],
    }
