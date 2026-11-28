"""Kalshi engine: fees, matching, the planners, the gates and the feed."""
import io
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from cody.arb import kalshi as K
from cody.arb.config import ArbConfig
from cody.arb.feeds import load_events_file, snapshot_time
from cody.arb.kalshi import (KalshiBuy, contract_cost, hedge_with_kalshi, kalshi_fee,
                             kalshi_hedges, load_games_file, match_games, parse_games,
                             scan_kalshi, team_matches, ticker_date)
from cody.arb.ledger import Ledger
from cody.arb.models import Event, Quote

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ fees
def test_fee_matches_kalshis_published_examples():
    assert kalshi_fee(100, 0.10) == pytest.approx(0.63)      # 100 contracts at 10c
    assert kalshi_fee(1, 0.50) == pytest.approx(0.02)        # 1.75c rounds up
    assert kalshi_fee(100, 0.50, multiplier=0.5) == pytest.approx(0.88)
    assert kalshi_fee(0, 0.5) == 0.0
    assert contract_cost(10, 0.40) == pytest.approx(4.0 + 0.17)


def test_fee_is_largest_at_fifty_cents():
    assert kalshi_fee(1000, 0.5) > kalshi_fee(1000, 0.2) > kalshi_fee(1000, 0.05)


# -------------------------------------------------------------- matching
@pytest.mark.parametrize("k,book,ok", [
    ("New York G", "New York Giants", True), ("New York G", "New York Jets", False),
    ("Los Angeles L", "Los Angeles Lakers", True), ("Los Angeles L", "Los Angeles Clippers", False),
    ("Boise St.", "Boise State Broncos", True), ("Montreal", "Montréal Canadiens", True),
    ("Mount St. Mary's", "Mt. St. Mary's Mountaineers", True), ("San Jose St.", "San José St Spartans", True),
    ("UMass", "UMass Minutemen", True), ("Oklahoma City", "Oklahoma City Thunder", True),
    ("Michigan St.", "Michigan Wolverines", False), ("Houston", "Houston Rockets", True),
    ("Kansas", "Kansas City Chiefs", True), ("Kansas City", "Kansas Jayhawks", False),
])
def test_team_names(k, book, ok):
    assert team_matches(k, book) is ok


def test_ticker_date_is_the_game_date():
    assert ticker_date("KXNFLGAME-26NOV29TENJAX") == date(2026, 11, 29)
    assert ticker_date("KXNBAGAME-26DEC05PHIATL") == date(2026, 12, 5)
    assert ticker_date("NODATE") is None


def _market(ev, name, yb, ya, size=5000, status="active"):
    return {"ticker": f"{ev}-{name[:3].upper()}", "status": status, "result": "",
            "yes_sub_title": name, "yes_bid_dollars": str(yb), "yes_ask_dollars": str(ya),
            "no_bid_dollars": str(round(1 - ya, 4)), "no_ask_dollars": str(round(1 - yb, 4)),
            "yes_ask_size_fp": str(size), "yes_bid_size_fp": str(size)}


def _payload(*events, series="KXNBAGAME", mult=1):
    return {"series": {series: {"fee_multiplier": mult}},
            "events": [{"event_ticker": t, "series_ticker": series, "title": t,
                        "markets": [_market(t, *m) if isinstance(m, tuple) else m for m in ms]}
                       for t, ms in events]}


def _book_event(home, away, h, a, sport="basketball_nba", hours=5, books=("draftkings", "fanduel")):
    e = Event(f"{home}-{away}", sport, NOW + timedelta(hours=hours), home, away)
    for i, bk in enumerate(books):
        e.quotes.append(Quote(bk, "h2h", home, h + 0.02 * i, NOW))
        e.quotes.append(Quote(bk, "h2h", away, a - 0.02 * i, NOW))
    return e


def test_match_requires_both_teams_and_the_date():
    cfg = ArbConfig()
    games = parse_games(_payload(("KXNBAGAME-26NOV28MILBOS", [("Milwaukee", .5, .51), ("Boston", .48, .49)]),
                                 ("KXNBAGAME-26DEC05MILBOS", [("Milwaukee", .5, .51), ("Boston", .48, .49)])),
                        cfg.kalshi)
    ev = _book_event("Boston Celtics", "Milwaukee Bucks", 1.95, 1.95)
    c = Counter()
    (m,) = match_games(games, [ev], cfg.kalshi, c)
    assert m.game.game_date == date(2026, 11, 28)            # the Dec 5 rematch is not it
    assert m.to_book == {"Milwaukee": "Milwaukee Bucks", "Boston": "Boston Celtics"}
    assert c["kalshi_unmatched"] == 1


def test_two_candidate_games_is_ambiguous_not_a_guess():
    cfg = ArbConfig()
    games = parse_games(_payload(("KXNBAGAME-26NOV28LALBOS", [("Los Angeles", .5, .51), ("Boston", .48, .49)])),
                        cfg.kalshi)
    evs = [_book_event("Boston Celtics", "Los Angeles Lakers", 1.9, 1.9),
           _book_event("Boston Celtics", "Los Angeles Clippers", 1.9, 1.9)]
    c = Counter()
    assert match_games(games, evs, cfg.kalshi, c) == [] and c["kalshi_ambiguous"] == 1


def test_best_buy_takes_the_cheaper_of_yes_and_no_on_the_opponent():
    cfg = ArbConfig()
    g, = parse_games(_payload(("KXNBAGAME-26NOV28AB", [("Alpha", .40, .45, 100), ("Beta", .57, .58, 70)])),
                     cfg.kalshi)
    buy = g.best_buy("Alpha")              # YES Alpha 0.45 vs NO Beta 1-0.57 = 0.43
    assert (buy.side, buy.price, buy.size) == ("no", pytest.approx(0.43), 70)
    assert g.best_buy("Beta").side == "yes"


# ---------------------------------------------------------------- scan
def _cfg_scan():
    cfg = ArbConfig()
    cfg.scan.bankroll_per_arb_usd = 200
    return cfg


def test_book_vs_kalshi_arb_pays_on_every_result():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNBAGAME-26NOV28AWAHOM", [("Away", .44, .45), ("Home", .54, .55)])),
                        cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.92, 2.05)   # Home 1.92 + Kalshi Away 45c
    rep = scan_kalshi(games, [ev], cfg, NOW)
    (o,) = rep.opportunities
    k_leg = next(l for l in o.legs if l.book == "kalshi")
    assert float(k_leg.payout).is_integer()                  # whole contracts
    for leg in o.legs:
        assert leg.payout - o.total_stake >= o.worst_profit - 1e-9 > 0
    assert o.total_stake <= 200


def test_nfl_tie_is_an_outcome_and_counts_toward_the_worst_case():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNFLGAME-26NOV28AWAHOM", [("Away", .44, .45), ("Home", .54, .55)]),
                                 series="KXNFLGAME"), cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.92, 2.05, sport="americanfootball_nfl")
    (o,) = scan_kalshi(games, [ev], cfg, NOW).opportunities
    (tie,) = o.extra_outcomes.values()
    assert o.worst_profit <= tie


def test_both_sides_on_kalshi_when_asks_sum_under_a_dollar():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNBAGAME-26NOV28AWAHOM", [("Away", .40, .44), ("Home", .50, .52)])),
                        cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.80, 1.95)   # books add nothing
    (o,) = scan_kalshi(games, [ev], cfg, NOW).opportunities
    assert {l.book for l in o.legs} == {"kalshi"}
    n = round(o.legs[0].payout)
    assert o.worst_profit == pytest.approx(n - o.total_stake)


def test_mismatched_prices_mean_mismatched_teams():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNBAGAME-26NOV28AWAHOM", [("Away", .70, .71), ("Home", .28, .29)])),
                        cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.40, 3.00)   # books: Home is the favourite
    rep = scan_kalshi(games, [ev], cfg, NOW)
    assert not rep.opportunities and rep.rejections["kalshi_price_mismatch"] == 1


def test_contracts_never_exceed_what_the_book_offers():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNBAGAME-26NOV28AWAHOM", [("Away", .44, .45, 40), ("Home", .54, .55, 40)])),
                        cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.92, 2.05)
    rep = scan_kalshi(games, [ev], cfg, NOW)
    for o in rep.opportunities:
        assert all(round(l.payout) <= 40 for l in o.legs if l.book == "kalshi")


def test_offshore_book_never_used_against_kalshi():
    cfg = _cfg_scan()
    games = parse_games(_payload(("KXNBAGAME-26NOV28AWAHOM", [("Away", .44, .45), ("Home", .54, .55)])),
                        cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.80, 2.05, books=("draftkings",))
    ev.quotes.append(Quote("bovada", "h2h", "Home Team", 1.99, NOW))
    ev.quotes.append(Quote("bovada", "h2h", "Away Team", 1.85, NOW))
    rep = scan_kalshi(games, [ev], cfg, NOW)
    assert all(l.book != "bovada" for o in rep.opportunities for l in o.legs)


def test_sample_snapshots_end_to_end(tmp_path):
    cfg = ArbConfig.load(ROOT / "config" / "arb.yaml")
    events = load_events_file(ROOT / "data" / "sample_odds.json")
    games = load_games_file(ROOT / "data" / "sample_kalshi.json", cfg.kalshi)
    now = snapshot_time(events)
    rep = scan_kalshi(games, events, cfg, now)
    assert {o.sport for o in rep.opportunities} == {"basketball_nba", "americanfootball_nfl"}
    assert dict(rep.rejections) == {"kalshi_unmatched": 1, "too_good_to_be_true": 1,
                                    "kalshi_price_mismatch": 1}
    led = Ledger(tmp_path / "l.jsonl")
    nfl = next(o for o in rep.opportunities if o.sport == "americanfootball_nfl")
    pos = led.record_arb(nfl)
    assert any(k.startswith("Tie") for k in pos.profit_if)


# --------------------------------------------------------------- hedges
def test_kalshi_hedge_of_a_bonus_bet():
    buy = KalshiBuy("Boston", "T-BOS", "yes", 0.48, 1000)
    bet = hedge_with_kalshi("free_snr", 25, "Milwaukee Bucks", 2.12, buy)
    assert round(bet.hedges[0].stake * bet.hedges[0].effective) == 28   # 25 x 1.12
    assert bet.hedge_total == pytest.approx(contract_cost(28, 0.48))
    assert bet.locked_profit == pytest.approx(28 - contract_cost(28, 0.48))
    assert "buy 28 YES on T-BOS" in bet.note


def test_kalshi_hedge_beats_a_sportsbook_hedge_when_kalshi_is_cheaper():
    from cody.arb.matched import hedge_bet
    k = hedge_with_kalshi("free_snr", 25, "A", 2.10, KalshiBuy("B", "T", "yes", 0.47, 1000))
    b = hedge_bet("free_snr", 25, "A", 2.10, [("B", "x", 1.91, 1.91)])     # -110 at a book
    assert k.locked_profit > b.locked_profit


def test_hedge_scan_rejects_thin_kalshi_books_and_reports_nfl_ties():
    cfg = ArbConfig()
    games = parse_games(_payload(("KXNFLGAME-26NOV28AWAHOM", [("Away", .44, .45, 5), ("Home", .54, .55, 5)]),
                                 series="KXNFLGAME"), cfg.kalshi)
    ev = _book_event("Home Team", "Away Team", 1.85, 2.00, sport="americanfootball_nfl")
    rep = kalshi_hedges(games, [ev], cfg, NOW, 25.0)
    assert not rep.options and rep.rejections["thin_kalshi_book"] > 0
    games = parse_games(_payload(("KXNFLGAME-26NOV28AWAHOM", [("Away", .44, .45), ("Home", .54, .55)]),
                                 series="KXNFLGAME"), cfg.kalshi)
    rep = kalshi_hedges(games, [ev], cfg, NOW, 25.0)
    assert rep.options and all("if the game ties" in o.bet.note for o in rep.options)


# ----------------------------------------------------------------- feed
def test_fetch_follows_cursor_pages_and_reads_fee_multiplier(monkeypatch):
    pages = {
        "/series/KXMLBGAME": {"series": {"fee_multiplier": 0.5}},
        "/events#": {"events": [{"event_ticker": "KXMLBGAME-26JUN01AB", "series_ticker": "KXMLBGAME",
                                 "markets": [_market("E", "Alpha", .4, .41), _market("E", "Beta", .58, .59)]}],
                     "cursor": "next"},
        "/events#next": {"events": [{"event_ticker": "KXMLBGAME-26JUN02CD", "series_ticker": "KXMLBGAME",
                                     "markets": [_market("F", "Gamma", .4, .41), _market("F", "Delta", .58, .59)]}],
                         "cursor": ""},
    }
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(req, timeout):
        url = req.full_url
        seen.append(url)
        if "/series/" in url:
            return Resp(json.dumps(pages["/series/KXMLBGAME"]).encode())
        key = "/events#next" if "cursor=next" in url else "/events#"
        return Resp(json.dumps(pages[key]).encode())

    monkeypatch.setattr(K.urllib.request, "urlopen", fake)
    cfg = ArbConfig()
    payload = K.fetch_kalshi(cfg.kalshi, ["baseball_mlb", "not_a_sport"])
    games = parse_games(payload, cfg.kalshi)
    assert len(games) == 2 and all(g.fee_multiplier == 0.5 for g in games)
    assert any("with_nested_markets=true" in u and "status=open" in u for u in seen)


def test_matching_stays_inside_one_league():
    cfg = ArbConfig()
    games = parse_games(_payload(("KXNCAAMBGAME-26NOV28KUMIA", [("Kansas", .5, .51), ("Miami", .48, .49)]),
                                 series="KXNCAAMBGAME"), cfg.kalshi)
    nfl = _book_event("Miami Dolphins", "Kansas City Chiefs", 1.9, 1.9, sport="americanfootball_nfl")
    assert match_games(games, [nfl], cfg.kalshi) == []
    ncaab = _book_event("Miami Hurricanes", "Kansas Jayhawks", 1.9, 1.9, sport="basketball_ncaab")
    assert len(match_games(games, [ncaab], cfg.kalshi)) == 1
