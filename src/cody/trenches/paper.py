"""Paper trading on live Kraken prices: pretend money, real prices, no keys.

Runs the *same engine* as the backtest ("same code everywhere"). Every hour it:

  1. downloads the newly closed 1-hour candles from Kraken's public API
     (no account, no API key, nothing that can place an order),
  2. replays the desk from your paper start time to now, so positions, stops,
     fills and the journal are exactly what the backtest engine would do,
  3. writes the journal and the morning brief, and prints a one-screen status.

Kraken only serves the last 720 candles of each size, so on the first run the
older history (needed for 200-bar averages and the BTC regime) is filled from
Kraken's 4-hour and daily candles. Those older bars are only used to warm up
the indicators; every trade happens on real 1-hour candles after your start.

Limits of the paper account (said once, plainly):
  * Kraken spot prices stand in for perpetual futures. Shorts are simulated;
    no funding is charged or paid. Fees default to perps fees (0.05%/side).
    If you will trade Kraken spot for real, run with --venue spot and expect
    Kraken's own fees (about 0.25-0.40% per side) to hurt more.
  * This file never sends an order anywhere. There is no code here that can.

    python -m cody trenches paper            # keep running, update every hour
    python -m cody trenches paper --once     # one update, then exit
    python -m cody trenches brief            # print the morning brief
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .data import CANDIDATES, Panel

KRAKEN = "https://api.kraken.com/0/public"
DEAD = {"LUNAUSDT", "SRMUSDT", "OMGUSDT", "HNTUSDT", "OCEANUSDT", "AGIXUSDT",
        "FTTUSDT", "MATICUSDT", "RNDRUSDT", "WAVESUSDT", "FTMUSDT", "EOSUSDT",
        "LUNA2USDT", "MKRUSDT"}
UNIVERSE = 40        # coins tracked live: Kraken's top 40 by 30-day volume
PAUSE_S = 1.1        # stay under Kraken's public rate limit


def _now_hour() -> int:
    return int(time.time() // 3600)


def _iso(hour: int) -> str:
    return datetime.fromtimestamp(hour * 3600, tz=timezone.utc).strftime("%Y-%m-%d %H:00")


def _get(url: str, tries: int = 4):
    delay = 2.0
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                d = json.loads(r.read())
            if d.get("error"):
                raise IOError(str(d["error"]))
            return d["result"]
        except (urllib.error.URLError, TimeoutError, OSError, IOError) as exc:
            if i == tries - 1:
                raise IOError(f"Kraken: {exc}") from exc
            time.sleep(delay)
            delay *= 2


def kraken_pairs() -> dict[str, str]:
    """Our coin -> Kraken USD pair, for every live, non-meme coin Kraken lists."""
    res = _get(f"{KRAKEN}/AssetPairs")
    usd = {}
    for k, v in res.items():
        if v.get("quote") in ("ZUSD", "USD") and "wsname" in v and not k.endswith(".d") \
                and v.get("status", "online") == "online":
            usd[v["wsname"].split("/")[0]] = k
    alias = {"BTC": "XBT"}
    return {s: usd[alias.get(s[:-4], s[:-4])] for s in CANDIDATES
            if s not in DEAD and alias.get(s[:-4], s[:-4]) in usd}


def ohlc(pair: str, minutes: int, since: int | None = None) -> np.ndarray:
    """Closed candles: [hour_start, open, high, low, close, quote_volume]."""
    url = f"{KRAKEN}/OHLC?pair={pair}&interval={minutes}"
    if since:
        url += f"&since={since}"
    res = _get(url)
    rows = [r for k, v in res.items() if k != "last" for r in v]
    if not rows:
        return np.empty((0, 6))
    a = np.array([[float(r[0]), float(r[1]), float(r[2]), float(r[3]),
                   float(r[4]), float(r[4]) * float(r[6])] for r in rows])
    a = a[:-1]                                   # the last candle is still open
    a[:, 0] = a[:, 0] // 3600
    return a


# --------------------------------------------------------------------------
# local candle store
# --------------------------------------------------------------------------

class Store:
    def __init__(self, home: Path):
        self.home = home
        (home / "bars").mkdir(parents=True, exist_ok=True)
        (home / "boot").mkdir(parents=True, exist_ok=True)

    def path(self, kind: str, sym: str) -> Path:
        return self.home / ("bars" if kind == "1h" else "boot") / f"{sym}_{kind}.csv"

    def load(self, kind: str, sym: str) -> np.ndarray:
        p = self.path(kind, sym)
        if not p.exists():
            return np.empty((0, 6))
        return np.loadtxt(p, delimiter=",", ndmin=2)

    def save(self, kind: str, sym: str, a: np.ndarray) -> None:
        np.savetxt(self.path(kind, sym), a, delimiter=",", fmt="%.10g")

    def append_1h(self, sym: str, new: np.ndarray) -> int:
        old = self.load("1h", sym)
        if len(old):
            new = new[new[:, 0] > old[-1, 0]]
        if not len(new):
            return 0
        a = np.vstack([old, new]) if len(old) else new
        self.save("1h", sym, a)
        return len(new)


def build_panel(store: Store, syms: list[str]) -> Panel:
    series = {}
    for s in syms:
        d, f4, h1 = store.load("1d", s), store.load("4h", s), store.load("1h", s)
        # Join the pieces at UTC midnight so no candle is ever half-covered:
        # an incomplete day would blank out every average that spans it.
        cut_1h = _next_midnight(h1[0, 0]) if len(h1) else np.inf
        cut_4h = min(_next_midnight(f4[0, 0]), cut_1h) if len(f4) else cut_1h
        parts = []
        if len(d):
            parts.append(_pseudo(d[d[:, 0] < cut_4h], 24))
        if len(f4):
            parts.append(_pseudo(f4[(f4[:, 0] >= cut_4h) & (f4[:, 0] < cut_1h)], 4))
        if len(h1):
            parts.append(h1[h1[:, 0] >= cut_1h])
        parts = [p for p in parts if len(p)]
        if parts:
            series[s] = np.vstack(parts)
    h0 = int(min(a[0, 0] for a in series.values()))
    h1_ = int(max(a[-1, 0] for a in series.values()))
    syms = sorted(series, key=lambda s: (s != "BTCUSDT", s))
    T, N = h1_ - h0 + 1, len(syms)
    arr = {k: np.full((T, N), np.nan) for k in ("o", "h", "l", "c", "v")}
    for j, s in enumerate(syms):
        a = series[s]
        idx = a[:, 0].astype(np.int64) - h0
        for k, name in enumerate(("o", "h", "l", "c", "v"), start=1):
            arr[name][idx, j] = a[:, k]
    z = np.zeros((T, N))
    return Panel(symbols=syms, hours=np.arange(h0, h1_ + 1, dtype=np.int64),
                 open=arr["o"], high=arr["h"], low=arr["l"], close=arr["c"],
                 volume=arr["v"] / np.where(arr["c"] > 0, arr["c"], np.nan),
                 qvol=arr["v"], trades=z, tbqv=z, funding=z.copy(),
                 has_funding=np.zeros(N, bool),
                 funding_event=np.zeros((T, N), bool),
                 meta={"source": "kraken public OHLC"})


def _next_midnight(hour: float) -> float:
    return float(-(-int(hour) // 24) * 24)


def _pseudo(a: np.ndarray, k: int) -> np.ndarray:
    """k-hour candles as k hourly bars that resample back to exactly the same
    candle: the first bar carries the open, the true high and low and all the
    volume; the last bar carries the close. Only used to warm up indicators
    before real 1-hour data starts."""
    if not len(a) or k == 1:
        return a
    n = len(a)
    h0, o, h, l, c, v = (a[:, i] for i in range(6))
    out = np.empty((n, k, 6))
    out[:, :, 0] = h0[:, None] + np.arange(k)
    out[:, :, 1:5] = o[:, None, None]            # flat bars at the open...
    out[:, :, 5] = 0.0
    out[:, 0, 2], out[:, 0, 3], out[:, 0, 5] = h, l, v
    out[:, -1, 2] = np.maximum(out[:, -1, 2], c)
    out[:, -1, 3] = np.minimum(out[:, -1, 3], c)
    out[:, -1, 4] = c                            # ...closing at the close
    return out.reshape(n * k, 6)


# --------------------------------------------------------------------------
# the update
# --------------------------------------------------------------------------

def bootstrap(store: Store, log) -> dict:
    log("first run: finding Kraken pairs and the most traded coins ...")
    pairs = kraken_pairs()
    vols = {}
    for s, pair in pairs.items():
        d = ohlc(pair, 1440)
        time.sleep(PAUSE_S)
        if len(d) < 60:
            continue
        store.save("1d", s, d)
        vols[s] = float(d[-30:, 5].sum())
    top = sorted(vols, key=vols.get, reverse=True)[:UNIVERSE]
    if "BTCUSDT" not in top:
        top = ["BTCUSDT"] + top[:-1]
    log(f"tracking {len(top)} coins: " + ", ".join(s[:-4] for s in top))
    for s in top:
        store.save("4h", s, ohlc(pairs[s], 240))
        time.sleep(PAUSE_S)
        store.append_1h(s, ohlc(pairs[s], 60))
        time.sleep(PAUSE_S)
    return {"pairs": {s: pairs[s] for s in top}}


def update_bars(store: Store, pairs: dict[str, str], log) -> int:
    added = 0
    for s, pair in pairs.items():
        last = store.load("1h", s)
        since = int(last[-1, 0] * 3600) if len(last) else None
        try:
            added += store.append_1h(s, ohlc(pair, 60, since))
        except IOError as exc:
            log(f"  {s}: {exc} (will retry next hour)")
        time.sleep(PAUSE_S)
    return added


def run_desk(home: Path, state: dict, log):
    from .config import TrenchesConfig
    from .context import Ctx
    from .engine import run
    from .learn import Learner
    from .walkforward import menu_config
    store = Store(home)
    panel = build_panel(store, list(state["pairs"]))
    ctx = Ctx(panel)
    cfg = menu_config(state["desk"], "trenches", state["venue"])
    cfg.start = state["start"]
    cfg.end = None
    cfg.start_equity = state["equity"]
    cfg.costs.funding = False
    # Kraken trades far less than Binance futures, where the $5M floor was
    # set; the same "is it liquid enough" test on Kraken is about $250k a day.
    cfg.limits.min_volume_24h_usd = 250_000.0
    learner = None
    lj = Path(__file__).resolve().parents[3] / "config" / "trenches_learner.json"
    if lj.exists():
        learner = Learner.from_json(cfg.learn, json.loads(lj.read_text(encoding="utf-8")))
    # A kill switch here waits for a human: only the resumes you recorded
    # (python -m cody trenches resume) re-arm the desk.
    res = run(ctx, cfg, close_at_end=False, learner=learner,
              kill_resumes_utc=list(state.get("kill_resumes", [])))
    return ctx, res


def write_journal(home: Path, state: dict, ctx, res) -> str:
    from . import evaluate as ev
    from .regime import NAMES
    j = home / "journal"
    j.mkdir(exist_ok=True)
    df = pd.DataFrame(res.trades)
    if len(df):
        df.drop(columns=["entry_t", "exit_t"]).to_csv(j / "trades.csv", index=False)
    pd.DataFrame(res.open_positions).to_csv(j / "open_positions.csv", index=False)
    t1 = res.t1
    eq_now = float(res.equity[t1]) if res.equity[t1] == res.equity[t1] else state["equity"]
    curve = pd.Series(res.equity[res.t0:t1 + 1],
                      index=[_iso(int(h)) for h in res.hours[res.t0:t1 + 1]]).dropna()
    curve.rename("equity").to_csv(j / "equity.csv")
    day_ago = curve.iloc[-25] if len(curve) > 24 else curve.iloc[0] if len(curve) else eq_now
    regime = NAMES[int(ctx.regime.code[t1])]
    btc = ctx.c[t1, ctx.p.col("BTCUSDT")]
    closed_24h = df[df["exit_t"] >= t1 - 24] if len(df) else df
    L = [f"MODE: PAPER  |  {_iso(int(res.hours[t1]))} UTC  |  desk: {state['desk']} "
         f"({state['venue']})", ""]
    if state.get("backfilled_days"):
        L += [f"(The first {state['backfilled_days']} days were replayed on real past "
              "candles when the account was opened; everything after that is live.)", ""]
    L += [
         f"Equity ${eq_now:,.2f}  (start ${state['equity']:,.2f}, "
         f"{eq_now / state['equity'] - 1:+.2%} since {state['start']} UTC; "
         f"{eq_now / day_ago - 1:+.2%} last 24h)",
         f"Market: BTC ${btc:,.0f}, regime {regime}"
         + ("  [CRISIS PAUSE]" if res.risk.crisis_until > t1 else ""),
         f"Kill switch: {_kill_status(res, t1)}"
         f"  |  daily loss limit: {'HIT' if res.risk.daily_halt else 'ok'}", ""]
    if res.open_positions:
        L.append(f"Open positions ({len(res.open_positions)}):")
        for p in sorted(res.open_positions, key=lambda x: -abs(x["unrealized"])):
            L.append(f"  {p['side']:5s} {p['symbol'][:-4]:6s} {p['bot']:12s} entry "
                     f"{p['entry']:.6g}  now {p['price']:.6g}  stop {p['stop']:.6g}  "
                     f"{p['r_now']:+.2f}R  ${p['unrealized']:+,.2f}"
                     + (f"  (exit at next open: {p['exit_pending']})" if p["exit_pending"] else ""))
    else:
        L.append("Open positions: none")
    if res.pending:
        L.append("Orders for the next open: " + ", ".join(
            f"{x['side']} {x['symbol'][:-4]} ({x['bot']})" for x in res.pending))
    L.append("")
    if len(closed_24h):
        L.append(f"Closed in the last 24h ({len(closed_24h)}):")
        for _, t in closed_24h.iterrows():
            L.append(f"  {t['side']:5s} {t['symbol'][:-4]:6s} {t['r']:+.2f}R "
                     f"${t['pnl']:+,.2f}  {t['exit_reason']}  loss type {t['label']}")
    if len(df):
        s = ev.r_stats(df["r"].to_numpy(), df["pnl"].to_numpy())
        L += ["", f"All paper trades: {s['trades']}, win rate {s['win_rate']:.0%}, "
              f"average {s['mean_r']:+.2f}R, P&L ${s['pnl']:+,.2f}"]
        if s["trades"] < 30:
            L.append(f"No verdict yet: {s['trades']} of 30 trades needed.")
    L += ["", "Real money is not part of this program. That decision is yours, after "
          "30+ paper trades per bot that look like the backtest."]
    text = "\n".join(L)
    (home / "brief.md").write_text(text + "\n", encoding="utf-8")
    return text


def _kill_status(res, t1: int) -> str:
    if not (res.risk.kills and res.risk.kill_until > t1):
        return "off"
    since = _iso(int(res.hours[res.risk.kills[-1][0]]))
    return (f"ON since {since} UTC. No new trades until you resume "
            "(windows\\resume-after-kill.bat). Open trades keep their stops")


def resume(home: str) -> str:
    """Record that a human reviewed a kill switch and re-armed the desk."""
    sp = Path(home) / "state.json"
    if not sp.exists():
        return "No paper account yet: nothing to resume."
    state = json.loads(sp.read_text(encoding="utf-8"))
    stamp = _iso(_now_hour())
    state.setdefault("kill_resumes", []).append(stamp)
    sp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    return (f"Resume recorded at {stamp} UTC. New trades are allowed from the "
            "next update, at half size until equity makes a new high.")


def brief(home: str) -> str:
    p = Path(home) / "brief.md"
    return p.read_text(encoding="utf-8") if p.exists() else "No brief yet: run the paper trader first."


def main(a) -> int:
    home = Path(a.home)
    home.mkdir(parents=True, exist_ok=True)
    logf = home / "log.txt"

    def log(msg: str) -> None:
        line = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z  {msg}"
        print(line, flush=True)
        with open(logf, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    sp = home / "state.json"
    if sp.exists():
        state = json.loads(sp.read_text(encoding="utf-8"))
    else:
        desk = a.desk
        if not desk:
            cj = Path(__file__).resolve().parents[3] / "config" / "trenches_champion.json"
            desk = json.loads(cj.read_text(encoding="utf-8"))["champion"] if cj.exists() else "base"
        start = _now_hour() - 24 * max(0, min(getattr(a, "backfill_days", 0), 25))
        state = {"start": _iso(start), "equity": a.equity, "desk": desk,
                 "venue": a.venue, "backfilled_days": getattr(a, "backfill_days", 0)}
        try:
            state.update(bootstrap(Store(home), log))
        except OSError as exc:
            log(f"could not reach Kraken to load prices ({exc}). Check the "
                "internet connection and start again; no account was opened.")
            return 1
        sp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        log(f"paper account opened: ${a.equity:,.2f}, desk '{desk}', venue {a.venue}, "
            f"start {state['start']} UTC")
    while True:
        try:
            n = update_bars(Store(home), state["pairs"], log)
            ctx, res = run_desk(home, state, log)
            text = write_journal(home, state, ctx, res)
            log(f"updated ({n} new candles)")
            print("\n" + text + "\n", flush=True)
        except Exception as exc:                  # keep running; say what broke
            log(f"update failed: {exc!r}; trying again next hour")
        if a.once:
            return 0
        wait = (_now_hour() + 1) * 3600 + 120 - time.time()
        log(f"next update in {wait / 60:.0f} min (Ctrl+C to stop; the account is saved)")
        time.sleep(max(60, wait))
