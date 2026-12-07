"""Parsers against real API responses saved on 2026-12-07, and the HTTP
client's retry and spacing rules."""
import io
import json
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

from cody.night.feeds import (
    parse_dexscreener_pairs,
    parse_gecko_new_pools,
    parse_gecko_ohlcv,
    parse_rugcheck,
)
from cody.night.http import FeedError, JsonHttp
from cody.night.live import _tokens_bought

FIX = Path(__file__).parent / "fixtures" / "night"


def load(name):
    return json.loads((FIX / name).read_text())


def test_dexscreener_pairs():
    views = parse_dexscreener_pairs(load("dexscreener_tokens.json"), now=1.0)
    # ADAMTOSHI's pair is priced in another memecoin (BITCOINER), not SOL or
    # USDC: a price like that is skipped rather than trusted
    assert set(v.symbol for v in views.values()) == {"Prophecy", "SCHROD"}
    p = views["8XhWDbnCNTJ95trNNzhNVKpP1onvZrdGD1Thr6Atpump"]
    assert p.dex == "pumpfun" and p.liquidity_usd is None  # bonding curve
    assert p.market_cap_usd == pytest.approx(7905.52)
    assert p.change_m5 == pytest.approx(0.3254)
    assert (p.buys_m5, p.sells_m5) == (147, 130)
    assert p.pair_created_ts == pytest.approx(1796612953.0)


def test_dexscreener_prefers_the_liquid_pair_and_skips_junk():
    pairs = load("dexscreener_tokens.json")
    curve = dict(pairs[0])
    pool = dict(pairs[0], dexId="pumpswap", pairAddress="POOL",
                liquidity={"usd": 9000.0})
    other_chain = dict(pairs[0], chainId="base")
    views = parse_dexscreener_pairs([curve, pool, other_chain], now=1.0)
    assert len(views) == 1
    assert next(iter(views.values())).pair_address == "POOL"


def test_gecko_new_pools():
    pools = parse_gecko_new_pools(load("gecko_new_pools.json"))
    assert len(pools) == 3
    first = pools[0]
    assert first.mint == "7HKSnZNt2sygiBJ4FijmafBcBv4cPGHZqBjJ9cKvpump"
    assert first.dex == "pump-fun"
    assert first.reserve_usd == pytest.approx(3125.7994)
    assert datetime.fromtimestamp(first.created_ts).year == 2026


def test_gecko_minute_candles_are_sorted_minutes():
    rows = parse_gecko_ohlcv(load("gecko_ohlcv.json"))
    assert rows == sorted(rows)
    assert all(ts % 60 == 0 for ts, _ in rows)
    assert parse_gecko_ohlcv({}) == []


def test_rugcheck_clean_report():
    r = parse_rugcheck(load("rugcheck_clean.json"))
    assert r.creator == "4yNzLeSEVC9tEusSs6XDkBT7NRkAxnx15xAhUTEMxLE5"
    assert r.creator_pct == 0.0
    assert r.mint_authority is None and r.freeze_authority is None
    assert "7tLzjLbmmpeJ7Uux2AdqYuE1L81FJXKcjUhoeGsiwe2a" in r.pool_owners
    owners = {h.owner for h in r.holders_excluding_pools()}
    assert "7tLzjLbmmpeJ7Uux2AdqYuE1L81FJXKcjUhoeGsiwe2a" not in owners
    assert r.risks == ()


def test_rugcheck_copycat_report():
    r = parse_rugcheck(load("rugcheck_copycat_bundled.json"))
    assert r.has_risk("Copycat token")
    assert r.creator_pct == pytest.approx(0.1109, abs=0.0001)


def test_rugcheck_empty_report_is_a_feed_error():
    with pytest.raises(FeedError):
        parse_rugcheck({})


def test_tracked_wallet_buy_detection():
    tx = {"meta": {"err": None,
                   "preTokenBalances": [],
                   "postTokenBalances": [
                       {"owner": "W", "mint": "COIN",
                        "uiTokenAmount": {"amount": "500"}},
                       {"owner": "W", "mint": "So11111111111111111111111111111111111111112",
                        "uiTokenAmount": {"amount": "1"}},
                       {"owner": "SOMEONE", "mint": "OTHER",
                        "uiTokenAmount": {"amount": "9"}}]}}
    assert _tokens_bought(tx, "W") == ["COIN"]


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------
class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def test_http_retries_429_then_gives_up(monkeypatch):
    calls = []

    def boom(req, timeout):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", boom)
    ft = FakeTime()
    http = JsonHttp(retries=2, sleep=ft.sleep, clock=ft.clock, spacing={})
    with pytest.raises(FeedError, match="HTTP 429"):
        http.get("https://api.example.test/x")
    assert len(calls) == 3
    assert http.failures == 1


def test_http_does_not_retry_a_404(monkeypatch):
    calls = []

    def missing(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", missing)
    ft = FakeTime()
    with pytest.raises(FeedError, match="HTTP 404"):
        JsonHttp(sleep=ft.sleep, clock=ft.clock).get("https://api.example.test/x")
    assert calls == [1]


def test_http_spaces_calls_to_the_same_host(monkeypatch):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen",
                        lambda req, timeout: Resp(b'{"ok": true}'))
    ft = FakeTime()
    http = JsonHttp(sleep=ft.sleep, clock=ft.clock,
                    spacing={"api.geckoterminal.com": 2.2})
    assert http.get("https://api.geckoterminal.com/a") == {"ok": True}
    http.get("https://api.geckoterminal.com/b")
    assert ft.slept == [pytest.approx(2.2)]


def test_next_local_wake_up_time():
    from cody.cli import next_local_time
    evening = datetime(2026, 12, 7, 22, 0).timestamp()
    morning = datetime.fromtimestamp(next_local_time("07:00", evening))
    assert (morning.day, morning.hour, morning.minute) == (8, 7, 0)


def test_windows_launcher_time_zone_offset(monkeypatch):
    """The launcher passes the PC's offset; 07:00 then means 7 AM there."""
    import os
    import time as _time
    from datetime import timezone
    from cody.cli import apply_utc_offset_env, next_local_time
    if not hasattr(_time, "tzset"):
        pytest.skip("no tzset on this platform")
    old_tz = os.environ.get("TZ")
    try:
        monkeypatch.setenv("CODY_UTC_OFFSET_MIN", "-300")  # New York, winter
        apply_utc_offset_env()
        ten_pm_new_york = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc).timestamp()
        assert datetime.fromtimestamp(ten_pm_new_york).hour == 22
        wake = next_local_time("07:00", ten_pm_new_york)
        assert wake - ten_pm_new_york == pytest.approx(9 * 3600)
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        _time.tzset()
