import copy
import datetime as dt

from engine import feeds, gates, learning
from engine.util import iso, now

CLEAN = {"source": "rugcheck+onchain", "fetched_at": "2026-12-01T15:00:00Z", "mint_authority": "",
         "freeze_authority": "", "extensions": [], "lp_status": "locked", "lp_proof": "x", "top10_pct": 0.2,
         "dev_pct": 0.03, "bundled": False, "deployer": "Dep1", "deployer_rugs": 0}


def snap_b(**over):
    s = {"symbol": "Mint1", "mint": "Mint1", "setup": "second_leg", "deployer": "Dep1", "rug": copy.deepcopy(CLEAN),
         "quote": {"fetched_at": iso(now()), "sell_route_ok": True, "roundtrip_impact": 0.02},
         "liquidity_usd": 80000.0, "pair_created_at": iso(now() - dt.timedelta(minutes=40)),
         "prices": {"dexscreener": 1.0, "jupiter": 1.01}, "price": 1.0,
         "regime": {"regime": "RANGING", "above_sma30d": True, "symbol": "SOL/USD"}, "catalysts": []}
    s.update(over)
    return s


def failed(res):
    return {r["gate"] for r in res if not r["passed"]}


def test_clean_token_passes_all(fresh):
    assert failed(gates.lane_b_gates(snap_b())) == set()


def test_unknown_is_fail_never_a_guess(fresh):
    s = snap_b()
    for k in ("mint_authority", "extensions", "lp_status", "top10_pct", "dev_pct", "bundled", "deployer_rugs"):
        s["rug"][k] = None
    f = failed(gates.lane_b_gates(s))
    assert {"mint_authority", "token_extensions", "lp", "top10", "dev_holdings", "bundled", "deployer"} <= f


def test_dangerous_extensions_and_authorities(fresh):
    s = snap_b()
    s["rug"]["extensions"] = ["transferHook"]
    s["rug"]["freeze_authority"] = "SomeAuth"
    assert {"token_extensions", "freeze_authority"} <= failed(gates.lane_b_gates(s))


def test_thresholds(fresh):
    s = snap_b(liquidity_usd=40000.0, pair_created_at=iso(now() - dt.timedelta(minutes=5)))
    s["rug"]["top10_pct"] = 0.31
    s["rug"]["dev_pct"] = 0.11
    s["rug"]["deployer_rugs"] = 2
    s["quote"]["roundtrip_impact"] = 0.031
    assert {"liquidity", "pair_age", "top10", "dev_holdings", "deployer", "sell_quote"} <= failed(gates.lane_b_gates(s))


def test_no_sell_route_means_no_trade(fresh):
    s = snap_b(quote={"fetched_at": iso(now()), "sell_route_ok": False, "roundtrip_impact": None})
    assert "sell_quote" in failed(gates.lane_b_gates(s))


def test_stale_quote_and_disagreeing_sources(fresh):
    s = snap_b(quote={"fetched_at": iso(now() - dt.timedelta(seconds=11)), "sell_route_ok": True,
                      "roundtrip_impact": 0.01}, prices={"dexscreener": 1.0, "jupiter": 1.03})
    assert {"fresh", "agree"} <= failed(gates.lane_b_gates(s))


def test_late_and_top_trending(fresh):
    assert "late" in failed(gates.lane_b_gates(snap_b(first_mention_price=0.7, price=1.0)))
    assert "late" in failed(gates.lane_b_gates(snap_b(top_trending=True)))


def test_regime_free_fall_and_below_sma(fresh):
    assert "regime" in failed(gates.lane_b_gates(snap_b(regime={"regime": "FREE_FALL", "above_sma30d": True})))
    assert "regime" in failed(gates.lane_b_gates(snap_b(regime={"regime": "CALM", "above_sma30d": False})))
    assert "regime" in failed(gates.lane_b_gates(snap_b(regime={"regime": None, "above_sma30d": None})))


def test_calendar_blackout_and_delisting(fresh):
    cat = [{"event": "CPI", "at": iso(now() + dt.timedelta(minutes=10)), "source": "bls"},
           {"event": "DELISTING", "venue": "Binance", "at": iso(now()), "source": "binance notice"}]
    assert {"calendar", "event"} <= failed(gates.lane_b_gates(snap_b(catalysts=cat)))
    far = [{"event": "FOMC", "at": iso(now() + dt.timedelta(minutes=30)), "source": "fed"}]
    assert "calendar" not in failed(gates.lane_b_gates(snap_b(catalysts=far)))


def test_memory_blacklist_and_graveyard(fresh):
    learning.blacklist("deployer", "Dep1", "lost twice", "ENGINE")
    assert "memory" in failed(gates.lane_b_gates(snap_b()))
    learning.graveyard("breakout_retest", "rejected 3 times", "ENGINE")
    s = {"symbol": "DOGE/USD", "setup": "breakout_retest"}
    assert not gates.gate_memory(s)["passed"]


def test_lane_a_fresh_two_bars(fresh):
    bars = [{"t": iso(now() - dt.timedelta(hours=4)), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]
    assert not gates.gate_fresh_a({"bars": bars, "bar_minutes": 60})["passed"]
    bars = [{"t": iso(now() - dt.timedelta(hours=2)), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]
    assert gates.gate_fresh_a({"bars": bars, "bar_minutes": 60})["passed"]


def test_size_gate_one_percent_of_liquidity(fresh):
    assert not gates.gate_size({"liquidity_usd": 10000.0}, "B", 150.0, 1.0)["passed"]
    assert gates.gate_size({"liquidity_usd": 10000.0}, "B", 99.0, 1.0)["passed"]


def test_parse_rug_maps_live_shape(fresh):
    rep = {"mintAuthority": None, "freezeAuthority": None, "tokenProgram": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
           "token_extensions": {"nonTransferable": False, "transferFeeConfig": None, "permanentDelegate": None,
                                "transferHook": None},
           "transferFee": {"pct": 0}, "creator": "Dep1", "creatorBalance": 0, "creatorTokens": None,
           "token": {"supply": 1000}, "graphInsidersDetected": 0, "insiderNetworks": None, "rugged": False,
           "totalMarketLiquidity": 311.1,
           "markets": [{"pubkey": "Pool1", "marketType": "pump_fun", "liquidityA": "LA", "liquidityB": "LB",
                        "lp": {"lpLockedPct": 100}}],
           "topHolders": [{"address": "LA", "owner": "Pool1", "pct": 90.0, "insider": False},
                          {"address": "H1", "owner": "W1", "pct": 1.5, "insider": False}]}
    r = feeds.parse_rug(rep)
    assert r["mint_authority"] == "" and r["freeze_authority"] == "" and r["extensions"] == []
    assert r["lp_status"] == "curve" and abs(r["top10_pct"] - 0.015) < 1e-9 and r["bundled"] is False
    assert feeds.parse_rug(None)["mint_authority"] is None
