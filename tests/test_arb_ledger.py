from datetime import datetime, timedelta, timezone

import pytest

from cody.arb.config import ArbConfig
from cody.arb.ledger import Ledger, LedgerError
from cody.arb.matched import MatchedOption, free_bet
from cody.arb.models import Event, Quote
from cody.arb.surebet import scan_events

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


def _opp():
    e = Event("e1", "basketball_nba", NOW + timedelta(hours=4), "Home", "Away")
    for book, outcome, price in [("a", "Home", 2.12), ("a", "Away", 1.80),
                                 ("b", "Home", 1.95), ("b", "Away", 1.98)]:
        e.quotes.append(Quote(book, "h2h", outcome, price, NOW))
    return scan_events([e], ArbConfig(), NOW).opportunities[0]


def test_record_settle_and_summarise(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    opp = _opp()
    pos = led.record_arb(opp)
    assert pos.id == "P0001" and pos.locked == pytest.approx(opp.worst_profit, abs=0.01)
    s = led.summary()
    assert s.open == 1 and s.realized == 0
    assert sum(s.staked_by_book.values()) == pytest.approx(opp.total_stake)

    led.settle("P0001", "Away")
    s = led.summary()
    assert s.open == 0 and s.realized > 0 and s.staked_by_book == {}


def test_ledger_is_append_only(tmp_path):
    path = tmp_path / "l.jsonl"
    led = Ledger(path)
    led.record_arb(_opp())
    before = path.read_text()
    led.settle("P0001", "void")
    assert path.read_text().startswith(before)
    assert led.positions()["P0001"].realized == 0.0


def test_settlement_mistakes_are_refused(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    led.record_arb(_opp())
    with pytest.raises(LedgerError):
        led.settle("P0001", "Hmoe")
    with pytest.raises(LedgerError):
        led.settle("P9999", "Home")
    led.settle("P0001", "Home")
    with pytest.raises(LedgerError):
        led.settle("P0001", "Home")


def test_matched_bet_records_both_sides(tmp_path):
    led = Ledger(tmp_path / "l.jsonl")
    opt = MatchedOption("m", "A @ B", "soccer_epl", NOW, "B", "bookie", "betfair_ex_uk",
                        free_bet(25, 5.0, 5.2, 0.05))
    pos = led.record_matched(opt)
    assert pos.stakes["bookie"] == 0.0          # a free bet costs nothing to place
    assert pos.locked > 0
    led.settle(pos.id, "B loses")
    assert led.summary().realized == pytest.approx(opt.bet.if_lay_wins, abs=0.01)
