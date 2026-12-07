"""Record a night, replay it: same settings give the same trades, different
settings give an honest what-if, and nothing from later leaks in."""
import gzip
import json

import pytest

from cody.config import NightConfig
from cody.night.http import FeedError
from cody.night.session import NightSession
from cody.night.tape import (
    RecordingFeeds,
    TapeFeeds,
    evidence_from_dict,
    evidence_to_dict,
    replay_night,
    rug_from_dict,
    rug_to_dict,
    start_tape,
)
from tests.test_night_session import END, START, Clock, FakeFeeds


def record_night(tmp_path, cfg=None):
    clock = Clock(START)
    tape = tmp_path / "tape.jsonl.gz"
    writer = start_tape(tape, START, END, {})
    feeds = RecordingFeeds(FakeFeeds(clock), writer, clock)
    session = NightSession(cfg or NightConfig(), feeds, tmp_path / "live", START,
                           END, clock=clock, sleep=clock.sleep, echo=lambda _: None)
    session.run()
    writer.close()
    return tape, session


def test_replay_with_the_same_settings_makes_the_same_trades(tmp_path):
    tape, live = record_night(tmp_path)
    result = replay_night(tape, NightConfig(), tmp_path / "replay", echo=lambda _: None)
    live_log = (tmp_path / "live" / "trades.log").read_text()
    replay_log = (tmp_path / "replay" / "trades.log").read_text()
    assert live_log and replay_log == live_log
    assert result["end_balance"] == pytest.approx(live.summary()["end_balance"])


def test_replay_with_other_settings_is_a_what_if(tmp_path):
    tape, _ = record_night(tmp_path)
    strict = NightConfig(min_volume_spike=5.0)  # the tape's spikes are 4x
    result = replay_night(tape, strict, tmp_path / "strict", echo=lambda _: None)
    assert result["buys"] == 0
    assert result["end_balance"] == pytest.approx(50.0)


def test_replay_never_sees_the_future(tmp_path):
    tape, _ = record_night(tmp_path)
    clock = Clock(START - 1)
    feeds = TapeFeeds(tape, clock)
    assert feeds.markets(["GOOD"], START - 1) == {}
    first = feeds.markets(["GOOD"], START)["GOOD"]
    later = feeds.markets(["GOOD"], START + 1800)["GOOD"]
    assert first.ts == START and later.ts <= START + 1800
    assert later.price_usd > first.price_usd


def test_a_coin_the_live_run_never_checked_is_unverified(tmp_path):
    tape, _ = record_night(tmp_path)
    feeds = TapeFeeds(tape, Clock(START + 60))
    with pytest.raises(FeedError, match="not on the tape"):
        feeds.rug_report("NEVER-SEEN")
    assert not feeds.block0("NEVER-SEEN", None, []).complete


def test_a_tape_cut_off_by_a_crash_still_replays(tmp_path):
    tape, _ = record_night(tmp_path)
    with gzip.open(tape, "at", encoding="utf-8") as fh:
        fh.write('{"kind": "markets", "t": 17')  # half a line
    feeds = TapeFeeds(tape, Clock(START))
    assert feeds.header["end_ts"] == END


def test_models_survive_the_round_trip(tmp_path):
    feeds = FakeFeeds(Clock(START))
    rug = feeds.rug_report("GOOD")
    assert rug_from_dict(json.loads(json.dumps(rug_to_dict(rug)))) == rug
    ev = feeds.block0("BUNDLED", rug, [])
    back = evidence_from_dict(json.loads(json.dumps(evidence_to_dict(ev))))
    assert back.early_txs == ev.early_txs
    assert back.pool_owners == ev.pool_owners


def test_every_failure_mode_names_a_test_that_exists():
    """The FMEA sheet promises a test per failure mode; hold it to that."""
    from pathlib import Path
    from cody.risk import FMEA_SHEET
    source = "\n".join(p.read_text() for p in Path(__file__).parent.glob("test_*.py"))
    missing = [f.test for f in FMEA_SHEET if f"def {f.test}(" not in source]
    assert not missing


def test_replay_starts_where_the_live_loop_did(tmp_path):
    """A real run's first step lands a moment after the recorded start time;
    the replay must not run its first scan before anything was recorded."""
    clock = Clock(START)
    tape = tmp_path / "tape.jsonl.gz"
    writer = start_tape(tape, START - 0.7, END, {})  # header written first
    feeds = RecordingFeeds(FakeFeeds(clock), writer, clock)
    NightSession(NightConfig(), feeds, tmp_path / "live", START - 0.7, END,
                 clock=clock, sleep=clock.sleep, echo=lambda _: None).run()
    writer.close()
    replay_night(tape, NightConfig(), tmp_path / "replay", echo=lambda _: None)
    assert (tmp_path / "replay" / "trades.log").read_text() == \
        (tmp_path / "live" / "trades.log").read_text()


def test_replay_defaults_to_the_live_runs_own_settings(tmp_path):
    """Seen on a real tape: the live test run stopped buying 22.5 minutes
    before the end; a replay with the default 30 stopped 7.5 minutes early.
    The tape records the live settings, and a replay uses them by default."""
    cfg = NightConfig(stop_entries_min_before=22.5, min_volume_spike=2.5)
    clock = Clock(START)
    tape = tmp_path / "tape.jsonl.gz"
    from dataclasses import asdict
    writer = start_tape(tape, START, END, asdict(cfg))
    feeds = RecordingFeeds(FakeFeeds(clock), writer, clock)
    NightSession(cfg, feeds, tmp_path / "live", START, END,
                 clock=clock, sleep=clock.sleep, echo=lambda _: None).run()
    writer.close()
    from cody.night.tape import tape_settings
    assert tape_settings(tape).stop_entries_min_before == 22.5
    replay_night(tape, None, tmp_path / "replay", echo=lambda _: None)
    assert (tmp_path / "replay" / "trades.log").read_text() == \
        (tmp_path / "live" / "trades.log").read_text()
