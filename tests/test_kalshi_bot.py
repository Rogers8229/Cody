"""The Harvester bot: live signals mirror the study, and the paper ledger is honest."""
import json

import pytest

from cody.kalshi.bot import (BotConfig, LiveRule, PaperLedger, Signal, _fill_through,
                             market_signals, summary)
from cody.kalshi.crypto import prob_yes

NOW = 1_800_000_000.0


def mkt(bid="0.04", ask="0.06", vol="5000", hours=10.0, **kw):
    from datetime import datetime, timezone
    exp = datetime.fromtimestamp(NOW + hours * 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    d = {"ticker": "KXT-1", "event_ticker": "KXT-EV", "yes_bid_dollars": bid,
         "yes_ask_dollars": ask, "volume_fp": vol, "expected_expiration_time": exp}
    d.update(kw)
    return d


RULE = LiveRule(name="maker-no-favs", mode="maker", hours=(3, 12), price=(0.90, 0.98))


def test_signal_uses_the_side_and_price_the_study_measured():
    s = market_signals(mkt(), "Sports", [RULE], BotConfig(), NOW)
    # maker NO bid = 1 - YES ask = 0.94, inside 90-98c; YES bid 0.04 is not
    assert [(x.side, x.price) for x in s] == [("no", 0.94)]


def test_taker_signal_pays_the_ask():
    r = LiveRule(name="t", mode="taker", hours=(3, 12), price=(0.90, 0.98))
    s = market_signals(mkt(), "Sports", [r], BotConfig(), NOW)
    assert [(x.side, x.price) for x in s] == [("no", 0.96)]


@pytest.mark.parametrize("kw", [dict(hours=20), dict(vol="10"), dict(bid="0.0"),
                                dict(bid="0.10", ask="0.40")])
def test_gates_reject(kw):
    assert market_signals(mkt(**kw), "Sports", [RULE], BotConfig(), NOW) == []


def test_category_filter():
    r = LiveRule(name="w", mode="maker", hours=(3, 12), price=(0.9, 0.98),
                 categories=["Weather"])
    assert market_signals(mkt(), "Sports", [r], BotConfig(), NOW) == []
    assert market_signals(mkt(), "Climate and Weather", [r], BotConfig(), NOW)


def test_fill_requires_trading_through_the_price():
    assert not _fill_through([{"yes_price_dollars": "0.40"}], "yes", 0.40)
    assert _fill_through([{"yes_price_dollars": "0.39"}], "yes", 0.40)
    # NO bid at 0.94 == YES offer at 0.06: fills when YES trades above 0.06
    assert _fill_through([{"yes_price_dollars": "0.07"}], "no", 0.94)
    assert not _fill_through([{"yes_price_dollars": "0.06"}], "no", 0.94)


def sig(**kw):
    d = dict(rule="r", mode="taker", ticker="A", event_ticker="E", side="no", price=0.9,
             hours_to_expiry=5.0, category="Sports")
    d.update(kw)
    return Signal(**d)


def test_ledger_replays_to_the_same_state(tmp_path):
    path = tmp_path / "led.jsonl"
    led = PaperLedger(path, 1000)
    led.order(sig(), 100)
    oid = next(iter(led.orders))
    led.fill(led.orders[oid], fee=0.63)
    assert led.cash == pytest.approx(1000 - 90.63)
    led.settle(oid, "no")
    again = PaperLedger(path, 1000)
    assert again.cash == pytest.approx(led.cash) == pytest.approx(1000 - 90.63 + 100)
    s = summary(again)
    assert s["settled"] == 1 and s["wins"] == 1 and s["realized_pnl"] == pytest.approx(9.37)


def test_losing_settlement_pays_nothing(tmp_path):
    led = PaperLedger(tmp_path / "l.jsonl", 1000)
    led.order(sig(), 100)
    oid = next(iter(led.orders))
    led.fill(led.orders[oid], fee=0.63)
    led.settle(oid, "yes")
    assert summary(led)["realized_pnl"] == pytest.approx(-90.63)


def test_bot_config_round_trip(tmp_path):
    p = tmp_path / "bot.json"
    p.write_text(json.dumps({"rules": [{"name": "x", "mode": "maker", "hours": [3, 12],
                                        "price": [0.9, 0.98], "categories": None}],
                             "stake_frac": 0.02}))
    cfg = BotConfig.load(p)
    assert cfg.rules[0].hours == (3, 12) and cfg.stake_frac == 0.02


# --- crypto fair value ---------------------------------------------------------------

def test_at_the_money_is_about_half():
    assert prob_yes(100.0, 100.0, None, "greater", 0.001, 30) == pytest.approx(0.5, abs=0.01)


def test_deep_strikes_go_to_zero_and_one():
    assert prob_yes(100.0, 120.0, None, "greater", 0.001, 30) < 1e-6
    assert prob_yes(100.0, None, 120.0, "less", 0.001, 30) > 1 - 1e-6


def test_range_probabilities_add_up():
    s, v, m = 100.0, 0.001, 30
    lo = prob_yes(s, None, 99.0, "less", v, m)
    mid = prob_yes(s, 99.0, 101.0, "between", v, m)
    hi = prob_yes(s, 101.0, None, "greater", v, m)
    assert lo + mid + hi == pytest.approx(1.0, abs=1e-9)
