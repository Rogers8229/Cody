"""APEX-MICRO: bankroll tiers, gates, executor costs, Monte Carlo, Judge, feeds."""
import inspect
import json
import math
from pathlib import Path

import pytest

from cody.apex import feeds
from cody.apex.agents import (barrier_probability, forensicist, plan_execution,
                              slippage_for_pool)
from cody.apex.bankroll import size_position
from cody.apex.cli import add_parser
from cody.apex.config import ApexConfig, ApexConfigError
from cody.apex.intel import TokenIntel
from cody.apex.judge import PaperPosition, judge_tick
from cody.apex.ledger import Ledger
from cody.apex.pipeline import analyze, decision_matrix, trade_memo

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg():
    return ApexConfig.load(ROOT / "config" / "apex.yaml")


def trend(n=90, step=0.03, wiggle=0.002):
    px, p = [], 1e-4
    for k in range(n):
        p *= math.exp(step + (wiggle if k % 2 else -wiggle))
        px.append(p)
    return px


def clean_intel(**kw) -> TokenIntel:
    d = dict(symbol="CAT", chain="solana", address="Cat111", timestamp="2026-12-06T00:00:00Z",
             price_usd=1e-4, market_cap_usd=400_000, liquidity_usd=120_000,
             volume_5m_usd=30_000, volume_1h_usd=60_000, buys_5m=90, sells_5m=30,
             unique_wallets_15m=150, closes_1m=trend(), volumes_1m=[100.0] * 90,
             honeypot=False, buy_tax=0.0, sell_tax=0.0, mint_frozen=True,
             owner_controls=False, lp_status="burned", lp_locked_pct=1.0,
             top10_holder_pct=0.12, insider_clustering=False, insider_supply_pct=0.0,
             dev_rugged_before=False, external_risk_score=2.0)
    d.update(kw)
    return TokenIntel(**d)


# --- config ----------------------------------------------------------------
def test_shipped_config_matches_prompt(cfg):
    b = cfg.bankroll
    assert b.start_usd == 150
    assert round(b.reserve_pct * 150, 2) == 65.00
    assert [round(t.pct * 150, 2) for t in b.tiers] == [45.00, 25.00, 15.00]
    assert b.min_win_probability == 85 and b.max_rug_risk == 20


def test_unknown_config_key_rejected(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("judge:\n  stop_los_pct: 0.2\n")
    with pytest.raises(ApexConfigError):
        ApexConfig.load(p)


# --- bankroll --------------------------------------------------------------
def test_tiers(cfg):
    b = cfg.bankroll
    assert size_position(96, 4, 150, 150, b).size_usd == 45.00
    assert size_position(90, 10, 150, 150, b).size_usd == 25.00
    assert size_position(80, 10, 150, 150, b).tier is None          # under the 85% floor
    b.min_win_probability = 75
    assert size_position(80, 10, 150, 150, b).size_usd == 15.00


def test_reserve_is_never_spent(cfg):
    s = size_position(96, 4, 150, 100, cfg.bankroll)                # $35 free above $65
    assert s.tier is None and "reserve" in s.reason
    assert size_position(90, 10, 150, 100, cfg.bankroll).size_usd == 25.00


def test_survival_mode(cfg):
    s = size_position(96, 4, 90, 90, cfg.bankroll)
    assert s.mode == "survival" and s.size_usd == 10.00
    assert size_position(90, 10, 90, 90, cfg.bankroll).tier is None  # Tier 1 only


def test_compounding_at_300(cfg):
    assert size_position(96, 4, 299, 299, cfg.bankroll).size_usd == 45.00
    assert size_position(96, 4, 400, 400, cfg.bankroll).size_usd == 120.00


def test_sizing_cannot_martingale():
    params = inspect.signature(size_position).parameters
    assert not any("pnl" in p or "last" in p or "streak" in p for p in params)


# --- forensicist -----------------------------------------------------------
def test_clean_token_passes(cfg):
    r = forensicist(clean_intel(), cfg)
    assert r.triggered and r.metrics["rug_risk"] <= 20


@pytest.mark.parametrize("field,value,needle", [
    ("honeypot", None, "honeypot status unverified"),
    ("honeypot", True, "honeypot"),
    ("sell_tax", 0.12, "sell tax"),
    ("mint_frozen", False, "mint authority live"),
    ("owner_controls", True, "owner can"),
    ("lp_locked_pct", 0.5, "LP unlocked"),
    ("top10_holder_pct", 0.35, "top 10"),
    ("insider_clustering", True, "insider clustering"),
    ("dev_rugged_before", True, "rugged before"),
])
def test_forensic_gates_reject(cfg, field, value, needle):
    r = forensicist(clean_intel(**{field: value}), cfg)
    assert not r.triggered
    assert any(needle in x for x in r.rejects)


def test_short_lp_lock_rejected(cfg):
    r = forensicist(clean_intel(lp_status="locked", lp_lock_days=30), cfg)
    assert any("lock ends" in x for x in r.rejects)


# --- executor --------------------------------------------------------------
def test_slippage_tiers(cfg):
    e = cfg.executor
    assert slippage_for_pool(60_000, e) == 0.05
    assert slippage_for_pool(20_000, e) == 0.10
    assert slippage_for_pool(5_000, e) == 0.15


def test_gas_abort(cfg):
    assert not plan_execution(15, 100_000, cfg.executor).abort       # 3.3% gas
    assert plan_execution(5, 100_000, cfg.executor).abort            # 10% gas
    assert plan_execution(45, 1_500, cfg.executor).abort             # 5.7% impact


def test_twap_split(cfg):
    assert plan_execution(45, 100_000, cfg.executor).twap_slices == 1
    assert plan_execution(45, 3_000, cfg.executor).twap_slices == 2


# --- quant -----------------------------------------------------------------
def test_monte_carlo_deterministic_and_sane(cfg):
    up = barrier_probability(trend(), 0.5, 0.2, cfg.quant)
    assert up == barrier_probability(trend(), 0.5, 0.2, cfg.quant)
    assert up["win_probability"] > 85
    flat = barrier_probability(trend(step=0.0), 0.5, 0.2, cfg.quant)
    assert flat["win_probability"] < 1
    assert barrier_probability(trend(n=10), 0.5, 0.2, cfg.quant) is None


def test_driftless_coin_cannot_reach_85(cfg):
    """With no trend, +50% before -20% is roughly a 35% event at best
    (log-barrier ratio). An 85% floor is only reachable with strong momentum."""
    noisy = []
    p = 1e-4
    for k in range(120):
        p *= math.exp(0.05 if k % 2 else -0.05)
        noisy.append(p)
    cfg.quant.horizon_min = 600
    wp = barrier_probability(noisy, 0.5, 0.2, cfg.quant)["win_probability"]
    assert wp < 45


# --- judge -----------------------------------------------------------------
def pos(entry=1.0, qty=100.0, ts=0.0):
    return PaperPosition("p1", "CAT", "solana", "Cat111", entry, ts, 100.0, qty, qty, entry)


def test_hard_stop(cfg):
    p = pos()
    acts = judge_tick(p, cfg.judge, 0.79, 60)
    assert acts[0].rule == "stop_loss" and p.closed


def test_rug_spike_exit(cfg):
    p = pos()
    assert judge_tick(p, cfg.judge, 1.1, 60, rug_risk=55)[0].rule == "rug_spike"


def test_time_decay(cfg):
    p = pos()
    judge_tick(p, cfg.judge, 1.3, 3600)
    assert not p.closed
    assert judge_tick(p, cfg.judge, 1.3, 4 * 3600 + 1)[0].rule == "time_decay"


def test_take_profit_ladder_and_trailing(cfg):
    p = pos()
    a = judge_tick(p, cfg.judge, 1.5, 60)
    assert [x.rule for x in a] == ["tp1"] and p.remaining_qty == pytest.approx(50)
    a = judge_tick(p, cfg.judge, 3.0, 120)
    assert [x.rule for x in a] == ["tp2"] and p.remaining_qty == pytest.approx(37.5)
    judge_tick(p, cfg.judge, 11.0, 180)
    assert p.tp3_done and not p.closed
    a = judge_tick(p, cfg.judge, 8.7, 240)                           # -21% from peak
    assert a[0].rule == "trailing_stop" and p.closed
    assert p.proceeds_usd == pytest.approx(50 * 1.5 + 12.5 * 3.0 + 37.5 * 8.7)


def test_reached_2x_survives_time_decay(cfg):
    p = pos()
    judge_tick(p, cfg.judge, 2.1, 60)
    judge_tick(p, cfg.judge, 1.9, 5 * 3600)
    assert not p.closed


def test_correlation_exit_once(cfg):
    p = pos()
    a = judge_tick(p, cfg.judge, 1.1, 60, leader_change_5m=-0.06)
    assert a[0].rule == "correlation" and p.remaining_qty == pytest.approx(50)
    assert judge_tick(p, cfg.judge, 1.1, 120, leader_change_5m=-0.08) == []


# --- pipeline --------------------------------------------------------------
def test_clean_momentum_token_buys(cfg):
    d = analyze(clean_intel(), cfg)
    assert d.action == "BUY", d.reasons
    m = decision_matrix(d, cfg)
    for key in ("token_symbol", "chain", "contract_address", "timestamp",
                "bankroll_status", "scores", "forensics", "sentiment", "action",
                "position_size_pct", "entry_price", "slippage_tolerance",
                "exit_strategy", "rationale"):
        assert key in m
    assert m["mode"] == "PAPER"
    assert m["bankroll_status"]["position_size"] in (45.0, 25.0)
    json.dumps(m)
    assert "DECISION: BUY" in trade_memo(d, cfg)


def test_market_cap_band_rejects(cfg):
    assert analyze(clean_intel(market_cap_usd=50_000_000), cfg).action == "REJECT"
    assert analyze(clean_intel(market_cap_usd=10_000), cfg).action == "REJECT"


def test_no_surge_passes(cfg):
    d = analyze(clean_intel(volume_5m_usd=5_000), cfg)
    assert d.action == "PASS"


def test_unverified_data_never_buys(cfg):
    d = analyze(clean_intel(lp_locked_pct=None, top10_holder_pct=None), cfg)
    assert d.action == "REJECT"


# --- feeds parsing (no network) --------------------------------------------
RUGCHECK = {
    "mintAuthority": None, "freezeAuthority": None, "rugged": False,
    "token": {"supply": 1_000_000},
    "token_extensions": {"nonTransferable": False, "transferHook": None,
                         "permanentDelegate": None, "pausableConfig": None,
                         "metadataPointer": {"authority": None, "metadataAddress": "X"}},
    "transferFee": {"pct": 0, "authority": "11111111111111111111111111111111"},
    "markets": [{"lp": {"baseUSD": 30000, "quoteUSD": 30000, "lpLockedPct": 100}}],
    "knownAccounts": {"POOL": {"type": "AMM"}},
    "topHolders": [{"address": "a", "owner": "POOL", "pct": 20.0, "insider": False}]
    + [{"address": f"h{i}", "owner": f"o{i}", "pct": 2.0, "insider": False} for i in range(12)],
    "insiderNetworks": [{"currentHolding": 10_000}],
    "score_normalised": 3, "risks": [{"name": "Mutable metadata", "level": "warn"}],
}


def test_rugcheck_parsing_clean():
    i = TokenIntel("?", "solana", "M", "t", 1.0, 1.0, 1.0)
    feeds.apply_rugcheck(i, json.loads(json.dumps(RUGCHECK)), 0)
    assert i.honeypot is False and i.mint_frozen and i.owner_controls is False
    assert i.lp_locked_pct == 1.0 and i.top10_holder_pct == pytest.approx(0.20)
    assert i.insider_supply_pct == pytest.approx(0.01)


def test_rugcheck_parsing_dangerous():
    rc = json.loads(json.dumps(RUGCHECK))
    rc["freezeAuthority"] = "Auth1"
    rc["mintAuthority"] = "Auth2"
    rc["token_extensions"]["permanentDelegate"] = {"delegate": "Thief"}
    i = TokenIntel("?", "solana", "M", "t", 1.0, 1.0, 1.0)
    feeds.apply_rugcheck(i, rc, 0)
    assert i.honeypot and not i.mint_frozen and i.owner_controls


def test_goplus_parsing():
    gp = {"result": {"0xabc": {
        "is_honeypot": "0", "cannot_sell_all": "0", "buy_tax": "0.01", "sell_tax": "0.02",
        "is_mintable": "0", "transfer_pausable": "0", "slippage_modifiable": "0",
        "hidden_owner": "0", "can_take_back_ownership": "0", "owner_change_balance": "0",
        "lp_holders": [{"address": "0x000000000000000000000000000000000000dEaD",
                        "percent": "0.98", "is_locked": 1}],
        "holders": [{"address": "0xpair", "percent": "0.4", "is_contract": 1}]
        + [{"address": f"0x{i}", "percent": "0.02", "is_contract": 0} for i in range(12)],
        "honeypot_with_same_creator": "0"}}}
    i = TokenIntel("?", "base", "0xABC", "t", 1.0, 1.0, 1.0)
    feeds.apply_goplus(i, gp, 0)
    assert i.honeypot is False and i.sell_tax == 0.02 and i.mint_frozen
    assert i.lp_status == "burned" and i.lp_locked_pct == pytest.approx(0.98)
    assert i.top10_holder_pct == pytest.approx(0.20) and i.dev_rugged_before is False


def test_feed_outage_means_reject(cfg):
    def down(url):
        raise RuntimeError("offline")
    i = feeds.build_intel("solana", "Mint1", fetch=down)
    assert i.data_gaps
    assert analyze(i, cfg).action == "REJECT"


# --- ledger + CLI ----------------------------------------------------------
def test_ledger_round_trip(tmp_path, cfg):
    led = Ledger.load(tmp_path / "l.json", 150)
    p = led.open("CAT", "solana", "M", 1.0, 25.0, 0.5, 0.001, "Tier 2", 8, 90, now=0)
    led.save()
    again = Ledger.load(tmp_path / "l.json", 150)
    assert again.cash == pytest.approx(125.0)
    assert again.positions[0].id == p.id


def test_cli_analyze_snapshot(tmp_path, capsys):
    import argparse
    snap = tmp_path / "s.json"
    snap.write_text(json.dumps(clean_intel().to_dict()))
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["apex", "analyze", "--snapshot", str(snap), "--json-only",
                              "--record", "--ledger", str(tmp_path / "l.json"),
                              "--apex-config", str(ROOT / "config" / "apex.yaml")])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert json.loads(out[:out.rindex("}") + 1])["action"] == "BUY"
    assert Ledger.load(tmp_path / "l.json", 150).open_positions
