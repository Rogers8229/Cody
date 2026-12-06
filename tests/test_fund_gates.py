"""Tests for research/gates.py: every row of Table IV and the trial count N."""
import json
import textwrap

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("scipy")

from research import gates  # noqa: E402


@pytest.fixture
def market(tmp_path):
    rng = np.random.default_rng(7)
    n = 252 * 8
    opens = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, n)))
    idx = pd.date_range("2015-01-01", periods=n, freq="B")
    df = pd.DataFrame({"open": opens, "high": opens * 1.01, "low": opens * 0.99,
                       "close": opens, "volume": 1e6}, index=idx)
    df.index.name = "date"
    path = tmp_path / "BARS.csv"
    df.to_csv(path)
    return path


def write_strategy(tmp_path, sid, body, data):
    path = tmp_path / f"{sid}.py"
    path.write_text(textwrap.dedent(f'''
        import numpy as np
        import pandas as pd
        ID = "{sid}"
        HYPOTHESIS = "test strategy"
        DATA = r"{data}"
        def signal(bars):
        ''') + textwrap.indent(textwrap.dedent(body), "    "))
    return path


def by_name(verdict):
    return {g["gate"]: g for g in verdict["gates"]}


def test_all_seven_gates_are_computed_in_table_order(tmp_path, market):
    s = write_strategy(tmp_path, "T-1", "return pd.Series(1.0, index=bars.index)", market)
    v = gates.run_gates(s, tmp_path / "journal")
    assert [g["gate"] for g in v["gates"]] == [
        "no-look-ahead", "sample-size", "costs", "unseen-data",
        "walk-forward", "significance", "selection-bias"]
    assert v["verdict"] in ("APPROVE", "REJECT")


def test_lookahead_strategy_fails_the_shift_test(tmp_path, market):
    peek = "return np.sign(bars['open'].shift(-2) / bars['open'].shift(-1) - 1).fillna(0)"
    s = write_strategy(tmp_path, "T-2", peek, market)
    v = gates.run_gates(s, tmp_path / "journal")
    assert by_name(v)["no-look-ahead"]["result"] == "FAIL"
    assert v["verdict"] == "REJECT"


def test_causal_strategy_passes_the_shift_test(tmp_path, market):
    mom = "return np.sign(bars['close'].pct_change(20)).fillna(0)"
    s = write_strategy(tmp_path, "T-3", mom, market)
    v = gates.run_gates(s, tmp_path / "journal")
    assert by_name(v)["no-look-ahead"]["result"] == "PASS"


def test_buy_and_hold_fails_sample_size(tmp_path, market):
    s = write_strategy(tmp_path, "T-4", "return pd.Series(1.0, index=bars.index)", market)
    v = gates.run_gates(s, tmp_path / "journal")
    assert by_name(v)["sample-size"]["value"] == 0
    assert by_name(v)["sample-size"]["result"] == "FAIL"


def test_round_trips_count_exits_and_reversals():
    idx = pd.date_range("2024-01-01", periods=8, freq="B")
    s = pd.Series([1, 1, 0, -1, 1, 0, 0, 1], index=idx, dtype=float)
    # exits: 1->0, -1->1 (reversal), 1->0; the final long is still open
    assert gates.round_trips(s) == 3


def test_every_run_counts_as_a_trial(tmp_path, market):
    journal = tmp_path / "journal"
    s = write_strategy(tmp_path, "T-5", "return pd.Series(1.0, index=bars.index)", market)
    v1 = gates.run_gates(s, journal)
    v2 = gates.run_gates(s, journal)
    assert (v1["n_trials_to_date"], v2["n_trials_to_date"]) == (1, 2)
    assert len((journal / "trials.jsonl").read_text().splitlines()) == 2
    saved = json.loads((journal / "T-5.json").read_text())
    assert saved["n_trials_to_date"] == 2
    assert set(saved["hashes"]) == {"data", "strategy"}


def test_more_trials_lower_the_deflated_sharpe(tmp_path, market):
    s = write_strategy(tmp_path, "T-6", "return pd.Series(1.0, index=bars.index)", market)
    journal = tmp_path / "journal"
    journal.mkdir()
    rng = np.random.default_rng(3)
    with (journal / "trials.jsonl").open("w") as f:
        for i in range(500):
            f.write(json.dumps({"id": f"X-{i}", "sr_daily": float(rng.normal(0, 0.03))}) + "\n")
    crowded = gates.run_gates(s, journal)
    alone = gates.run_gates(s, tmp_path / "fresh")
    assert crowded["n_trials_to_date"] == 501
    assert by_name(crowded)["selection-bias"]["value"] < by_name(alone)["selection-bias"]["value"]


def test_gates_never_write_the_registry(tmp_path, market):
    s = write_strategy(tmp_path, "T-7", "return pd.Series(1.0, index=bars.index)", market)
    before = (gates.ROOT / "registry").exists() and sorted(p.name for p in (gates.ROOT / "registry").iterdir())
    gates.run_gates(s, tmp_path / "journal")
    after = (gates.ROOT / "registry").exists() and sorted(p.name for p in (gates.ROOT / "registry").iterdir())
    assert before == after


def test_cli_accepts_a_relative_strategy_path(tmp_path, market, monkeypatch):
    write_strategy(tmp_path, "T-8", "return pd.Series(1.0, index=bars.index)", market)
    monkeypatch.chdir(tmp_path)
    code = gates.main(["T-8.py", "--journal", str(tmp_path / "journal")])
    assert code == 1  # buy and hold fails sample size
    assert (tmp_path / "journal" / "T-8.json").exists()
