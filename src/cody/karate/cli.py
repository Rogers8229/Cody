"""cody karate: doctor / backtest / paper / live.

    cody karate doctor                    # check the config, print the arithmetic
    cody karate backtest --days 30        # real Binance candles, 12-hour sessions
    cody karate backtest --synthetic      # offline and deterministic
    cody karate paper                     # real prices, pretend money (needs ccxt)
    cody karate live --confirm            # real orders, only if configured for it

`python -m cody.karate ...` does the same. Default config: config/karate.yaml.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import ConfigError
from .backtest import BacktestResult, run_sessions, summarize
from .config import KarateConfig
from .data import binance_symbol, load_csv, recent_binance_klines, save_csv, synthetic_candles
from .engine import KarateBot, RoundTrip
from .errors import StartupError
from .grid import economics
from .paper import LiveFeed, PaperExchange

DEFAULT_CONFIG = "config/karate.yaml"


# ---------------------------------------------------------------------------
# exchange
# ---------------------------------------------------------------------------
def make_exchange(cfg: KarateConfig, *, keys: bool = False) -> Any:
    """A ccxt exchange. Public data only unless `keys`. With testnet on, the
    sandbox switch happens BEFORE markets load, so nothing touches the real
    venue."""
    try:
        import ccxt
    except ImportError as exc:
        raise StartupError("paper and live modes need ccxt: pip install ccxt") from exc
    klass = getattr(ccxt, cfg.exchange, None)
    if klass is None:
        raise StartupError(f"ccxt has no exchange called {cfg.exchange!r}")
    options: dict[str, Any] = {"enableRateLimit": True, **cfg.ccxt_options}
    if keys:
        options["apiKey"] = os.environ.get(cfg.api_key_env, "")
        options["secret"] = os.environ.get(cfg.api_secret_env, "")
    exchange = klass(options)
    if keys and cfg.testnet:
        exchange.set_sandbox_mode(True)
    try:
        exchange.load_markets()
    except Exception as exc:  # ccxt raises many types; all mean "cannot start"
        text = str(exc)
        if "451" in text or "restricted location" in text.lower():
            raise StartupError(
                f"{cfg.exchange} refuses connections from your location (HTTP "
                f"451). Try config/karate-kraken.yaml, or another exchange you "
                f"can use.") from exc
        raise StartupError(f"could not load {cfg.exchange} markets: {exc}") from exc
    return exchange


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _write(out: str, name: str, payload: Any, trips: list[RoundTrip]) -> tuple[Path, Path]:
    d = Path(out)
    d.mkdir(parents=True, exist_ok=True)
    jpath = d / f"{name}.json"
    jpath.write_text(json.dumps(payload, indent=2, default=str))
    cpath = d / f"{name}-trades.csv"
    rows = [t.as_row() for t in trips]
    with cpath.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["lot"])
        w.writeheader()
        w.writerows(rows)
    return jpath, cpath


def _print_summary(s: dict[str, Any], quote: str) -> None:
    print("\nKarate bot: session summary")
    print("=" * 58)
    print(f"  final equity   : {s['equity']:,.2f} {quote}  ({s['return_pct']:+.2f}%)")
    print(f"  round trips    : {s['round_trips']}  (take profits {s['take_profits']},"
          f" stop losses {s['stop_losses']})")
    print(f"  realized p/l   : {s['realized_pnl']:+.4f} {quote}")
    print(f"  fees paid      : {s['fees_paid']:.4f} {quote}")
    print(f"  max drawdown   : {s['max_drawdown_pct']:.2f}%")
    print(f"  stopped because: {s['halt_reason']}")
    if s["open_orders"] or s["open_lots"]:
        print(f"  LEFT OPEN      : {s['open_orders']} orders, {s['open_lots']} lots"
              " - check the exchange")
    print("=" * 58)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_doctor(cfg: KarateConfig, args: argparse.Namespace) -> int:
    e = economics(cfg)
    q = cfg.quote
    print(f"Karate bot doctor  ({args.config})")
    print("-" * 64)
    print("config          : OK")
    print(f"market          : {cfg.symbol} on {cfg.exchange}")
    print(f"budget          : {cfg.capital:,.2f} {q}; each grid buy {e['order_size']:,.2f} {q},"
          f" {cfg.buy_levels} levels")
    print(f"position cap    : {cfg.max_position_pct:.0%} of budget in {cfg.base}"
          f" (at most {e['max_lots']} lots at once)")
    print(f"grid step       : {e['step_lo']:.2%} .. {e['step_hi']:.2%}"
          f"  ({cfg.atr_multiplier:g} x ATR, never under 2 fees {2 * cfg.fee_pct:.2%}"
          f" + edge {cfg.min_edge_pct:.2%})")
    print(f"one round trip  : {e['trip_lo']:+.4f} .. {e['trip_hi']:+.4f} {q} after fees")
    print(f"one stop loss   : {-e['stop_cost']:+.4f} {q} ({cfg.stop_loss_pct:.1%} + fees)"
          f" = {e['trips_per_stop_lo']:.0f} to {e['trips_per_stop_hi']:.0f} winning trips")
    print(f"kill switch     : {cfg.max_drawdown_pct:.0%} under the peak -> cancel all,"
          f" sell all, stop")
    trips_10x = e["trips_for_10x"]
    per_min = trips_10x / (cfg.duration_h * 60)
    print(f"10x in {cfg.duration_h:g}h      : needs {trips_10x:,.0f} winning round trips"
          f" ({per_min:,.0f} a minute) and zero stops")
    mode = ("TESTNET orders" if cfg.testnet else
            "paper only (dry_run: true)" if cfg.dry_run else "REAL ORDERS allowed")
    print(f"live mode       : {mode}")
    return 0


def _load_candles(cfg: KarateConfig, args: argparse.Namespace) -> tuple[list, str]:
    if args.csv:
        return load_csv(args.csv), f"CSV {args.csv}"
    if args.synthetic:
        minutes = int(args.days * 1440)
        return (synthetic_candles(minutes, seed=args.seed),
                f"synthetic market, seed {args.seed} (not a forecast)")
    sym = binance_symbol(cfg.symbol)
    print(f"fetching {args.days:g} days of {sym} {cfg.timeframe} candles from "
          f"Binance's public data mirror ...", flush=True)
    rows = recent_binance_klines(
        cfg.symbol, args.days, cfg.timeframe,
        progress=lambda n: print(f"\r  {n:,} candles", end="", flush=True))
    print()
    if not rows:
        raise StartupError("no candles came back; try --csv or --synthetic")
    path = save_csv(Path(args.out) / "data" /
                    f"{sym}-{cfg.timeframe}-{_stamp()}.csv", rows)
    print(f"  saved {path}")
    return rows, f"Binance {sym} {cfg.timeframe}"


def _session_row(r: BacktestResult, quote: str) -> str:
    flag = "  HALT" if r.halted_by_risk else ""
    return (f"  {r.start[:16]}  {r.buy_hold_pct:+7.2f}%  {r.return_pct:+7.2f}%"
            f"  {r.round_trips:5d}  {r.stop_losses:5d}  {r.fees:7.2f}"
            f"  {r.max_drawdown_pct:6.2f}%{flag}")


def cmd_backtest(cfg: KarateConfig, args: argparse.Namespace) -> int:
    candles, source = _load_candles(cfg, args)
    hours = args.session_hours or cfg.duration_h
    results = run_sessions(cfg, candles, hours)
    if not results:
        print(f"not enough candles for one {hours:g}-hour session")
        return 1
    s = summarize(results)
    q = cfg.quote
    print(f"\nKarate bot backtest: {cfg.symbol}, {len(results)} x {hours:g}h sessions,"
          f" {cfg.capital:,.0f} {q} each")
    print(f"data: {source}")
    print("=" * 72)
    print(f"  {'session start':16}  {'coin':>8}  {'bot':>8}  {'trips':>5}  {'stops':>5}"
          f"  {'fees':>7}  {'max DD':>7}")
    for r in results:
        print(_session_row(r, q))
    print("=" * 72)
    print(f"  profitable sessions : {s['profitable']} / {s['sessions']}")
    print(f"  return per session  : median {s['median_return_pct']:+.2f}%,"
          f" best {s['best_return_pct']:+.2f}%, worst {s['worst_return_pct']:+.2f}%")
    print(f"  coin per session    : mean {s['mean_buy_hold_pct']:+.2f}% (buy and hold)")
    print(f"  round trips / stops : {s['round_trips']} / {s['stop_losses']}"
          f"   risk halts: {s['risk_halts']}")
    print(f"  fees paid           : {s['fees']:.2f} {q}")
    print(f"  a 10x session needs : +900%. Best session here: {s['best_return_pct']:+.2f}%")
    trips = [t for r in results for t in r.trips]
    jpath, cpath = _write(args.out, "karate-backtest", {
        "config": cfg.__dict__, "source": source, "session_hours": hours,
        "summary": s, "sessions": [r.as_dict() for r in results]}, trips)
    print(f"\n  results: {jpath}\n  trades : {cpath}")
    return 0


def cmd_paper(cfg: KarateConfig, args: argparse.Namespace) -> int:
    data = make_exchange(cfg, keys=False)
    feed = LiveFeed(data, cfg.symbol, cfg.timeframe)
    ex = PaperExchange(feed, symbol=cfg.symbol, market=data.market(cfg.symbol),
                       precision_mode=data.precisionMode,
                       balances={cfg.quote: cfg.capital}, fee_pct=cfg.fee_pct,
                       slippage_pct=cfg.paper_slippage_pct)
    print(f"PAPER TRADING: real {cfg.exchange} prices, pretend money, no API keys."
          f" Ctrl+C stops it cleanly.")
    bot = KarateBot(cfg, ex)
    s = bot.run(args.hours)
    _print_summary(s, cfg.quote)
    jpath, cpath = _write(args.out, f"karate-paper-{_stamp()}", s, bot.trips)
    print(f"  results: {jpath}\n  trades : {cpath}")
    return 0


def cmd_live(cfg: KarateConfig, args: argparse.Namespace) -> int:
    print("LIVE MODE" + (" (exchange testnet: fake money, real order flow)"
                         if cfg.testnet else ""))
    print("-" * 64)
    if not args.confirm:
        print("refused: pass --confirm to acknowledge that this sends real orders")
        return 2
    if cfg.dry_run and not cfg.testnet:
        print("refused: the config has dry_run: true. Paper trade first")
        print("(cody karate paper), then set dry_run: false to use real money.")
        return 2
    missing = [v for v in (cfg.api_key_env, cfg.api_secret_env) if not os.environ.get(v)]
    if missing:
        print(f"refused: set the environment variables {', '.join(missing)}.")
        print("Keys never go in the config file. Use trade-only keys with")
        print("withdrawals disabled.")
        return 2
    e = economics(cfg)
    print(f"  {cfg.symbol} on {cfg.exchange}: budget {cfg.capital:,.2f} {cfg.quote},"
          f" {cfg.buy_levels} buys of {e['order_size']:,.2f}")
    print(f"  stop {cfg.stop_loss_pct:.1%} per lot, kill switch at"
          f" {cfg.max_drawdown_pct:.0%} drawdown, {args.hours or cfg.duration_h:g} hours")
    exchange = make_exchange(cfg, keys=True)
    bot = KarateBot(cfg, exchange)
    s = bot.run(args.hours)
    _print_summary(s, cfg.quote)
    jpath, cpath = _write(args.out, f"karate-live-{_stamp()}", s, bot.trips)
    print(f"  results: {jpath}\n  trades : {cpath}")
    return 0


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cody karate",
        description="The Karate bot: a volatility-scaled grid scalper.")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="cmd", required=True)
    # --config works before or after the command
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS,
                        help=f"config file (default {DEFAULT_CONFIG})")

    d = sub.add_parser("doctor", parents=[common],
                       help="validate the config and print the arithmetic")
    d.set_defaults(func=cmd_doctor)

    b = sub.add_parser("backtest", parents=[common],
                       help="replay history in sessions")
    src = b.add_mutually_exclusive_group()
    src.add_argument("--csv", help="candles CSV: timestamp,open,high,low,close,volume")
    src.add_argument("--synthetic", action="store_true",
                     help="deterministic synthetic market (offline)")
    b.add_argument("--days", type=float, default=30.0,
                   help="days of history to fetch or generate (default 30)")
    b.add_argument("--seed", type=int, default=7, help="seed for --synthetic")
    b.add_argument("--session-hours", type=float,
                   help="session length (default: duration_h from the config)")
    b.add_argument("--out", default="outputs")
    b.set_defaults(func=cmd_backtest)

    pa = sub.add_parser("paper", parents=[common],
                        help="real prices, pretend money (needs ccxt)")
    pa.add_argument("--hours", type=float, help="default: duration_h")
    pa.add_argument("--out", default="outputs")
    pa.set_defaults(func=cmd_paper)

    lv = sub.add_parser("live", parents=[common],
                        help="real orders; refuses unless configured")
    lv.add_argument("--confirm", action="store_true")
    lv.add_argument("--testnet", action="store_true",
                    help="use the exchange's sandbox (fake money)")
    lv.add_argument("--hours", type=float, help="default: duration_h")
    lv.add_argument("--out", default="outputs")
    lv.set_defaults(func=cmd_live)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    try:
        cfg = KarateConfig.load(args.config)
        if getattr(args, "testnet", False):
            cfg.testnet = True
            cfg.validate()
    except ConfigError as exc:
        print("config error:", exc, file=sys.stderr)
        return 1
    try:
        return args.func(cfg, args)
    except StartupError as exc:
        print("refused to start:", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
