"""Odds feeds.

The wire format is The Odds API v4 (``/v4/sports/{sport}/odds``). A snapshot
saved from that endpoint, or a hand-written file in the same shape, loads with
``load_events_file``; ``fetch_odds_api`` pulls the same data live.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import FeedConfig
from .models import Event, Quote


class FeedError(RuntimeError):
    pass


def parse_time(text: str) -> datetime:
    dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_events(payload: Iterable[dict[str, Any]]) -> list[Event]:
    events: list[Event] = []
    for raw in payload:
        try:
            ev = Event(
                id=str(raw["id"]),
                sport=str(raw.get("sport_key", "")),
                commence_time=parse_time(raw["commence_time"]),
                home=str(raw.get("home_team", "")),
                away=str(raw.get("away_team", "")),
            )
        except (KeyError, ValueError) as exc:
            raise FeedError(f"malformed event: {exc}") from exc
        for bm in raw.get("bookmakers", []) or []:
            book = str(bm["key"])
            book_ts = bm.get("last_update")
            for mk in bm.get("markets", []) or []:
                ts = mk.get("last_update") or book_ts
                if ts is None:
                    continue          # an undated price cannot pass the stale gate
                when = parse_time(ts)
                for oc in mk.get("outcomes", []) or []:
                    try:
                        price = float(oc["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if price <= 1.0:
                        continue
                    point = oc.get("point")
                    ev.quotes.append(Quote(
                        book=book, market=str(mk["key"]), outcome=str(oc["name"]),
                        price=price, last_update=when,
                        point=None if point is None else float(point),
                    ))
        events.append(ev)
    return events


def load_events_file(path: str | Path) -> list[Event]:
    p = Path(path)
    if not p.exists():
        raise FeedError(f"odds file not found: {p}")
    data = json.loads(p.read_text())
    if isinstance(data, dict):           # allow {"events": [...]} wrappers
        data = data.get("events", data.get("data", []))
    return parse_events(data)


def snapshot_time(events: list[Event]) -> datetime | None:
    """Latest price timestamp in a snapshot: the moment it was captured."""
    stamps = [q.last_update for e in events for q in e.quotes]
    return max(stamps) if stamps else None


@dataclass
class FetchResult:
    events: list[Event]
    raw: list[dict[str, Any]]
    requests_remaining: str | None
    requests_used: str | None


def fetch_odds_api(cfg: FeedConfig, sport: str, markets: list[str],
                   api_key: str | None = None) -> FetchResult:
    key = api_key or os.environ.get(cfg.api_key_env, "")
    if not key:
        raise FeedError(
            f"no API key: set {cfg.api_key_env} (free key at the-odds-api.com)")
    query = urllib.parse.urlencode({
        "apiKey": key,
        "regions": ",".join(cfg.regions),
        "markets": ",".join(markets),
        "oddsFormat": "decimal",
        "dateFormat": "iso",
    })
    url = f"{cfg.base_url}/sports/{urllib.parse.quote(sport)}/odds/?{query}"
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "cody-arb/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=cfg.timeout_s) as resp:
            body = resp.read().decode("utf-8")
            remaining = resp.headers.get("x-requests-remaining")
            used = resp.headers.get("x-requests-used")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise FeedError(f"odds api HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise FeedError(f"odds api unreachable: {exc.reason}") from exc
    raw = json.loads(body)
    if not isinstance(raw, list):
        raise FeedError(f"unexpected odds api response: {str(raw)[:300]}")
    return FetchResult(parse_events(raw), raw, remaining, used)
