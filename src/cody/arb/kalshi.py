"""Kalshi: a regulated exchange where a game contract pays $1 if a team wins.

Kalshi does not limit winning accounts (you trade against other people, not
the house), so it is the natural other side for sportsbook prices:

* **arb**: back one team at a sportsbook, buy the other team on Kalshi; or
  buy both teams on Kalshi when the two asks add up to less than $1.
* **hedge**: cover a sportsbook bonus bet with Kalshi contracts instead of a
  second sportsbook. Kalshi prices carry no bookmaker margin, so more of the
  bonus survives.

Reading prices needs no account. Contracts are bought in whole units here, the
taker fee is ``ceil(rate * multiplier * C * P * (1 - P))`` cents, and a
Kalshi game is only used when it can be matched to exactly one sportsbook
game and their prices broadly agree.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import ArbConfig, KalshiConfig
from .feeds import FeedError, parse_time
from .matched import HedgeBet, HedgeLeg, HedgeOption, MatchedReport
from .models import Event, Leg, Opportunity
from .surebet import book_allowed

KALSHI = "kalshi"


# ------------------------------------------------------------------- fees
def kalshi_fee(contracts: int, price: float, rate: float = 0.07,
               multiplier: float = 1.0) -> float:
    """Taker fee in dollars for one order, rounded up to the next cent."""
    if contracts <= 0:
        return 0.0
    raw = rate * multiplier * contracts * price * (1.0 - price)
    return math.ceil(round(raw * 100, 6)) / 100.0


def contract_cost(contracts: int, price: float, rate: float = 0.07,
                  multiplier: float = 1.0) -> float:
    return contracts * price + kalshi_fee(contracts, price, rate, multiplier)


# ------------------------------------------------------------------- model
@dataclass(frozen=True)
class KalshiBuy:
    """The cheapest way to hold "$1 if <team> wins"."""
    team: str
    ticker: str
    side: str          # "yes" on this team's market, or "no" on the other's
    price: float       # dollars per contract
    size: float        # contracts available at that price

    def describe(self, contracts: int) -> str:
        return f"buy {contracts} {self.side.upper()} on {self.ticker} @ ${self.price:.2f}"


@dataclass
class KalshiGame:
    event_ticker: str
    series: str
    title: str
    start: datetime | None
    fee_multiplier: float
    markets: dict[str, dict]            # team name -> raw market
    tie_pays: float | None = None       # NFL: a tie settles each side at $0.50
    game_date: date | None = None       # US date from the ticker (26NOV29 -> Nov 29)

    @property
    def teams(self) -> list[str]:
        return list(self.markets)

    def active(self) -> bool:
        return len(self.markets) == 2 and all(
            m.get("status") == "active" and not m.get("result")
            for m in self.markets.values())

    def best_buy(self, team: str) -> KalshiBuy | None:
        """YES on the team's own market, or NO on the opponent's."""
        other = next(t for t in self.markets if t != team)
        mine, theirs = self.markets[team], self.markets[other]
        options = []
        ya, ys = _f(mine.get("yes_ask_dollars")), _f(mine.get("yes_ask_size_fp"))
        if 0 < ya < 1 and ys > 0:
            options.append(KalshiBuy(team, mine["ticker"], "yes", ya, ys))
        # buying NO fills against YES bids, so its size is the YES bid size
        na, ns = _f(theirs.get("no_ask_dollars")), _f(theirs.get("yes_bid_size_fp"))
        if 0 < na < 1 and ns > 0:
            options.append(KalshiBuy(team, theirs["ticker"], "no", na, ns))
        return min(options, key=lambda b: b.price) if options else None

    def mid(self, team: str) -> float | None:
        m = self.markets[team]
        bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
        if 0 < bid < ask < 1:
            return (bid + ask) / 2
        return ask if 0 < ask < 1 else None


_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def ticker_date(event_ticker: str) -> date | None:
    """Kalshi's "occurrence" time is not the kickoff; the ticker's date is reliable."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker)
    if not m or m.group(2) not in _MONTHS:
        return None
    try:
        return date(2000 + int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)))
    except ValueError:
        return None


def _us_date(when: datetime) -> date:
    try:
        from zoneinfo import ZoneInfo
        return when.astimezone(ZoneInfo("America/New_York")).date()
    except Exception:                       # no tz database (e.g. bare Windows)
        return (when.astimezone(timezone.utc) - timedelta(hours=5)).date()


def _f(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------- feed
def parse_games(payload: dict, kcfg: KalshiConfig) -> list[KalshiGame]:
    """payload: {"series": {ticker: {...}}, "events": [...]} as saved by fetch."""
    multipliers = {t: _f(s.get("fee_multiplier")) or 1.0
                   for t, s in (payload.get("series") or {}).items()}
    tie_series = {kcfg.series[s] for s in kcfg.tie_sports if s in kcfg.series}
    games = []
    for ev in payload.get("events", []):
        markets = {}
        for m in ev.get("markets") or []:
            name = m.get("yes_sub_title")
            if name:
                markets[name] = m
        if len(markets) != 2:
            continue                       # not a two-team game market
        first = next(iter(markets.values()))
        when = first.get("occurrence_datetime") or first.get("expected_expiration_time")
        series = ev.get("series_ticker", "")
        games.append(KalshiGame(
            event_ticker=ev["event_ticker"], series=series, title=ev.get("title", ""),
            start=parse_time(when) if when else None,
            fee_multiplier=multipliers.get(series, 1.0), markets=markets,
            tie_pays=0.5 if series in tie_series else None,
            game_date=ticker_date(ev["event_ticker"])))
    return games


def load_games_file(path: str | Path, kcfg: KalshiConfig) -> list[KalshiGame]:
    p = Path(path)
    if not p.exists():
        raise FeedError(f"kalshi file not found: {p}")
    return parse_games(json.loads(p.read_text()), kcfg)


def _get(kcfg: KalshiConfig, path: str, params: dict | None = None) -> dict:
    url = f"{kcfg.base_url}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "cody-arb/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=kcfg.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise FeedError(f"kalshi HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise FeedError(f"kalshi unreachable: {exc.reason}") from exc


def fetch_kalshi(kcfg: KalshiConfig, sports: list[str], max_pages: int = 10) -> dict:
    """Open game events (with markets) for the given sportsbook sport keys."""
    payload: dict = {"series": {}, "events": []}
    for sport in sports:
        series = kcfg.series.get(sport)
        if not series:
            continue
        try:
            payload["series"][series] = _get(kcfg, f"/series/{series}").get("series", {})
        except FeedError:
            payload["series"][series] = {}     # fall back to multiplier 1
        cursor = ""
        for _ in range(max_pages):
            params = {"series_ticker": series, "status": "open",
                      "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = _get(kcfg, "/events", params)
            payload["events"].extend(page.get("events") or [])
            cursor = page.get("cursor") or ""
            if not cursor:
                break
    return payload


# ---------------------------------------------------------------- matching
# applied to single words on both sides, so either spelling matches the other
_WORD_ALIASES = {"state": "st", "saint": "st", "mount": "mt", "fort": "ft",
                 "university": "", "univ": ""}


def _tokens(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[.'’()]", "", s)
    out = []
    for t in re.split(r"[\s\-/]+", s):
        t = _WORD_ALIASES.get(t, t)
        if t:
            out.append(t)
    return out


def team_matches(kalshi_name: str, book_name: str) -> bool:
    """Kalshi says "Boise St.", "New York G", "Oklahoma City"; books say the full name."""
    k, b = _tokens(kalshi_name), _tokens(book_name)
    if not k or len(k) > len(b):
        return False
    *head, last = k
    if b[:len(head)] != head:
        return False
    nxt = b[len(head)]
    if len(last) == 1:                     # "New York G" -> Giants
        return nxt.startswith(last)
    return nxt == last


@dataclass
class Match:
    game: KalshiGame
    event: Event
    to_book: dict[str, str]                # kalshi team -> sportsbook team name


def match_games(games: list[KalshiGame], events: list[Event], kcfg: KalshiConfig,
                counts: Counter | None = None) -> list[Match]:
    counts = counts if counts is not None else Counter()
    sport_of = {series: sport for sport, series in kcfg.series.items()}
    out = []
    for g in games:
        if not g.active():
            counts["kalshi_inactive"] += 1
            continue
        a, b = g.teams
        found = []
        for ev in events:
            if ev.sport != sport_of.get(g.series):
                continue                       # same league only
            if g.game_date is not None:
                if abs((_us_date(ev.commence_time) - g.game_date).days) > kcfg.max_day_diff:
                    continue
            elif g.start and abs((ev.commence_time - g.start).total_seconds()) > 36 * 3600:
                continue
            for x, y in ((ev.home, ev.away), (ev.away, ev.home)):
                if team_matches(a, x) and team_matches(b, y):
                    found.append(Match(g, ev, {a: x, b: y}))
        if not found:
            counts["kalshi_unmatched"] += 1
        elif len(found) > 1:
            counts["kalshi_ambiguous"] += 1
        else:
            out.append(found[0])
    return out


# ------------------------------------------------------------- sportsbooks
def _book_prices(ev: Event, team: str, cfg: ArbConfig, now: datetime,
                 books: list[str] | None = None) -> list[tuple[str, float]]:
    out = []
    for q in ev.quotes:
        if q.market != "h2h" or q.outcome != team or cfg.is_exchange(q.book):
            continue
        if not book_allowed(q.book, cfg) or (books and q.book not in books):
            continue
        if (now - q.last_update).total_seconds() > cfg.scan.max_quote_age_s:
            continue
        out.append((q.book, q.price))
    return out


def _fair_prob(ev: Event, team: str, other: str, cfg: ArbConfig, now: datetime) -> float | None:
    """Sportsbook consensus win probability with the margin taken out."""
    probs = []
    by_book: dict[str, dict[str, float]] = {}
    for q in ev.quotes:
        if q.market == "h2h" and book_allowed(q.book, cfg) and not cfg.is_exchange(q.book):
            by_book.setdefault(q.book, {})[q.outcome] = q.price
    for prices in by_book.values():
        if team in prices and other in prices:
            pa, pb = 1 / prices[team], 1 / prices[other]
            probs.append(pa / (pa + pb))
    return sum(probs) / len(probs) if probs else None


def _insane(m: Match, cfg: ArbConfig, now: datetime) -> str | None:
    """Why this match can't be trusted, or None. Kalshi and the books must
    broadly agree on who is favoured, or the teams are mismatched."""
    a, b = m.game.teams
    fair = _fair_prob(m.event, m.to_book[a], m.to_book[b], cfg, now)
    if fair is None:
        return "no_licensed_book_price"
    mid = m.game.mid(a)
    if mid is None:
        return "no_kalshi_price"
    if abs(fair - mid) > cfg.kalshi.max_prob_gap:
        return "kalshi_price_mismatch"
    return None


# ------------------------------------------------------------------ arbs
@dataclass
class KalshiReport:
    now: datetime
    matched: int = 0
    opportunities: list[Opportunity] = field(default_factory=list)
    rejections: Counter = field(default_factory=Counter)


def _plan_book_vs_kalshi(d: float, buy: KalshiBuy, mult: float, rate: float,
                         budget: float, round_to: float, max_leg: float,
                         tie_pays: float | None):
    """Back at decimal d at a book, buy N Kalshi contracts on the other team."""
    best = None
    n_max = min(int(min(budget, max_leg) / buy.price), int(buy.size))
    for n in range(1, n_max + 1):
        cost = contract_cost(n, buy.price, rate, mult)
        ideal = n / d
        step = round_to or 0.01
        for s in {math.floor(ideal / step) * step, math.ceil(ideal / step) * step}:
            if s <= 0 or s > max_leg or s + cost > budget:
                continue
            total = s + cost
            outcomes = [s * d - total, n - total]          # book side wins, kalshi side wins
            if tie_pays is not None:
                outcomes.append(n * tie_pays - cost)        # book refunds, kalshi pays half
            worst = min(outcomes)
            if best is None or worst > best[0] + 1e-12:
                best = (worst, n, s, cost, outcomes)
    return best


def _plan_kalshi_pair(buy_a: KalshiBuy, buy_b: KalshiBuy, mult: float, rate: float,
                      budget: float):
    """Buy N of each side on Kalshi: one of them pays $1 (a tie pays $0.50 each)."""
    best = None
    n_max = min(int(budget / (buy_a.price + buy_b.price)), int(buy_a.size), int(buy_b.size))
    for n in range(1, n_max + 1):
        cost = contract_cost(n, buy_a.price, rate, mult) + contract_cost(n, buy_b.price, rate, mult)
        if cost > budget:
            break
        worst = n - cost
        if best is None or worst > best[0] + 1e-12:
            best = (worst, n, cost)
    return best


def scan_kalshi(games: list[KalshiGame], events: list[Event], cfg: ArbConfig,
                now: datetime, budget: float | None = None) -> KalshiReport:
    sc, kc = cfg.scan, cfg.kalshi
    budget = sc.bankroll_per_arb_usd if budget is None else budget
    rep = KalshiReport(now=now)
    matches = match_games(games, events, kc, rep.rejections)
    rep.matched = len(matches)
    for m in matches:
        ev, g = m.event, m.game
        if (ev.commence_time - now).total_seconds() < sc.min_lead_time_s:
            rep.rejections["starts_too_soon"] += 1
            continue
        why = _insane(m, cfg, now)
        if why:
            rep.rejections[why] += 1
            continue
        a, b = g.teams
        buys = {t: g.best_buy(t) for t in (a, b)}
        candidates = []

        # 1) both sides on Kalshi
        if buys[a] and buys[b] and buys[a].price + buys[b].price < 1:
            plan = _plan_kalshi_pair(buys[a], buys[b], g.fee_multiplier, kc.fee_rate, budget)
            if plan:
                worst, n, cost = plan
                legs = [_kalshi_leg(buys[t], n, g, kc, now) for t in (a, b)]
                candidates.append((worst, cost, legs, {}))

        # 2) one side at a sportsbook, the other on Kalshi
        for book_team, k_team in ((a, b), (b, a)):
            kb = buys[k_team]
            if kb is None:
                continue
            prices = _book_prices(ev, m.to_book[book_team], cfg, now)
            if not prices:
                continue
            book, d = max(prices, key=lambda bp: bp[1])
            if 1 / d + kb.price >= 1:
                continue                  # not an arb even before fees
            plan = _plan_book_vs_kalshi(d, kb, g.fee_multiplier, kc.fee_rate, budget,
                                        sc.stake_round_to, sc.max_stake_per_book_usd,
                                        g.tie_pays)
            if plan is None:
                continue
            worst, n, s, cost, outcomes = plan
            legs = [Leg(m.to_book[book_team], book, d, d, s, _latest(ev, book)),
                    _kalshi_leg(kb, n, g, kc, now)]
            extra = {"Tie (book refunds, Kalshi pays $0.50)": outcomes[2]} \
                if g.tie_pays is not None else {}
            candidates.append((worst, s + cost, legs, extra))

        if not candidates:
            continue
        worst, total, legs, extra = max(candidates, key=lambda c: c[0])
        roi = worst / total if total else 0.0
        if worst <= 0:
            rep.rejections["rounding_or_fees_kill_edge"] += 1
            continue
        if roi > sc.max_roi:
            rep.rejections["too_good_to_be_true"] += 1
            continue
        if roi < sc.min_roi:
            rep.rejections["edge_too_thin"] += 1
            continue
        payouts = [l.payout for l in legs]
        rep.opportunities.append(Opportunity(
            event_id=g.event_ticker, event=ev.name, sport=ev.sport, market="h2h+kalshi",
            commence_time=ev.commence_time, legs=legs,
            margin=sum(l.stake for l in legs) / min(payouts),
            total_stake=total, worst_profit=worst, best_profit=max(p - total for p in payouts),
            extra_outcomes=extra))
    rep.opportunities.sort(key=lambda o: o.roi, reverse=True)
    return rep


def _latest(ev: Event, book: str) -> datetime:
    stamps = [q.last_update for q in ev.quotes if q.book == book]
    return max(stamps) if stamps else ev.commence_time


def _kalshi_leg(buy: KalshiBuy, n: int, g: KalshiGame, kc: KalshiConfig,
                now: datetime) -> Leg:
    cost = contract_cost(n, buy.price, kc.fee_rate, g.fee_multiplier)
    return Leg(outcome=buy.team, book=KALSHI, price=round(1 / buy.price, 4),
               effective=n / cost, stake=cost, last_update=now, note=buy.describe(n))


# ------------------------------------------------------------------ hedges
def kalshi_hedges(games: list[KalshiGame], events: list[Event], cfg: ArbConfig,
                  now: datetime, amount: float, kind: str = "free_snr",
                  back_books: list[str] | None = None) -> MatchedReport:
    """Cover a sportsbook bonus / qualifying bet with Kalshi contracts."""
    sc, kc, mc = cfg.scan, cfg.kalshi, cfg.matched
    report = MatchedReport()
    for m in match_games(games, events, kc, report.rejections):
        ev, g = m.event, m.game
        if (ev.commence_time - now).total_seconds() < sc.min_lead_time_s:
            report.rejections["starts_too_soon"] += 1
            continue
        why = _insane(m, cfg, now)
        if why:
            report.rejections[why] += 1
            continue
        for back_team, cover_team in (g.teams, list(reversed(g.teams))):
            kb = g.best_buy(cover_team)
            if kb is None:
                continue
            for book, b in _book_prices(ev, m.to_book[back_team], cfg, now, back_books):
                if not mc.min_back_odds <= b <= mc.max_back_odds:
                    report.rejections["back_odds_out_of_range"] += 1
                    continue
                if 1 / b + kb.price < 1 - sc.max_roi:
                    report.rejections["too_good_to_be_true"] += 1
                    continue
                bet = hedge_with_kalshi(kind, amount, m.to_book[back_team], b, kb,
                                        g.fee_multiplier, kc.fee_rate, g.tie_pays)
                if bet is None:
                    continue
                n = round(bet.hedges[0].stake * bet.hedges[0].effective)
                if n > kb.size:
                    report.rejections["thin_kalshi_book"] += 1
                    continue
                report.options.append(HedgeOption(ev.id, ev.name, ev.sport,
                                                  ev.commence_time, book, bet))
    report.options.sort(key=lambda o: o.bet.locked_profit, reverse=True)
    return report


def hedge_with_kalshi(kind: str, amount: float, back_outcome: str, back_odds: float,
                      buy: KalshiBuy, mult: float = 1.0, rate: float = 0.07,
                      tie_pays: float | None = None) -> HedgeBet | None:
    """Back ``amount`` at ``back_odds``; buy whole contracts paying $1 if it loses."""
    gross = back_odds - 1 if kind == "free_snr" else back_odds
    payout = amount * gross
    cash = amount if kind == "qualifying" else 0.0
    best = None
    for n in range(max(1, math.floor(payout) - 2), math.ceil(payout) + 3):
        cost = contract_cost(n, buy.price, rate, mult)
        rows = [(back_outcome, payout - cost - cash), (buy.team, n - cost - cash)]
        worst = min(r[1] for r in rows)
        if best is None or worst > best[0] + 1e-12:
            best = (worst, n, cost, rows)
    if best is None:
        return None
    _, n, cost, rows = best
    note = buy.describe(n)
    if tie_pays is not None:
        # the book refunds the bet (a bonus bet comes back as a bonus bet, which
        # is not counted here) and Kalshi pays $0.50 a contract
        note += f"; if the game ties: {n * tie_pays - cost:+.2f}"
    leg = HedgeLeg(outcome=buy.team, book=KALSHI, price=round(1 / buy.price, 4),
                   effective=n / cost, stake=cost)
    return HedgeBet(kind, amount, back_outcome, back_odds, (leg,), tuple(rows), note=note)
