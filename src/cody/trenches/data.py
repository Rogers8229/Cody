"""Real market data for the Trenches desk: Binance USD-M perpetuals, 1-hour bars.

Source: https://data.binance.vision, Binance's public bulk archive. No API key,
no account. Every zip is checked against the SHA-256 that Binance publishes next
to it; a file that does not match is refused, never used.

Rules this module enforces (from the prompts' data sections):

* Real data only, with the source and download time logged in sources.json.
* Delisted and renamed coins stay in (LUNA, FTT, MATIC, ...): testing only
  today's survivors inflates every result.
* Everything is UTC. One clock.
* Missing hours stay missing (NaN). A gap is never filled with a guess; the
  engine simply cannot trade that coin until data returns.
* Bad prints (high < low, close outside the bar, non-positive prices) are
  removed from the tradeable panel and logged, not silently deleted.
* Memecoins and stablecoins are refused by this desk: it trades everything
  else.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ARCHIVE = "https://data.binance.vision/data/futures/um/monthly"
DAILY_ARCHIVE = "https://data.binance.vision/data/futures/um/daily"
HOUR_MS = 3_600_000
DEFAULT_DEST = "data/binance_um"
DEFAULT_START = "2020-01"
DEFAULT_END = "2026-11"

# Liquid, non-meme USD-M perpetuals that were (or became) heavily traded at
# some point since 2020, including coins that were later delisted or renamed.
# The desk never trades this whole list: each day it takes the top N by
# trailing 30-day volume, so a coin enters when it gets liquid and leaves when
# it dies. Names that never existed on Binance simply return 404.
CANDIDATES: tuple[str, ...] = (
    # layer 1 / layer 2 / majors
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT",
    "AVAXUSDT", "DOTUSDT", "LINKUSDT", "LTCUSDT", "BCHUSDT", "TRXUSDT",
    "XLMUSDT", "ETCUSDT", "ATOMUSDT", "NEARUSDT", "FILUSDT", "ICPUSDT",
    "APTUSDT", "ARBUSDT", "OPUSDT", "SUIUSDT", "TONUSDT", "HBARUSDT",
    "VETUSDT", "ALGOUSDT", "XTZUSDT", "EOSUSDT", "MATICUSDT", "POLUSDT",
    "INJUSDT", "TIAUSDT", "SEIUSDT", "FTMUSDT", "EGLDUSDT", "KSMUSDT",
    "XMRUSDT", "ZECUSDT", "DASHUSDT", "NEOUSDT", "IOTAUSDT", "THETAUSDT",
    "FLOWUSDT", "MINAUSDT", "KAVAUSDT", "ROSEUSDT", "ZILUSDT", "ONEUSDT",
    "CELOUSDT", "QTUMUSDT", "ONTUSDT", "ICXUSDT", "ZENUSDT", "WAVESUSDT",
    "LUNAUSDT", "LUNA2USDT", "STXUSDT", "IMXUSDT", "STRKUSDT", "ZKUSDT",
    "CFXUSDT", "KASUSDT", "TAOUSDT", "HYPEUSDT",
    # DeFi
    "UNIUSDT", "AAVEUSDT", "MKRUSDT", "COMPUSDT", "SNXUSDT", "CRVUSDT",
    "SUSHIUSDT", "YFIUSDT", "1INCHUSDT", "LDOUSDT", "DYDXUSDT", "GMXUSDT",
    "PENDLEUSDT", "ENAUSDT", "ONDOUSDT", "JUPUSDT", "PYTHUSDT", "RUNEUSDT",
    "BALUSDT", "ZRXUSDT", "KNCUSDT", "LRCUSDT", "ENSUSDT", "RSRUSDT",
    "BANDUSDT", "EIGENUSDT", "ETHFIUSDT", "JTOUSDT", "WUSDT",
    # AI / data / infrastructure
    "FETUSDT", "AGIXUSDT", "OCEANUSDT", "RNDRUSDT", "RENDERUSDT", "GRTUSDT",
    "WLDUSDT", "ARKMUSDT", "ARUSDT", "QNTUSDT", "ANKRUSDT", "STORJUSDT",
    "SKLUSDT", "BATUSDT", "RLCUSDT",
    # gaming / NFT / exchange / other
    "AXSUSDT", "SANDUSDT", "MANAUSDT", "GALAUSDT", "APEUSDT", "ENJUSDT",
    "CHZUSDT", "GMTUSDT", "BLURUSDT", "C98USDT", "FTTUSDT", "SRMUSDT",
    "OMGUSDT", "HNTUSDT",
)

# This desk trades "anything other than memecoins". These are refused even if
# someone adds them to a config by hand. (Memecoins live in Cody's other desk.)
MEMECOINS = frozenset({
    "DOGEUSDT", "SHIBUSDT", "1000SHIBUSDT", "PEPEUSDT", "1000PEPEUSDT",
    "FLOKIUSDT", "1000FLOKIUSDT", "BONKUSDT", "1000BONKUSDT", "WIFUSDT",
    "BOMEUSDT", "MEMEUSDT", "PEOPLEUSDT", "TRUMPUSDT", "FARTCOINUSDT",
    "POPCATUSDT", "MEWUSDT", "NEIROUSDT", "1000NEIROUSDT", "TURBOUSDT",
    "BRETTUSDT", "PNUTUSDT", "ACTUSDT", "GOATUSDT", "MOODENGUSDT",
    "1000SATSUSDT", "ORDIUSDT", "1000RATSUSDT", "1000CATUSDT", "DOGSUSDT",
    "NOTUSDT", "HMSTRUSDT", "BABYDOGEUSDT", "1MBABYDOGEUSDT", "LADYSUSDT",
    "1000LUNCUSDT", "LUNCUSDT", "1000XECUSDT", "SPXUSDT", "MOGUSDT",
    "1000MOGUSDT", "PENGUUSDT", "FWOGUSDT", "CHILLGUYUSDT", "AI16ZUSDT",
})
STABLECOINS = frozenset({
    "USDCUSDT", "BUSDUSDT", "TUSDUSDT", "FDUSDUSDT", "USDPUSDT", "DAIUSDT",
    "USDEUSDT", "EURUSDT",
})

KLINE_COLS = ("open", "high", "low", "close", "volume", "qvol", "trades",
              "tbqv")


def check_symbol(symbol: str) -> str:
    """Normalise a symbol and refuse memecoins and stablecoins."""
    s = symbol.upper().replace("/", "").replace(":USDT", "")
    if not s.endswith("USDT"):
        s += "USDT"
    if s in MEMECOINS:
        raise ValueError(f"{s} is a memecoin: the Trenches desk does not trade it")
    if s in STABLECOINS:
        raise ValueError(f"{s} is a stablecoin: nothing to trade")
    return s


def month_range(start: str, end: str) -> list[str]:
    y, m = map(int, start.split("-"))
    ye, me = map(int, end.split("-"))
    out = []
    while (y, m) <= (ye, me):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


# --------------------------------------------------------------------------
# download
# --------------------------------------------------------------------------

def _get(url: str, retries: int = 5) -> bytes | None:
    """GET with backoff. Returns None on 404 (the month or coin does not
    exist), raises after repeated network failures."""
    delay = 1.0
    for _ in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            pass
        time.sleep(delay)
        delay = min(delay * 2, 30.0)
    raise IOError(f"download failed after {retries} tries: {url}")


def _url(kind: str, symbol: str, month: str) -> str:
    if kind == "klines":
        return f"{ARCHIVE}/klines/{symbol}/1h/{symbol}-1h-{month}.zip"
    if kind == "funding":
        return f"{ARCHIVE}/fundingRate/{symbol}/{symbol}-fundingRate-{month}.zip"
    if kind == "klines_daily":   # `month` is a day here: YYYY-MM-DD
        return f"{DAILY_ARCHIVE}/klines/{symbol}/1h/{symbol}-1h-{month}.zip"
    raise ValueError(kind)


def _fetch_one(raw_dir: Path, kind: str, symbol: str, month: str,
               verify: bool) -> tuple[str, str, str, str]:
    """Download one monthly zip (if not cached) and verify its checksum.
    Returns (kind, symbol, month, status) with status ok|missing|cached|bad."""
    url = _url(kind, symbol, month)
    dest = raw_dir / kind / symbol / url.rsplit("/", 1)[1]
    ok_marker = dest.with_suffix(".zip.ok")
    if dest.exists() and (ok_marker.exists() or not verify):
        return kind, symbol, month, "cached"
    blob = _get(url)
    if blob is None:
        return kind, symbol, month, "missing"
    if verify:
        chk = _get(url + ".CHECKSUM")
        if chk is None:
            return kind, symbol, month, "bad"
        want = chk.decode().split()[0].strip().lower()
        got = hashlib.sha256(blob).hexdigest()
        if want != got:
            return kind, symbol, month, "bad"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(blob)
    tmp.replace(dest)
    if verify:
        ok_marker.write_text("sha256 verified\n")
    return kind, symbol, month, "ok"


def _read_zip_csv(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        name = z.namelist()[0]
        return z.read(name).decode()


def _parse_klines(text: str) -> np.ndarray:
    """-> array [rows, 9]: open_time_ms, open, high, low, close, volume,
    quote_volume, trades, taker_buy_quote_volume."""
    lines = text.strip().splitlines()
    if lines and not lines[0][:1].isdigit():
        lines = lines[1:]
    if not lines:
        return np.empty((0, 9))
    arr = np.loadtxt(io.StringIO("\n".join(lines)), delimiter=",",
                     usecols=(0, 1, 2, 3, 4, 5, 7, 8, 10), ndmin=2)
    t = arr[:, 0]
    arr[:, 0] = np.where(t > 1e14, t / 1000.0, t)  # microseconds -> ms
    return arr


def _parse_funding(text: str) -> np.ndarray:
    """-> array [rows, 3]: calc_time_ms, interval_hours, rate."""
    lines = text.strip().splitlines()
    if lines and not lines[0][:1].isdigit():
        lines = lines[1:]
    if not lines:
        return np.empty((0, 3))
    return np.loadtxt(io.StringIO("\n".join(lines)), delimiter=",", ndmin=2)


def _build_symbol(raw_dir: Path, out_dir: Path, symbol: str) -> dict | None:
    """Turn a coin's verified raw zips into one compact .npz, with an
    integrity report."""
    kdir = raw_dir / "klines" / symbol
    zips = sorted(kdir.glob("*.zip")) if kdir.exists() else []
    if not zips:
        return None
    ddir = raw_dir / "klines_daily" / symbol   # daily files patch monthly gaps
    zips += sorted(ddir.glob("*.zip")) if ddir.exists() else []
    rows = np.concatenate([_parse_klines(_read_zip_csv(z)) for z in zips])
    hours = np.round(rows[:, 0] / HOUR_MS).astype(np.int64)
    order = np.argsort(hours, kind="stable")
    hours, rows = hours[order], rows[order]
    keep = np.ones(len(hours), bool)
    keep[1:] = hours[1:] != hours[:-1]
    dups = int((~keep).sum())
    hours, rows = hours[keep], rows[keep]
    o, h, l, c = rows[:, 1], rows[:, 2], rows[:, 3], rows[:, 4]
    bad = ((h < l) | (c > h * 1.0000001) | (c < l * 0.9999999)
           | (o > h * 1.0000001) | (o < l * 0.9999999)
           | (o <= 0) | (h <= 0) | (l <= 0) | (c <= 0))
    bad_rows = [[int(hours[i]), *map(float, rows[i, 1:5])]
                for i in np.flatnonzero(bad)[:50]]
    rows[bad, 1:] = np.nan
    span = int(hours[-1] - hours[0] + 1)
    report = {
        "symbol": symbol,
        "first_utc": _iso(hours[0]), "last_utc": _iso(hours[-1]),
        "bars": int(len(hours)), "missing_hours": span - int(len(hours)),
        "duplicates_dropped": dups, "bad_bars_removed": int(bad.sum()),
        "bad_bar_samples": bad_rows,
        "zero_volume_bars": int(np.nansum(rows[:, 5] == 0)),
        "files": len(zips),
    }
    fdir = raw_dir / "funding" / symbol
    fz = sorted(fdir.glob("*.zip")) if fdir.exists() else []
    if fz:
        f = np.concatenate([_parse_funding(_read_zip_csv(z)) for z in fz])
        fh = np.round(f[:, 0] / HOUR_MS).astype(np.int64)
        o2 = np.argsort(fh, kind="stable")
        fh, f = fh[o2], f[o2]
        k2 = np.ones(len(fh), bool)
        k2[1:] = fh[1:] != fh[:-1]
        fh, f = fh[k2], f[k2]
        report["funding_events"] = int(len(fh))
    else:
        fh, f = np.empty(0, np.int64), np.empty((0, 3))
        report["funding_events"] = 0
    out_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out_dir / f"{symbol}.npz", hours=hours,
        ohlcv=rows[:, 1:].astype(np.float64),
        funding_hours=fh, funding_rate=f[:, 2] if len(f) else np.empty(0),
        funding_interval=f[:, 1] if len(f) else np.empty(0))
    return report


def _missing_days(npz_dir: Path, symbol: str) -> list[str]:
    d = np.load(npz_dir / f"{symbol}.npz")
    h = d["hours"].astype(np.int64)
    gaps = np.flatnonzero(np.diff(h) > 1)
    days: set[str] = set()
    for i in gaps:
        for hh in range(int(h[i]) + 1, int(h[i + 1])):
            days.add(datetime.fromtimestamp(hh * 3600, tz=timezone.utc)
                     .strftime("%Y-%m-%d"))
    return sorted(days)


def _iso(hour: int) -> str:
    return datetime.fromtimestamp(int(hour) * 3600, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:00Z")


def fetch(dest: str = DEFAULT_DEST, symbols: tuple[str, ...] = CANDIDATES,
          start: str = DEFAULT_START, end: str = DEFAULT_END,
          workers: int = 16, verify: bool = True,
          progress=print) -> dict:
    """Download, verify and compact the archive. Safe to re-run: verified
    files are reused, so an interrupted download resumes."""
    root = Path(dest)
    raw = root / "raw"
    syms = [check_symbol(s) for s in symbols]
    months = month_range(start, end)
    jobs = [(k, s, m) for s in syms for m in months
            for k in ("klines", "funding")]
    started = datetime.now(timezone.utc)
    counts: dict[str, int] = {}
    bad: list[str] = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_fetch_one, raw, k, s, m, verify) for k, s, m in jobs]
        for fut in as_completed(futs):
            kind, sym, month, status = fut.result()
            counts[status] = counts.get(status, 0) + 1
            if status == "bad":
                bad.append(f"{kind}/{sym}/{month}")
            done += 1
            if progress and done % 500 == 0:
                progress(f"  {done}/{len(jobs)} files checked  {counts}")
    reports = []
    for s in syms:
        r = _build_symbol(raw, root / "npz", s)
        if r:
            reports.append(r)
    # Binance's monthly archive has holes (e.g. most alts miss 2022-02-26..28).
    # Patch them from the daily archive, same source, same checksum check.
    patch_jobs = []
    for r in reports:
        if r["missing_hours"] > 0:
            patch_jobs += [("klines_daily", r["symbol"], d)
                           for d in _missing_days(root / "npz", r["symbol"])]
    if patch_jobs:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            res = list(ex.map(lambda a: _fetch_one(raw, *a, verify), patch_jobs))
        counts["daily_patch_ok"] = sum(1 for x in res if x[3] in ("ok", "cached"))
        counts["daily_patch_missing"] = sum(1 for x in res if x[3] == "missing")
        patched = {x[1] for x in res if x[3] in ("ok", "cached")}
        reports = [(_build_symbol(raw, root / "npz", r["symbol"])
                    if r["symbol"] in patched else r) for r in reports]
    manifest = {
        "source": ARCHIVE,
        "what": "Binance USD-M perpetual futures, 1h klines + funding rates",
        "downloaded_utc": started.strftime("%Y-%m-%d %H:%M:%SZ"),
        "months": [start, end], "checksums": "sha256 verified" if verify
        else "NOT verified", "file_status": counts,
        "rejected_checksum": bad, "symbols_found": len(reports),
        "symbols_requested": len(syms),
        "not_found": sorted(set(syms) - {r["symbol"] for r in reports}),
        "per_symbol": reports,
    }
    (root / "sources.json").write_text(json.dumps(manifest, indent=1))
    _write_sources_md(root, manifest)
    return manifest


def _write_sources_md(root: Path, m: dict) -> None:
    lines = [
        "# Data sources", "",
        f"- Source: {m['source']}",
        f"- What: {m['what']}",
        f"- Downloaded (UTC): {m['downloaded_utc']}",
        f"- Months: {m['months'][0]} to {m['months'][1]}",
        f"- Checksums: {m['checksums']}; rejected files: "
        f"{len(m['rejected_checksum'])}",
        f"- Coins found: {m['symbols_found']} of {m['symbols_requested']} "
        f"requested (not on Binance futures: {', '.join(m['not_found']) or 'none'})",
        "", "| coin | first bar | last bar | bars | missing h | bad bars removed | funding events |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for r in m["per_symbol"]:
        lines.append(f"| {r['symbol']} | {r['first_utc']} | {r['last_utc']} | "
                     f"{r['bars']} | {r['missing_hours']} | "
                     f"{r['bad_bars_removed']} | {r['funding_events']} |")
    (root / "sources.md").write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------------
# load
# --------------------------------------------------------------------------

@dataclass
class Panel:
    """All coins on one hourly UTC clock. Arrays are [hours, coins]; NaN means
    no data for that coin at that hour (not listed yet, delisted, or a gap)."""

    symbols: list[str]
    hours: np.ndarray            # int64 hours since 1970-01-01 UTC (bar open)
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray           # base units
    qvol: np.ndarray             # quote (USDT) volume
    trades: np.ndarray
    tbqv: np.ndarray             # taker-buy quote volume
    funding: np.ndarray          # funding rate charged at this hour, else 0
    has_funding: np.ndarray      # [coins] bool
    funding_event: np.ndarray    # [hours, coins] bool: a funding settlement
    meta: dict = field(default_factory=dict)

    @property
    def T(self) -> int:
        return len(self.hours)

    @property
    def N(self) -> int:
        return len(self.symbols)

    def col(self, symbol: str) -> int:
        return self.symbols.index(symbol)

    def iso(self, t: int) -> str:
        return _iso(self.hours[t])

    def slice(self, t0: int, t1: int) -> "Panel":
        sl = slice(t0, t1)
        return Panel(self.symbols, self.hours[sl], self.open[sl],
                     self.high[sl], self.low[sl], self.close[sl],
                     self.volume[sl], self.qvol[sl], self.trades[sl],
                     self.tbqv[sl], self.funding[sl], self.has_funding,
                     self.funding_event[sl], dict(self.meta))


def hour_of(date: str) -> int:
    """'2022-01-01' or '2022-01-01 13:00' -> hour index (UTC)."""
    fmt = "%Y-%m-%d %H:%M" if " " in date else "%Y-%m-%d"
    dt = datetime.strptime(date, fmt).replace(tzinfo=timezone.utc)
    return int(dt.timestamp() // 3600)


def load_panel(dest: str = DEFAULT_DEST, symbols: list[str] | None = None,
               start: str | None = None, end: str | None = None) -> Panel:
    npz_dir = Path(dest) / "npz"
    if not npz_dir.exists():
        raise FileNotFoundError(
            f"no data in {npz_dir}. Run:  python -m cody trenches fetch")
    files = sorted(npz_dir.glob("*.npz"))
    if symbols:
        want = {check_symbol(s) for s in symbols}
        files = [f for f in files if f.stem in want]
    else:
        files = [f for f in files
                 if f.stem not in MEMECOINS and f.stem not in STABLECOINS]
    data = {f.stem: np.load(f) for f in files}
    if not data:
        raise FileNotFoundError("no matching coins in the data cache")
    # BTC first: the regime is read from it.
    syms = sorted(data, key=lambda s: (s != "BTCUSDT", s != "ETHUSDT", s))
    h0 = min(int(d["hours"][0]) for d in data.values())
    h1 = max(int(d["hours"][-1]) for d in data.values())
    if start:
        h0 = max(h0, hour_of(start))
    if end:
        h1 = min(h1, hour_of(end))
    T, N = h1 - h0 + 1, len(syms)
    arrs = {k: np.full((T, N), np.nan) for k in KLINE_COLS}
    funding = np.zeros((T, N))
    fevent = np.zeros((T, N), bool)
    has_f = np.zeros(N, bool)
    for j, s in enumerate(syms):
        d = data[s]
        hh = d["hours"].astype(np.int64)
        m = (hh >= h0) & (hh <= h1)
        idx = hh[m] - h0
        ohlcv = d["ohlcv"][m]
        for k, name in enumerate(KLINE_COLS):
            arrs[name][idx, j] = ohlcv[:, k]
        fh = d["funding_hours"].astype(np.int64)
        if len(fh):
            has_f[j] = True
            fm = (fh >= h0) & (fh <= h1)
            np.add.at(funding[:, j], fh[fm] - h0, d["funding_rate"][fm])
            fevent[fh[fm] - h0, j] = True
    return Panel(symbols=syms, hours=np.arange(h0, h1 + 1, dtype=np.int64),
                 open=arrs["open"], high=arrs["high"], low=arrs["low"],
                 close=arrs["close"], volume=arrs["volume"],
                 qvol=arrs["qvol"], trades=arrs["trades"],
                 tbqv=arrs["tbqv"], funding=funding, has_funding=has_f,
                 funding_event=fevent, meta={"source": str(npz_dir)})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Download Trenches market data")
    ap.add_argument("--dest", default=DEFAULT_DEST)
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--end", default=DEFAULT_END)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--symbols", nargs="+")
    a = ap.parse_args(argv)
    syms = tuple(a.symbols) if a.symbols else CANDIDATES
    m = fetch(a.dest, syms, a.start, a.end, a.workers)
    print(json.dumps({k: m[k] for k in ("file_status", "symbols_found",
                                         "not_found", "rejected_checksum")},
                     indent=1))
    print("sources:", Path(a.dest) / "sources.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
