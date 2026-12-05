"""Six-repo desk: routing, labelling, approval gate, record, daily line."""
from datetime import datetime, timedelta, timezone

import pytest

from cody.desk import stages
from cody.desk.config import DeskConfig, DeskConfigError
from cody.desk.data import synthetic_market
from cody.desk.manager import WORKFLOW, DeskManager
from cody.desk.record import DeskRecord, TradeIdea
from cody.desk.repos import REPOS, probe

EMPTY_ENV: dict = {}


def make_mgr(tmp_path, **overrides) -> DeskManager:
    cfg = DeskConfig()
    cfg.record_path = str(tmp_path / "desk_record.json")
    cfg.data.use_ccxt = False
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return DeskManager(cfg, env=EMPTY_ENV)


IDEA = TradeIdea("BTC/USDT", "binance", "trend continuation", "long", ["note A"])


def test_six_repos_one_job_each():
    assert len(REPOS) == 6
    assert len({r.stage for r in REPOS}) == 6
    assert {r.stage for r in REPOS} == set(WORKFLOW)


def test_probe_reports_missing_keys_by_name_only():
    tradingagents = next(r for r in REPOS if r.key == "tradingagents")
    st = probe(tradingagents, EMPTY_ENV)
    assert not st.can_run
    assert any("OPENAI_API_KEY" in m for m in st.missing)
    st2 = probe(tradingagents, {"ANTHROPIC_API_KEY": "x"})
    assert not any("API_KEY" in m for m in st2.missing)


def test_idea_recorded_once_and_sources_merged(tmp_path):
    rec = DeskRecord(tmp_path / "r.json")
    a = rec.add_idea(IDEA)
    b = rec.add_idea(TradeIdea("BTC/USDT", "binance", "Trend Continuation ",
                               "long", ["note B"]))
    assert a == b and len(rec.data["ideas"]) == 1
    assert rec.data["ideas"][a]["idea"]["sources"] == ["note A", "note B"]


def test_full_run_labels_stand_ins_and_waits_for_approval(tmp_path):
    mgr = make_mgr(tmp_path)
    iid = mgr.run(IDEA, approve=False)
    st = mgr.record.data["ideas"][iid]["stages"]
    assert list(st) == list(WORKFLOW)
    for name in WORKFLOW[:-1]:
        assert st[name]["status"] == "stand_in"
        assert st[name]["source"] == stages.STAND_IN
        assert st[name]["mode"] == "simulation" and st[name]["test"] is True
        assert st[name]["missing"], "a stand-in must say what is missing"
    assert st["execution"]["status"] == "waiting"
    assert any("--approve " + iid in m for m in st["execution"]["missing"])
    assert mgr.record.data["executions"] == []


def test_second_opinion_receives_debate_output(tmp_path):
    mgr = make_mgr(tmp_path)
    iid = mgr.run(IDEA)
    views = mgr.record.stage(iid, "second_opinion")
    assert views["inputs"]["debate_lean"] == \
        mgr.record.stage(iid, "debate")["outputs"]["lean"]
    assert "disagreement" in views["outputs"]


def test_approval_routes_to_paper_execution_only(tmp_path):
    mgr = make_mgr(tmp_path)
    iid = mgr.run(IDEA, approve=True)
    ex = mgr.record.data["executions"]
    assert len(ex) == 1 and ex[0]["mode"] == "paper"
    assert ex[0]["idea_id"] == iid
    assert ex[0]["order"]["notional_usd"] <= mgr.cfg.execution.max_notional_usd


def test_stand_ins_disabled_means_waiting(tmp_path):
    mgr = make_mgr(tmp_path, allow_stand_ins=False)
    iid = mgr.run(IDEA)
    st = mgr.record.data["ideas"][iid]["stages"]
    assert all(st[n]["status"] == "waiting" for n in WORKFLOW)
    assert mgr.record.data["ideas"][iid]["review"]["decision"] == "needs_data"


def test_replay_fills_next_open_and_differs_from_backtest():
    md = synthetic_market("binance", "ETH/USDT", 365, 3)
    bt = stages.vector_backtest(md, 20, 50, 10)
    rp = stages.event_replay(md, 20, 50, 10, 5)
    assert bt.trades > 0 and rp.trades > 0
    assert bt.total_return != rp.total_return
    # every replay fill is at a bar open, never the close the signal saw
    opens = {b.ts.isoformat(): b.open for b in md.bars}
    for f in rp.fills:
        assert f["price"] == pytest.approx(opens[f["ts"]], rel=1e-3)


def test_daily_line_states_period_and_mode(tmp_path):
    mgr = make_mgr(tmp_path)
    mgr.run(IDEA, approve=True)
    now = datetime.now(timezone.utc) + timedelta(minutes=1)
    line = mgr.daily_line(hours=24, now=now)
    assert line.startswith("P&L ") and "UTC" in line
    assert "SIMULATION" in line and "1 fill(s)" in line
    rep = mgr.record.data["daily_reports"][-1]
    assert rep["components"]["executions"][0]["mode"] == "paper"
    assert rep["components"]["tests"], "test results attached to the line"


def test_config_rejects_unknown_keys(tmp_path):
    p = tmp_path / "desk.yaml"
    p.write_text("strategy:\n  fast: 5\n  slow: 30\n  leverage: 10\n")
    with pytest.raises(DeskConfigError):
        DeskConfig.load(p)


def test_shipped_desk_config_loads():
    cfg = DeskConfig.load("config/desk.yaml")
    assert cfg.sample_idea.symbol == "BTC/USDT"
