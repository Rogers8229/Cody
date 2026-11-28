import io
import json
from pathlib import Path

import pytest

from cody.arb import feeds
from cody.arb.config import ArbConfig, ConfigError
from cody.arb.feeds import FeedError, fetch_odds_api, parse_events

ROOT = Path(__file__).resolve().parents[1]

RAW = [{
    "id": "abc", "sport_key": "basketball_nba", "commence_time": "2026-11-29T00:30:00Z",
    "home_team": "Home", "away_team": "Away",
    "bookmakers": [{
        "key": "draftkings", "last_update": "2026-11-28T19:59:00Z",
        "markets": [
            {"key": "h2h", "outcomes": [{"name": "Home", "price": 1.9},
                                        {"name": "Away", "price": 1.0}]},
            {"key": "spreads", "last_update": "2026-11-28T19:58:00Z",
             "outcomes": [{"name": "Home", "price": 1.91, "point": -3.5},
                          {"name": "Away", "price": 1.91, "point": 3.5}]}]}]}]


def test_parses_the_odds_api_shape():
    (e,) = parse_events(RAW)
    assert e.name == "Away @ Home"
    h2h = [q for q in e.quotes if q.market == "h2h"]
    assert len(h2h) == 1                         # price 1.0 dropped
    assert h2h[0].last_update.isoformat() == "2026-11-28T19:59:00+00:00"  # book fallback
    spread = [q for q in e.quotes if q.market == "spreads"]
    assert {q.label for q in spread} == {"Home -3.5", "Away +3.5"}
    assert spread[0].last_update.minute == 58


def test_malformed_event_raises():
    with pytest.raises(FeedError):
        parse_events([{"id": "x"}])


def test_live_fetch_needs_a_key(monkeypatch):
    monkeypatch.delenv("ODDS_API_KEY", raising=False)
    with pytest.raises(FeedError, match="ODDS_API_KEY"):
        fetch_odds_api(ArbConfig().feed, "upcoming", ["h2h"])


def test_live_fetch_parses_response_and_quota(monkeypatch):
    seen = {}

    class Resp(io.BytesIO):
        headers = {"x-requests-remaining": "499", "x-requests-used": "1"}
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout):
        seen["url"] = req.full_url
        return Resp(json.dumps(RAW).encode())

    monkeypatch.setattr(feeds.urllib.request, "urlopen", fake_urlopen)
    res = fetch_odds_api(ArbConfig().feed, "basketball_nba", ["h2h", "spreads"], "KEY")
    assert len(res.events) == 1 and res.requests_remaining == "499"
    assert "/sports/basketball_nba/odds/" in seen["url"]
    assert "markets=h2h%2Cspreads" in seen["url"] and "oddsFormat=decimal" in seen["url"]


def test_shipped_config_loads_and_typos_are_rejected():
    cfg = ArbConfig.load(ROOT / "config" / "arb.yaml")
    assert cfg.commission("betfair_ex_uk") == 0.05 and cfg.commission("draftkings") == 0
    with pytest.raises(ConfigError):
        ArbConfig.from_dict({"scan": {"min_rio": 0.01}})
    with pytest.raises(ConfigError):
        ArbConfig.from_dict({"scan": {"min_roi": 0.1, "max_roi": 0.05}})
    with pytest.raises(ConfigError):
        ArbConfig.from_dict({"scna": {}})
