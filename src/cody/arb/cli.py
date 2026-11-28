"""``cody arb ...`` subcommands."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .config import ArbConfig
from .feeds import FeedError, fetch_odds_api, load_events_file, parse_time, snapshot_time
from .kalshi import fetch_kalshi, kalshi_hedges, load_games_file, parse_games, scan_kalshi
from .ledger import Ledger, LedgerError
from .matched import HedgeOption, free_bet, qualifying_bet, scan_hedges, scan_matched
from .odds import OddsError, decimal_to_american, parse_odds
from .surebet import manual_arb, scan_events

LINE = "=" * 78


def _cfg(args) -> ArbConfig:
    return ArbConfig.load(args.arb_config)


def _load_events(args, cfg: ArbConfig, markets: list[str]):
    """Returns (events, now). File snapshots are judged at capture time."""
    if args.live:
        events, raw = [], []
        for sport in (args.sport or cfg.feed.sports):
            res = fetch_odds_api(cfg.feed, sport, markets)
            events.extend(res.events)
            raw.extend(res.raw)
            print(f"  fetched {len(res.events)} events for {sport} "
                  f"(api requests left: {res.requests_remaining})")
        if args.save:       # replay later with --file
            Path(args.save).parent.mkdir(parents=True, exist_ok=True)
            Path(args.save).write_text(json.dumps(raw, indent=1))
        now = datetime.now(timezone.utc)
    else:
        events = load_events_file(args.file)
        if args.sport:
            events = [e for e in events if e.sport in args.sport]
        now = snapshot_time(events) or datetime.now(timezone.utc)
    if args.now:
        now = parse_time(args.now)
    return events, now


def _money(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def _rejections(counter) -> None:
    if not counter:
        return
    print("  rejected by gates:")
    for name, n in counter.most_common():
        print(f"    {name:26} {n}")


# --------------------------------------------------------------------- scan
def cmd_scan(args) -> int:
    cfg = _cfg(args)
    if args.bankroll:
        cfg.scan.bankroll_per_arb_usd = args.bankroll
    events, now = _load_events(args, cfg, cfg.scan.markets)
    rep = scan_events(events, cfg, now)

    print(f"\nCody Arber - sure-bet scan @ {now:%Y-%m-%d %H:%M:%S} UTC")
    print(LINE)
    print(f"  events {rep.events}   markets checked {rep.markets}   "
          f"raw candidates {rep.candidates}   passed gates {len(rep.opportunities)}")
    _rejections(rep.rejections)
    print(LINE)
    if not rep.opportunities:
        print("  no arbitrage clears the gates right now. That is normal;")
        print("  scan again, add more books/regions, or work promotions (cody arb offer).")
        return 0
    for i, o in enumerate(rep.opportunities[: args.top], 1):
        mins = (o.commence_time - now).total_seconds() / 60
        print(f"\n  #{i}  {o.event}   [{o.sport} / {o.market}]   starts in {mins:,.0f} min")
        print(f"      locked profit {_money(o.worst_profit)} on {_money(o.total_stake)} "
              f"staked  ->  ROI {o.roi * 100:.2f}%  (theoretical {o.theoretical_roi * 100:.2f}%)")
        for leg in o.legs:
            print(f"      bet {_money(leg.stake):>10} on {leg.outcome:28} @ {leg.price:<6g}"
                  f" at {leg.book:16} pays {_money(leg.payout)}")
    print(f"\n  total locked profit across {len(rep.opportunities)} arbs: "
          f"{_money(rep.total_locked_profit)}")
    print("  place the leg at the SHORTEST price first: it is the one most likely to move.")

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(
            {"now": now.isoformat(), "rejections": dict(rep.rejections),
             "opportunities": [o.to_dict() for o in rep.opportunities]}, indent=2))
        print("  json:", args.json)
    if args.csv:
        _write_csv(args.csv, rep.opportunities)
        print("  csv :", args.csv)
    if args.record:
        led = Ledger(cfg.ledger.path)
        for o in rep.opportunities[: args.record]:
            pos = led.record_arb(o)
            print(f"  recorded {pos.id}: {pos.event}  locked {_money(pos.locked)}")
    return 0


def _write_csv(path: str, opps) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["event", "sport", "market", "commence_time", "roi", "locked_profit",
                    "total_stake", "outcome", "book", "price", "stake", "payout"])
        for o in opps:
            for leg in o.legs:
                w.writerow([o.event, o.sport, o.market, o.commence_time.isoformat(),
                            f"{o.roi:.5f}", f"{o.worst_profit:.2f}", f"{o.total_stake:.2f}",
                            leg.outcome, leg.book, leg.price, f"{leg.stake:.2f}",
                            f"{leg.payout:.2f}"])


# --------------------------------------------------------------------- calc
def cmd_calc(args) -> int:
    try:
        prices = [parse_odds(o) for o in args.odds]
    except (OddsError, ValueError) as exc:
        print("bad odds:", exc)
        return 1
    comms = args.commission or None
    margin, eff, plan = manual_arb(prices, comms, args.stake, args.round, args.max_leg)
    print(f"\n  implied total {margin * 100:.2f}%   ->   "
          + ("ARB: profit is locked" if margin < 1 else "no arb (the book wins)"))
    print(f"  theoretical ROI {(1 / margin - 1) * 100:+.2f}%")
    if plan is None:
        print("  no stake plan fits those limits")
        return 0
    for i, (p, e, s, pay) in enumerate(zip(prices, eff, plan.stakes, plan.payouts), 1):
        print(f"  leg {i}: odds {p:<7.4g} (US {decimal_to_american(p):+.0f})  "
              f"stake {_money(s):>10}   pays {_money(pay)}")
    print(f"  total staked {_money(plan.total)}   worst case {_money(plan.worst_profit)}"
          f"   best case {_money(plan.best_profit)}")
    return 0


# ------------------------------------------------------------- matched bets
def _print_bet(b) -> None:
    title = {"qualifying": "qualifying bet", "free_snr": "free bet (stake not returned)",
             "free_sr": "free bet (stake returned)"}[b.kind]
    print(f"\n  {title}: {_money(b.back_stake)} back @ {b.back_odds:g}, "
          f"lay @ {b.lay_odds:g}, commission {b.commission:.1%}")
    print(f"    LAY STAKE      {_money(b.lay_stake)}")
    print(f"    liability      {_money(b.liability)}   (needs to be in your exchange account)")
    print(f"    if back wins   {_money(b.if_back_wins)}")
    print(f"    if lay wins    {_money(b.if_lay_wins)}")
    print(f"    locked         {_money(b.locked_profit)}   ({b.retention:.1%} of stake)")


def cmd_lay(args) -> int:
    try:
        back, lay = parse_odds(args.back), parse_odds(args.lay)
        if args.type == "qualifying":
            b = qualifying_bet(args.stake, back, lay, args.commission)
        else:
            b = free_bet(args.stake, back, lay, args.commission,
                         stake_returned=(args.type == "free_sr"))
    except (OddsError, ValueError) as exc:
        print("error:", exc)
        return 1
    _print_bet(b)
    return 0


def cmd_offer(args) -> int:
    cfg = _cfg(args)
    # exchange lay prices cost an extra API credit; only ask when they are used
    markets = ["h2h"] if args.via == "books" else ["h2h", "h2h_lay"]
    events, now = _load_events(args, cfg, markets)
    books = args.book or None
    options, rejections = [], {}
    if args.via in ("exchange", "both"):
        rep = scan_matched(events, cfg, now, args.amount, args.type, back_books=books)
        options += rep.options
        rejections.update({f"lay:{k}": v for k, v in rep.rejections.items()})
    if args.via in ("books", "both"):
        rep = scan_hedges(events, cfg, now, args.amount, args.type, back_books=books)
        options += rep.options
        rejections.update({f"hedge:{k}": v for k, v in rep.rejections.items()})
    options.sort(key=lambda o: o.bet.locked_profit, reverse=True)

    print(f"\nCody Arber - best ways to convert a {_money(args.amount)} {args.type} "
          f"@ {now:%Y-%m-%d %H:%M} UTC")
    print(LINE)
    _rejections(Counter(rejections))
    if not options:
        print("  no conversion passed the gates.")
        return 0
    for i, o in enumerate(options[: args.top], 1):
        b = o.bet
        print(f"\n  #{i} {o.event} [{o.sport}]   locked {_money(b.locked_profit)} "
              f"({b.retention:.1%})")
        if isinstance(o, HedgeOption):
            print(f"     back  {_money(b.amount):>9} on {b.back_outcome:24} @ {b.back_odds:<6g} at {o.back_book}")
            for h in b.hedges:
                print(f"     hedge {_money(h.stake):>9} on {h.outcome:24} @ {h.price:<6g} at {h.book}")
        else:
            print(f"     back  {_money(b.back_stake):>9} on {o.outcome:24} @ {b.back_odds:<6g} at {o.back_book}")
            print(f"     lay   {_money(b.lay_stake):>9} on {o.outcome:24} @ {b.lay_odds:<6g} at {o.lay_book}"
                  f"  (liability {_money(b.liability)})")
    if args.record:
        led = Ledger(cfg.ledger.path)
        best = options[0]
        pos = led.record_hedge(best) if isinstance(best, HedgeOption) else led.record_matched(best)
        print(f"\n  recorded {pos.id}: {pos.event}  locked {_money(pos.locked)}")
    return 0


# ------------------------------------------------------------------- ledger
def cmd_ledger(args) -> int:
    cfg = _cfg(args)
    led = Ledger(cfg.ledger.path)
    try:
        if args.action == "settle":
            if not args.id or not args.outcome:
                print("usage: cody arb ledger settle --id P0001 --outcome 'Team' | void")
                return 1
            pos = led.settle(args.id, args.outcome, args.realized)
            print(f"  settled {pos.id} as {pos.settled!r}: {_money(pos.realized)}")
            return 0
        positions = led.positions()
    except LedgerError as exc:
        print("ledger:", exc)
        return 1
    print(f"\nCody Arber - ledger ({led.path})")
    print(LINE)
    for p in positions.values():
        state = "open" if p.settled is None else f"settled {_money(p.realized)}"
        print(f"  {p.id} {p.kind:10} {p.event[:44]:44} locked {_money(p.locked):>9}  {state}")
        if args.action == "show" and p.settled is None:
            for outcome, prof in p.profit_if.items():
                print(f"       if {outcome}: {_money(prof)}")
    s = led.summary()
    print(LINE)
    print(f"  positions {s.positions}   open {s.open}   realized P&L {_money(s.realized)}"
          f"   locked on open {_money(s.locked_open)}")
    if s.staked_by_book:
        print("  money tied up: " + ", ".join(f"{b} {_money(v)}"
                                             for b, v in s.staked_by_book.items()))
    return 0


# ------------------------------------------------------------------- kalshi
def _kalshi_inputs(args, cfg: ArbConfig):
    """Sportsbook moneylines + Kalshi games, both live or both from files."""
    if args.live and not args.sport:
        args.sport = list(cfg.kalshi.series)
    events, now = _load_events(args, cfg, ["h2h"])     # 1 odds-api credit per sport
    if args.live:
        payload = fetch_kalshi(cfg.kalshi, args.sport)
        print(f"  fetched {len(payload['events'])} Kalshi game events")
        if args.save_kalshi:
            Path(args.save_kalshi).parent.mkdir(parents=True, exist_ok=True)
            Path(args.save_kalshi).write_text(json.dumps(payload, indent=1))
        games = parse_games(payload, cfg.kalshi)
    else:
        games = load_games_file(args.kalshi_file, cfg.kalshi)
    return events, games, now


def cmd_kalshi_scan(args) -> int:
    cfg = _cfg(args)
    if args.bankroll:
        cfg.scan.bankroll_per_arb_usd = args.bankroll
    events, games, now = _kalshi_inputs(args, cfg)
    rep = scan_kalshi(games, events, cfg, now)
    print(f"\nCody Arber - Kalshi vs sportsbooks @ {now:%Y-%m-%d %H:%M:%S} UTC")
    print(LINE)
    print(f"  Kalshi games {len(games)}   matched to a sportsbook game {rep.matched}   "
          f"passed gates {len(rep.opportunities)}")
    _rejections(rep.rejections)
    print(LINE)
    if not rep.opportunities:
        print("  no Kalshi arb clears the gates right now. Kalshi is still the better")
        print("  hedge for bonus bets: try  cody arb kalshi hedge --amount 25")
        return 0
    for i, o in enumerate(rep.opportunities[: args.top], 1):
        print(f"\n  #{i}  {o.event}   [{o.sport}]   starts {o.commence_time:%a %H:%M} UTC")
        print(f"      locked profit {_money(o.worst_profit)} on {_money(o.total_stake)} "
              f"->  ROI {o.roi * 100:.2f}%")
        for leg in o.legs:
            if leg.note:
                print(f"      {leg.note:58} costs {_money(leg.stake):>9}  pays {_money(leg.payout)}")
            else:
                print(f"      bet {_money(leg.stake)} on {leg.outcome} @ {leg.price:g} at {leg.book:12}"
                      f"  pays {_money(leg.payout)}")
        for name, prof in o.extra_outcomes.items():
            print(f"      if {name}: {_money(prof)}")
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(
            {"now": now.isoformat(), "rejections": dict(rep.rejections),
             "opportunities": [o.to_dict() for o in rep.opportunities]}, indent=2))
        print("\n  json:", args.json)
    if args.record:
        led = Ledger(cfg.ledger.path)
        for o in rep.opportunities[: args.record]:
            pos = led.record_arb(o)
            print(f"  recorded {pos.id}: {pos.event}  locked {_money(pos.locked)}")
    return 0


def cmd_kalshi_hedge(args) -> int:
    cfg = _cfg(args)
    events, games, now = _kalshi_inputs(args, cfg)
    books = args.book or None
    rep = kalshi_hedges(games, events, cfg, now, args.amount, args.type, back_books=books)
    # same bonus hedged at another sportsbook, for comparison
    alt = {}
    for o in scan_hedges(events, cfg, now, args.amount, args.type, back_books=books).options:
        key = (o.event_id, o.back_book, o.bet.back_outcome)
        alt[key] = max(alt.get(key, float("-inf")), o.bet.locked_profit)

    print(f"\nCody Arber - hedge a {_money(args.amount)} {args.type} on Kalshi "
          f"@ {now:%Y-%m-%d %H:%M} UTC")
    print(LINE)
    _rejections(rep.rejections)
    opts = [o for o in rep.options if args.max_hedge is None or o.bet.hedge_total <= args.max_hedge]
    if not opts:
        print("  no Kalshi hedge passed the gates" +
              (f" with a hedge under {_money(args.max_hedge)}." if args.max_hedge else "."))
        return 0
    better = sum(1 for o in rep.options
                 if o.bet.locked_profit > alt.get((o.event_id, o.back_book, o.bet.back_outcome), float("inf")))
    print(f"  Kalshi beats the best sportsbook hedge on {better} of "
          f"{sum(1 for o in rep.options if (o.event_id, o.back_book, o.bet.back_outcome) in alt)} "
          "bets where both exist")
    for i, o in enumerate(opts[: args.top], 1):
        b = o.bet
        other = alt.get((o.event_id, o.back_book, b.back_outcome))
        vs = f"   (sportsbook hedge: {_money(other)})" if other is not None else ""
        print(f"\n  #{i} {o.event} [{o.sport}]  {o.commence_time:%a %b %d %H:%M} UTC")
        print(f"     back  {_money(b.amount)} on {b.back_outcome} @ {b.back_odds:g} at {o.back_book}")
        print(f"     hedge {b.note}  (costs {_money(b.hedge_total)})")
        print(f"     locked {_money(b.locked_profit)} ({b.retention:.1%}){vs}")
    if args.record:
        pos = Ledger(cfg.ledger.path).record_hedge(opts[0])
        print(f"\n  recorded {pos.id}: {pos.event}  locked {_money(pos.locked)}")
    return 0


# ------------------------------------------------------------------- parser
def _feed_args(p) -> None:
    src = p.add_mutually_exclusive_group()
    src.add_argument("--file", default="data/sample_odds.json",
                     help="odds snapshot in The Odds API v4 format")
    src.add_argument("--live", action="store_true",
                     help="fetch live odds (needs ODDS_API_KEY)")
    p.add_argument("--sport", action="append", help="sport key, repeatable")
    p.add_argument("--now", help="evaluate as of this ISO time")
    p.add_argument("--save", help="with --live: save the raw response here")
    p.add_argument("--top", type=int, default=10)


def register(sub) -> None:
    arb = sub.add_parser("arb", help="sports arbitrage + matched betting engine")
    arb.add_argument("--arb-config", default="config/arb.yaml")
    asub = arb.add_subparsers(dest="arb_cmd", required=True)

    s = asub.add_parser("scan", help="find locked-profit arbs across bookmakers")
    _feed_args(s)
    s.add_argument("--bankroll", type=float, help="total stake per arb")
    s.add_argument("--json")
    s.add_argument("--csv")
    s.add_argument("--record", type=int, default=0, metavar="N",
                   help="write the top N arbs to the ledger once placed")
    s.set_defaults(func=cmd_scan)

    c = asub.add_parser("calc", help="arb calculator for odds you type in")
    c.add_argument("odds", nargs="+", help="one price per outcome: 2.10, +110, 11/10")
    c.add_argument("--stake", type=float, default=100.0)
    c.add_argument("--round", type=float, default=0.0)
    c.add_argument("--max-leg", type=float)
    c.add_argument("--commission", type=float, nargs="+")
    c.set_defaults(func=cmd_calc)

    l = asub.add_parser("lay", help="matched-betting lay calculator")
    l.add_argument("--type", choices=["qualifying", "free_snr", "free_sr"],
                   default="free_snr")
    l.add_argument("--stake", type=float, required=True)
    l.add_argument("--back", required=True)
    l.add_argument("--lay", required=True)
    l.add_argument("--commission", type=float, default=0.02)
    l.set_defaults(func=cmd_lay)

    o = asub.add_parser("offer", help="best back/lay pair for a promotion")
    _feed_args(o)
    o.add_argument("--amount", type=float, required=True)
    o.add_argument("--type", choices=["qualifying", "free_snr", "free_sr"],
                   default="free_snr")
    o.add_argument("--book", action="append", help="bookmaker running the offer")
    o.add_argument("--via", choices=["exchange", "books", "both"], default="both",
                   help="lay at an exchange, hedge at other sportsbooks, or both")
    o.add_argument("--record", action="store_true")
    o.set_defaults(func=cmd_offer)

    k = asub.add_parser("kalshi", help="Kalshi game contracts vs sportsbooks")
    ksub = k.add_subparsers(dest="kalshi_cmd", required=True)

    def kalshi_args(p):
        _feed_args(p)
        p.add_argument("--kalshi-file", default="data/sample_kalshi.json",
                       help="Kalshi snapshot (used unless --live)")
        p.add_argument("--save-kalshi", help="with --live: save the Kalshi data here")

    ks = ksub.add_parser("scan", help="arbs between Kalshi and sportsbook moneylines")
    kalshi_args(ks)
    ks.add_argument("--bankroll", type=float, help="total stake per arb")
    ks.add_argument("--json")
    ks.add_argument("--record", type=int, default=0, metavar="N")
    ks.set_defaults(func=cmd_kalshi_scan)

    kh = ksub.add_parser("hedge", help="convert a bonus bet by hedging on Kalshi")
    kalshi_args(kh)
    kh.add_argument("--amount", type=float, required=True)
    kh.add_argument("--type", choices=["qualifying", "free_snr", "free_sr"], default="free_snr")
    kh.add_argument("--book", action="append", help="bookmaker running the offer")
    kh.add_argument("--max-hedge", type=float, help="only show hedges costing up to this")
    kh.add_argument("--record", action="store_true")
    kh.set_defaults(func=cmd_kalshi_hedge)

    g = asub.add_parser("ledger", help="track placed positions and realized P&L")
    g.add_argument("action", nargs="?", choices=["list", "show", "settle"], default="list")
    g.add_argument("--id")
    g.add_argument("--outcome")
    g.add_argument("--realized", type=float, help="override the settled amount")
    g.set_defaults(func=cmd_ledger)


def handle_errors(fn, args) -> int:
    try:
        return fn(args)
    except FeedError as exc:
        print("feed error:", exc)
        return 1
