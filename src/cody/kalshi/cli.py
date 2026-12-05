"""`python -m cody kalshi ...` — the Harvester's commands.

    collect        download settled markets + hourly quotes   (data/parts/*.sqlite)
    study          the calibration study: rules chosen on TRAIN, scored on TEST
    crypto-collect download BTC/ETH/... ladders + minute quotes + Binance spot
    crypto-study   fair-value model vs Kalshi prices, TRAIN/TEST
    scan           print live signals for the rules in a bot config
    paper          one paper-trading cycle (run it on a schedule), or --loop
    status         paper ledger summary
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from .client import KalshiClient


def _cmd_collect(a) -> int:
    from .collect import main as collect_main
    argv = ["--db", a.db, "--days", str(a.days), "--min-volume", str(a.min_volume),
            "--stride", str(a.stride), "--offset", str(a.offset)]
    return collect_main(argv)


def _cmd_study(a) -> int:
    from .study import main as study_main
    argv = ["--db", a.db, "--split", str(a.split), "--min-events",
            str(a.min_events), "--equity", str(a.equity), "--out", a.out]
    if a.bot_config:
        argv += ["--bot-config", a.bot_config]
    return study_main(argv)


def _cmd_crypto_collect(a) -> int:
    from .crypto import collect
    collect(a.db, a.series, a.days, a.min_volume, log=lambda m: print(m, flush=True))
    return 0


def _cmd_crypto_study(a) -> int:
    from pathlib import Path
    from .crypto import run_fv_study
    out = run_fv_study(a.db, a.split)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=1, default=float))
    print(f"\nwrote {a.out}")
    return 0


def _load_bot(path: str):
    from .bot import BotConfig
    return BotConfig.load(path)


def _cmd_scan(a) -> int:
    from .bot import scan
    cfg = _load_bot(a.config)
    if not cfg.rules:
        print("no rules in the config: nothing passed the study, so nothing to trade")
        return 0
    sigs = scan(KalshiClient(), cfg, max_pages=a.max_pages)
    for s in sigs:
        print(f"  {s.mode:5} {s.side.upper():3} {s.ticker:45} @ {s.price:.3f} "
              f"{s.hours_to_expiry:6.1f}h  {s.category:12} {s.rule}")
    print(f"{len(sigs)} signals")
    return 0


def _cmd_paper(a) -> int:
    from .bot import run_once, summary
    cfg = _load_bot(a.config)
    if not cfg.rules:
        print("no rules in the config: nothing passed the study, so nothing to trade")
        return 0
    client = KalshiClient()
    while True:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), "paper cycle", flush=True)
        led = run_once(client, cfg, log=lambda m: print(m, flush=True))
        print(" ", json.dumps(summary(led)), flush=True)
        if not a.loop:
            return 0
        time.sleep(a.every_min * 60)


def _cmd_status(a) -> int:
    from .bot import PaperLedger, summary
    cfg = _load_bot(a.config)
    print(json.dumps(summary(PaperLedger(cfg.ledger, cfg.start_equity)), indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cody kalshi", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect")
    c.add_argument("--db", default="data/kalshi.sqlite")
    c.add_argument("--days", type=int, default=60)
    c.add_argument("--min-volume", type=float, default=2000)
    c.add_argument("--stride", type=int, default=1)
    c.add_argument("--offset", type=int, default=0)
    c.set_defaults(func=_cmd_collect)

    s = sub.add_parser("study")
    s.add_argument("--db", default="data/parts")
    s.add_argument("--split", type=float, default=0.6)
    s.add_argument("--min-events", type=int, default=40)
    s.add_argument("--equity", type=float, default=1000)
    s.add_argument("--out", default="outputs/kalshi_study.json")
    s.add_argument("--bot-config", default=None,
                   help="write rules that held up out of sample, e.g. config/kalshi_bot.json")
    s.set_defaults(func=_cmd_study)

    cc = sub.add_parser("crypto-collect")
    cc.add_argument("--db", default="data/parts_crypto/crypto.sqlite")
    cc.add_argument("--series", nargs="+",
                    default=["KXBTCD", "KXETHD", "KXSOLD", "KXXRPD", "KXBTC", "KXETH"])
    cc.add_argument("--days", type=int, default=60)
    cc.add_argument("--min-volume", type=float, default=1000)
    cc.set_defaults(func=_cmd_crypto_collect)

    cs = sub.add_parser("crypto-study")
    cs.add_argument("--db", default="data/parts_crypto/crypto.sqlite")
    cs.add_argument("--split", type=float, default=0.6)
    cs.add_argument("--out", default="outputs/kalshi_crypto_study.json")
    cs.set_defaults(func=_cmd_crypto_study)

    for name, fn in (("scan", _cmd_scan), ("paper", _cmd_paper), ("status", _cmd_status)):
        x = sub.add_parser(name)
        x.add_argument("--config", default="config/kalshi_bot.json")
        if name == "scan":
            x.add_argument("--max-pages", type=int, default=None)
        if name == "paper":
            x.add_argument("--loop", action="store_true")
            x.add_argument("--every-min", type=float, default=60)
        x.set_defaults(func=fn)

    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
