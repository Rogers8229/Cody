import datetime as dt
import random
import re

from engine import regime, reports, signals
from engine.util import UTC, iso


def test_scribe_number_check(fresh):
    rep = reports.morning()
    ok = reports.check_numbers(rep["text"], rep)
    assert ok["ok"], ok
    bad = reports.check_numbers("Desk made $1,234 this week (+12.5%).", rep)
    assert not bad["ok"] and "$1,234" in bad["unsupported_numbers"]


def test_telegram_line_format(fresh):
    line = reports.telegram_line()
    pat = (r"^\d{4}-\d{2}-\d{2} \| PAPER \| v\d+\.\d+\.\d+ \S+ \| regime A \S+ B \S+ \| A [+-]\$\d+\.\d{2} "
           r"\([+-]\d+\.\d{2}%\) \| B [+-]\$\d+\.\d{2} \([+-]\d+\.\d{2}%\) \| trades \d+ win \d+/\d+ \| seen \d+ "
           r"gated \d+ late \d+ vetoed \d+ \| courts \d+ \| Bot runs \d+/\d+ \| risk left \$\d+\.\d{2} \| (OK|HALTED)")
    assert re.match(pat, line), line


def _bars(n, seed=1):
    r = random.Random(seed)
    t0 = dt.datetime(2025, 1, 1, tzinfo=UTC)
    out, c = [], 1.0
    for k in range(n):
        c *= 1 + r.gauss(0, 0.01)
        out.append({"t": iso(t0 + dt.timedelta(hours=k)), "o": c, "h": c * 1.005, "l": c * 0.995, "c": c,
                    "v": 1000 * (1 + r.random())})
    return out


def test_signals_never_read_future_bars():
    b = _bars(400)
    for i in range(150, 399):
        for name, fn in signals.SIGNAL_FN.items():
            a = fn(b, i, signals.SETUPS[name].default)
            fut = [dict(x) for x in b]
            for k in range(i + 1, len(fut)):
                fut[k]["c"] *= 3
                fut[k]["h"] *= 3
                fut[k]["v"] *= 9
            assert fn(fut, i, signals.SETUPS[name].default) == a


def test_regime_needs_three_bars_to_confirm():
    raw = ["CALM", "CALM", "CALM", "NERVOUS", "NERVOUS", "CALM", "NERVOUS", "NERVOUS", "NERVOUS"]
    conf = regime.confirmed_labels(raw)
    assert conf[2] == "CALM" and conf[4] == "CALM" and conf[7] == "CALM" and conf[8] == "NERVOUS"


def test_regime_warmup_returns_none():
    b = _bars(100)
    assert regime.classify([x["t"] for x in b], [x["c"] for x in b])["regime"] is None


def test_retest_rule_entry_on_later_bar_only():
    L = 1.0
    bars = [{"t": "t0", "o": 1, "h": 1.06, "l": 0.99, "c": 1.05, "v": 5},   # signal bar i=0
            {"t": "t1", "o": 1.05, "h": 1.05, "l": 1.0005, "c": 1.01, "v": 2}]  # retest that holds
    st, r, stop = signals.find_retest(bars, 0, L)
    assert st == "retest" and r == 1 and stop < L
    tr = signals.simulate_trade(bars + [{"t": "t2", "o": 1.01, "h": 1.02, "l": 1.0, "c": 1.01, "v": 1}], r, L, stop,
                                signals.Costs(0.0025, 0.0016))
    assert tr["entry_idx"] > r  # filled on a later bar, never the signal or retest bar
    fail = [{"t": "t1", "o": 1.05, "h": 1.05, "l": 0.98, "c": 0.99, "v": 1}]
    assert signals.find_retest(bars[:1] + fail, 0, L)[0] == "failed"


def test_walk_forward_uses_training_window(tmp_path):
    import json
    from engine import evidence
    for s, seed in (("DOGE/USD", 3), ("BTC/USD", 4), ("SOL/USD", 5)):
        (tmp_path / f"{s.replace('/', '_')}.json").write_text(json.dumps(_bars(24 * 300, seed)))
    chosen = []
    orig = evidence.pf

    def spy(rs):
        chosen.append(len(rs))
        return orig(rs)
    evidence.pf = spy
    try:
        res = evidence.run(str(tmp_path), ["DOGE/USD"], {"DOGE/USD": 0.0016})
    finally:
        evidence.pf = orig
    assert res["windows"] >= 1 and chosen  # train-window PFs were computed to pick params
    assert all(r["status"] in ("PASS", "REJECT") for r in res["results"])
    assert all("why" in r for r in res["results"])


def test_to_hours_aggregates_only_complete_buckets():
    from engine.evidence import to_hours
    b = _bars(26)  # starts 00:00 -> 6 complete 4h bars (00..20), the last 2 hours are a partial bucket
    agg = to_hours(b, 4)
    assert len(agg) == 6 and agg[0]["t"].endswith("T00:00:00Z") and agg[1]["t"].endswith("T04:00:00Z")
    assert agg[0]["o"] == b[0]["o"] and agg[0]["c"] == b[3]["c"]
    assert agg[0]["h"] == max(x["h"] for x in b[:4]) and agg[0]["v"] == sum(x["v"] for x in b[:4])


def test_setup_keys_roundtrip():
    from engine import pipeline
    assert pipeline.setup_key("breakout_retest", 4) == "breakout_retest_4h"
    assert pipeline.split_key("breakout_retest_4h") == ("breakout_retest", 4)
    assert pipeline.split_key("momentum") == ("momentum", 1)


def test_maker_entry_fee_is_cheaper_than_taker():
    bars = [{"t": "t0", "o": 1, "h": 1.06, "l": 0.99, "c": 1.05, "v": 5},
            {"t": "t1", "o": 1.05, "h": 1.05, "l": 1.0005, "c": 1.01, "v": 2},
            {"t": "t2", "o": 1.01, "h": 1.02, "l": 1.0, "c": 1.01, "v": 1}]
    st, r, stop = signals.find_retest(bars, 0, 1.0)
    taker = signals.simulate_trade(bars, r, 1.0, stop, signals.Costs(0.0025, 0.0016))
    maker = signals.simulate_trade(bars, r, 1.0, stop, signals.Costs(0.0025, 0.0016, fee_entry=0.0015))
    assert maker["r"] > taker["r"]
