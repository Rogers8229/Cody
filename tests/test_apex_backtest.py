"""APEX-MICRO backtest: candle exits, replay accounting, calibration, data cache."""
import math
from pathlib import Path

import pytest

from cody.apex import agents
from cody.apex.backtest import (first_touch, calibration, reason_key, run_backtest,
                                variant_config)
from cody.apex.config import ApexConfig
from cody.apex.history import (TokenBars, bars_from_record, collect_geckoterminal,
                               dataset_addresses, gap_fill, load_dataset,
                               load_datasets, save_dataset, synthetic_tokens)
from cody.apex.judge import PaperPosition, judge_bar

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg():
    return ApexConfig.load(ROOT / "config" / "apex.yaml")


def pos(entry=1.0, qty=100.0, peak=None):
    return PaperPosition("p1", "CAT", "solana", "Cat111", entry, 0.0, 100.0, qty, qty,
                         peak if peak is not None else entry)


# --- Monte Carlo -------------------------------------------------------------
def test_numpy_and_pure_python_monte_carlo_agree(cfg, monkeypatch):
    if agents._np is None:
        pytest.skip("numpy not installed")
    closes, p = [], 1e-4
    for k in range(120):
        p *= math.exp(0.004 + (0.03 if k % 3 == 0 else -0.012))
        closes.append(p)
    fast = agents.barrier_probability(closes, 0.5, 0.2, cfg.quant)
    monkeypatch.setattr(agents, "_np", None)
    slow = agents.barrier_probability(closes, 0.5, 0.2, cfg.quant)
    assert fast == slow


# --- judge_bar: a pessimistic path through one candle -------------------------
def test_stop_inside_candle_fills_at_stop_level(cfg):
    p = pos()
    acts = judge_bar(p, cfg.judge, o=0.95, h=0.97, l=0.50, c=0.60, now=60)
    assert acts[0].rule == "stop_loss" and acts[0].price == pytest.approx(0.80)


def test_gap_through_stop_fills_at_open(cfg):
    p = pos()
    acts = judge_bar(p, cfg.judge, o=0.40, h=0.45, l=0.30, c=0.35, now=60)
    assert acts[0].rule == "stop_loss" and acts[0].price == 0.40


def test_stop_and_take_profit_in_one_candle_assumes_stop_first(cfg):
    p = pos()
    acts = judge_bar(p, cfg.judge, o=1.0, h=1.6, l=0.79, c=1.2, now=60)
    assert [a.rule for a in acts] == ["stop_loss"]


def test_take_profit_fills_at_level(cfg):
    p = pos()
    acts = judge_bar(p, cfg.judge, o=1.0, h=1.7, l=0.95, c=1.6, now=60)
    assert acts[0].rule == "tp1" and acts[0].price == pytest.approx(1.5)
    assert p.peak_price == 1.7 and not p.closed


def test_levels_below_the_candle_are_not_ticked(cfg):
    """TP levels below a candle's low were never traded in it. Ticking them
    would fake a collapse and fire the trailing stop."""
    p = pos(peak=3.5)
    p.tp1_done = p.tp2_done = True
    acts = judge_bar(p, cfg.judge, o=3.4, h=3.6, l=3.0, c=3.3, now=60)
    assert acts == [] and not p.closed


def test_trailing_stop_fires_on_the_way_down_to_the_close(cfg):
    p = pos(peak=1.9)
    p.tp1_done = True
    acts = judge_bar(p, cfg.judge, o=1.9, h=2.5, l=1.85, c=1.6, now=60)
    assert acts[-1].rule == "trailing_stop"
    assert acts[-1].price == pytest.approx(2.5 * 0.8)


def test_correlation_exit_checked_at_close(cfg):
    p = pos()
    acts = judge_bar(p, cfg.judge, o=1.0, h=1.05, l=0.98, c=1.02, now=60,
                     leader_change_5m=-0.07)
    assert [a.rule for a in acts] == ["correlation"] and acts[0].price == 1.02


# --- history -------------------------------------------------------------------
def test_gap_fill_adds_flat_bars():
    t0, o, h, l, c, v = gap_fill([[180, 2, 2, 2, 2, 5], [60, 1, 1.5, 0.9, 1.2, 10]])
    assert t0 == 60 and c == [1.2, 1.2, 2.0] and v == [10, 0.0, 5]
    assert o[1] == h[1] == l[1] == 1.2


def test_bars_from_record_supply_and_liquidity():
    tb = bars_from_record({"symbol": "A", "address": "a", "pool": "p",
                           "price_usd_now": 0.002, "fdv_usd_now": 200_000,
                           "reserve_usd_now": 40_000,
                           "bars": [[0, .001, .001, .001, .001, 1],
                                    [60, .002, .002, .002, .002, 1]]})
    assert tb.supply == pytest.approx(1e8)
    assert tb.liquidity(1) == pytest.approx(40_000)
    assert tb.liquidity(0) == pytest.approx(40_000 * math.sqrt(0.5))
    assert tb.volume(1, 5) == 2


def test_synthetic_tokens_carry_forensics():
    toks = synthetic_tokens(days=2, seed=3)
    kinds = {t.source for t in toks}
    assert "synthetic:honeypot" in kinds
    assert all(t.forensics["honeypot"] for t in toks if t.source == "synthetic:honeypot")


# --- replay ----------------------------------------------------------------------
def ramp_token(n_hist=90, n_after=70, spike_from=85):
    """A clean, steadily climbing token with a volume spike, then a 30% drop."""
    closes, p = [], 1e-4
    for k in range(n_hist + n_after):
        p *= math.exp(0.03 + (0.002 if k % 2 else -0.002))
        closes.append(p)
    drop = closes[-1] * 0.7
    closes += [drop] * 4
    vol = [2000.0 if spike_from <= k < spike_from + 10 else 100.0
           for k in range(len(closes))]
    opens = [closes[0]] + closes[:-1]
    highs = [max(a, b) for a, b in zip(opens, closes)]
    lows = [min(a, b) for a, b in zip(opens, closes)]
    return TokenBars(symbol="RAMP", address="Ramp1", pool="pool1", chain="solana",
                     t0=0, o=opens, h=highs, l=lows, c=closes, v=vol, supply=5e8,
                     liq_ref_usd=60_000, price_ref=closes[-1], source="test")


def test_replay_buys_a_clean_ramp_and_rides_the_ladder(cfg):
    tb = ramp_token()
    res = run_backtest([tb], cfg, variant="as-written", cooldown_min=500)
    assert len(res.trades) == 1, res.summary
    t = res.trades[0]
    assert t.tier == "Tier 2" and t.cost_usd == 25.0
    assert t.sells == "tp1 > tp2 > trailing_stop"
    assert t.pnl_usd > 0 and t.tp1_within_horizon
    # bookkeeping: what the trades made is exactly what the bankroll gained
    assert res.end_usd == pytest.approx(150.0 + sum(x.pnl_usd for x in res.trades),
                                        abs=1e-3)       # trade P&L is rounded


def test_replay_entry_waits_for_next_open(cfg):
    tb = ramp_token()
    res = run_backtest([tb], cfg, variant="as-written", cooldown_min=500)
    t = res.trades[0]
    entry_bar = next(i for i, x in enumerate(tb.o)
                     if abs(x * (1 + 0.0) - t.entry_price) / x < 0.01)
    assert entry_bar >= 30            # never before the Quant has 30 candles


def test_replay_never_buys_without_a_surge(cfg):
    tb = ramp_token(spike_from=10_000)                  # no volume spike at all
    res = run_backtest([tb], cfg, variant="no-quant")
    assert res.trades == [] and res.scout_fired == 0


def test_young_token_with_steady_volume_is_not_a_surge():
    from cody.apex.agents import volume_velocity_pct
    from cody.apex.intel import TokenIntel
    i = TokenIntel("A", "solana", "a", "t", 1.0, 1e5, 1e5, volume_5m_usd=500,
                   volume_1h_usd=2000, age_min=20)     # 20 minutes of 100/min
    assert volume_velocity_pct(i) == pytest.approx(0.0)
    i.age_min = None                                     # the old formula: +200%
    assert volume_velocity_pct(i) == pytest.approx(200.0)
    i.age_min = 5
    assert volume_velocity_pct(i) is None


def test_variants(cfg):
    a, b, c = (variant_config(cfg, v) for v in ("as-written", "tier3", "no-quant"))
    assert a.bankroll.min_win_probability == 85 and b.bankroll.min_win_probability == 75
    assert c.bankroll.min_win_probability == 0
    assert c.bankroll.tiers[-1].min_win_probability == 0
    assert a.scout.min_unique_wallets_15m == 0          # no buyer history
    assert cfg.scout.min_unique_wallets_15m == 40       # base config untouched
    with pytest.raises(ValueError):
        variant_config(cfg, "yolo")


def test_reason_keys():
    assert reason_key("win probability 43.2% < floor 85%") == "win probability below floor"
    assert reason_key("honeypot: sells can be blocked") == "honeypot"
    assert reason_key("top 10 hold 41% (> 30%)") == "top 10 hold"
    assert reason_key("insider network holds 18.5% of supply") == "insider network holds"
    assert reason_key("LP lock ends in 30 days (< 1 year)") == "LP lock ends in"
    assert reason_key("Tier 2 needs $25.00 but only $10.00 is free above the "
                      "$65.00 reserve") == "reserve would be breached"
    assert reason_key("Tier 3 at 10% of $150.00") != "reserve would be breached"


# --- calibration -----------------------------------------------------------------
def test_first_touch():
    c = [1.0, 1.1, 1.6, 0.5]
    assert first_touch(c, 0, 60, 0.5, 0.2) == 1
    assert first_touch([1.0, 0.9, 0.79, 2.0], 0, 60, 0.5, 0.2) == -1
    assert first_touch([1.0, 1.1, 1.2], 0, 60, 0.5, 0.2) == 0
    assert first_touch([1.0, 1.1, 1.6], 0, 1, 0.5, 0.2) == 0   # outside the horizon


def test_calibration_report_shape(cfg):
    res = calibration([ramp_token()], cfg, every=5)
    assert res["all"]["n"] > 0
    assert sum(b["n"] for b in res["all"]["buckets"]) == res["all"]["n"]


# --- collector cache ---------------------------------------------------------------
def _pool(addr, symbol, created_ts, base, price=0.001, fdv=500_000, reserve=50_000):
    from datetime import datetime, timezone
    return {"attributes": {"address": addr, "name": f"{symbol} / SOL",
                           "pool_created_at": datetime.fromtimestamp(
                               created_ts, timezone.utc).isoformat(),
                           "base_token_price_usd": str(price), "fdv_usd": str(fdv),
                           "reserve_in_usd": str(reserve)},
            "relationships": {"base_token": {"data": {"id": f"solana_{base}"}},
                              "dex": {"data": {"id": "pumpswap"}}}}


def test_collector_resumes_from_cache(tmp_path, monkeypatch):
    import time as _time
    now = int(_time.time())
    calls: list[str] = []

    def fetch(url):
        calls.append(url)
        if "/ohlcv/minute" in url:
            before = int(url.split("before_timestamp=")[1])
            rows = [[t, 1.0, 1.0, 1.0, 1.0, 5.0]
                    for t in range(before - 60, max(before - 60 * 300, now - 5 * 3600), -60)]
            return {"data": {"attributes": {"ohlcv_list": rows}}}
        if "/tokens/" in url:
            return {"data": [_pool("WIFPOOL", "$WIF", now - 900 * 86400, "WIF")]}
        if "/networks/solana/pools?page=1" in url:
            return {"data": [_pool("P1", "AAA", now - 5 * 3600, "TokA"),
                             _pool("P0", "OLD", now - 900 * 3600, "TokOld")]}
        return {"data": []}

    out = tmp_path / "d.json.gz"
    collect_geckoterminal(out, interval_s=0, fetch=fetch, log=lambda m: None)
    first = len(calls)
    assert first > 0
    tokens, leader, meta = load_dataset(out)
    assert [t.symbol for t in tokens] == ["AAA"]       # the 900h-old pool is filtered
    assert leader is not None and meta["pools"] == 1
    collect_geckoterminal(out, interval_s=0, fetch=fetch, log=lambda m: None)
    assert len(calls) == first                         # everything came from cache
    collect_geckoterminal(out, interval_s=0, fetch=fetch, log=lambda m: None, fresh=True)
    assert len(calls) > first


def _fake_market(now):
    calls: list[str] = []

    def fetch(url):
        calls.append(url)
        if "/ohlcv/minute" in url:
            before = int(url.split("before_timestamp=")[1])
            rows = [[t, 1.0, 1.0, 1.0, 1.0, 5.0]
                    for t in range(before - 60, max(before - 60 * 300, now - 5 * 3600), -60)]
            return {"data": {"attributes": {"ohlcv_list": rows}}}
        if "/tokens/" in url:
            return {"data": [_pool("WIFPOOL", "$WIF", now - 900 * 86400, "WIF")]}
        if "/networks/solana/pools?page=1" in url:
            return {"data": [_pool("P1", "AAA", now - 5 * 3600, "TokA"),
                             _pool("P2", "BBB", now - 6 * 3600, "TokB")]}
        return {"data": []}
    return fetch, calls


def test_collector_can_skip_tokens_from_an_earlier_sample(tmp_path):
    import time as _time
    fetch, _ = _fake_market(int(_time.time()))
    first = tmp_path / "one.json.gz"
    collect_geckoterminal(first, interval_s=0, fetch=fetch, log=lambda m: None,
                          max_pools=1)
    assert dataset_addresses(first) == {"TokA"}
    second = tmp_path / "two.json.gz"
    collect_geckoterminal(second, interval_s=0, fetch=fetch, log=lambda m: None,
                          max_pools=1, exclude=dataset_addresses(first))
    assert dataset_addresses(second) == {"TokB"}


def test_load_datasets_pools_and_dedupes(tmp_path):
    def rec(addr, t0):
        return {"symbol": addr, "address": addr, "pool": addr, "price_usd_now": 1.0,
                "fdv_usd_now": 1e5, "reserve_usd_now": 1e4,
                "bars": [[t0 + 60 * k, 1, 1, 1, 1, 1] for k in range(10)]}
    lead_a = {**rec("WIF", 0), "bars": [[60 * k, 2, 2, 2, 2, 1] for k in range(10)]}
    lead_b = {**rec("WIF", 0), "bars": [[60 * k, 2, 2, 2, 2, 1] for k in range(5, 20)]}
    save_dataset(tmp_path / "a.json.gz", {"meta": {"collected_at": "A"},
                                          "tokens": [rec("X", 0), rec("Y", 0)],
                                          "leader": lead_a})
    save_dataset(tmp_path / "b.json.gz", {"meta": {"collected_at": "B"},
                                          "tokens": [rec("Y", 600), rec("Z", 0)],
                                          "leader": lead_b})
    tokens, leader, metas = load_datasets([tmp_path / "a.json.gz", tmp_path / "b.json.gz"])
    assert [t.symbol for t in tokens] == ["X", "Y", "Z"]
    assert tokens[1].t0 == 0                            # first file wins
    assert len(leader) == 20 and [m["collected_at"] for m in metas] == ["A", "B"]
