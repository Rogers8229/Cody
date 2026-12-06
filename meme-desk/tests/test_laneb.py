import datetime as dt

from conftest import T0

from engine import db, laneb, limits
from engine.util import iso, set_now


class Rec:
    """Recorded Lane B provider: no network."""

    def __init__(self):
        self.calls = []
        self.tokens = []
        self.pair_map = {}
        self.bars = []

    def new_tokens(self):
        return self.tokens

    def pairs(self, mints):
        self.calls.append(("pairs", len(mints)))
        return {m: self.pair_map[m] for m in mints if m in self.pair_map}

    def paid_orders(self, mint):
        return []

    def rug(self, mint):
        return {"source": "rugcheck", "fetched_at": iso(T0), "mint_authority": "", "freeze_authority": "",
                "extensions": [], "lp_status": "locked", "lp_proof": "x", "top10_pct": 0.2, "dev_pct": 0.02,
                "bundled": False, "deployer": "D", "deployer_rugs": 0, "rugged": False}

    def onchain(self, mint):
        return None

    def roundtrip(self, mint, usd, decimals):
        from engine.util import now
        return {"fetched_at": iso(now()), "sell_route_ok": True, "roundtrip_impact": 0.02, "price_usd": 1.0,
                "buy_tokens": usd / 1.0, "quote_ref": "jup:test"}

    def ohlcv(self, pool):
        return self.bars

    def sol_bars(self):
        return []


def tok(m, mint_auth=None):
    return {"mint": m, "symbol": "X", "creator": "C", "decimals": 6, "createAt": iso(T0),
            "mintAuthority": mint_auth, "freezeAuthority": None}


def test_free_prefilter_kills_unrevoked_authority_without_calls(fresh, monkeypatch):
    r = Rec()
    r.tokens = [tok("M1", mint_auth="SomeAuthority"), tok("M2")]
    monkeypatch.setattr(laneb, "DATA", r)
    laneb.poll_launches()
    assert laneb._st("M1")["status"] == "dead" and "mintAuthority" in laneb._st("M1")["death"]
    assert laneb._st("M2")["status"] == "waiting" and not r.calls


def test_batched_prescreen_and_liquidity_floor(fresh, monkeypatch):
    r = Rec()
    r.tokens = [tok(f"M{k}") for k in range(45)]
    for k in range(45):
        r.pair_map[f"M{k}"] = {"pair": f"P{k}", "price_usd": 1.0, "liquidity_usd": 90000.0 if k == 7 else 1000.0,
                               "created_at": iso(T0), "boosted": False, "fetched_at": iso(T0)}
    monkeypatch.setattr(laneb, "DATA", r)
    laneb.poll_launches()
    set_now(T0 + dt.timedelta(minutes=20))
    deep = laneb.prescreen(laneb._due_waiting(60))
    assert deep == ["M7"]
    assert r.calls == [("pairs", 45)]  # one batched call (the live provider splits into 30-token chunks)
    assert db.one("SELECT COUNT(*) n FROM gate_results WHERE gate='liquidity' AND passed=0")["n"] == 44


def test_too_young_is_not_checked(fresh, monkeypatch):
    r = Rec()
    r.tokens = [tok("Y1")]
    monkeypatch.setattr(laneb, "DATA", r)
    laneb.poll_launches()
    assert laneb._due_waiting(10) == []
    set_now(T0 + dt.timedelta(minutes=16))
    assert laneb._due_waiting(10) == ["Y1"]


def test_second_leg_detector():
    bars = [{"t": f"t{k}", "o": 1, "h": 1.0, "l": 0.9, "c": 1.0, "v": 10} for k in range(6)]
    bars += [{"t": "p", "o": 1, "h": 2.0, "l": 1.0, "c": 1.9, "v": 50}]  # first pump +100%
    bars += [{"t": f"r{k}", "o": 1.8, "h": 1.85, "l": 1.72, "c": 1.8, "v": 10} for k in range(12)]  # tight range
    bars += [{"t": "b", "o": 1.8, "h": 1.95, "l": 1.8, "c": 1.92, "v": 40}]  # breakout on 4x volume
    assert laneb.detect_second_leg(bars) == (len(bars) - 1, 1.85)
    bars[-1]["v"] = 15
    assert laneb.detect_second_leg(bars) is None


def test_stage_stays_shadow_without_owner_switch_or_pass(fresh):
    db.set_state("run_mode", "daemon")
    assert laneb.stage() == "shadow"
    db.set_state("strategy_book", {"second_leg": {"status": "PASS"}})
    assert laneb.stage() == "shadow"  # owner has not enabled B.paper_enabled
    from engine.limits import set_limit
    set_limit("B.paper_enabled", 1.0, "OWNER", "test", owner_confirmed=True)
    assert laneb.stage() == "paper"
    db.set_state("run_mode", "tick")
    assert laneb.stage() == "shadow"  # tick mode: software stops can't be trusted


def test_lane_b_book_needs_30_shadow_trades(fresh):
    for k in range(29):
        sid = f"SHT-{k}"
        db.insert("shadow", {"id": sid, "candidate_id": f"C{k}", "lane": "B", "symbol": f"M{k}",
                             "setup": "second_leg", "kind": "SHADOW_TRADE", "entry": 1.0, "stop": 0.9, "t1": 1.2,
                             "t2": 1.35, "qty": 10.0, "quote_ref": "q", "ts": iso(T0), "data": {}})
        db.insert("shadow_marks", {"shadow_id": sid, "price": 1.35, "liquidity": None,
                                   "note": "CLOSED T2 at 1.35 | R=+2.700 | fees_R=0.100 (SHADOW)", "ts": iso(T0)})
    b = laneb.update_book()["second_leg"]
    assert b["status"] == "REJECT" and b["n"] == 29 and "no claims yet" in b["why"][0]
    assert limits.get("B.paper_enabled") == 0.0


def test_smart_money_cluster_needs_two_vetted_first_buys_within_30_min(fresh):
    from engine import smartmoney
    from engine.cli import main
    import json as _j
    for k, addr in enumerate(["9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM", "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU",
                              "So1endDq2YkqhipRh3WViPa8hdiSpxWy6z3Z6tMCpAo"]):
        main(["--as", "TRACKER", "intel", "add", "wallet", "--json", _j.dumps(
            {"address": addr, "label": f"w{k}", "months_history": 14, "closed_positions": 60, "realized_pnl_usd": 900,
             "max_trade_share": 0.2, "beat_sol": True, "category": "trader" if k < 2 else "market_maker",
             "source": "solscan"})])
    assert len(smartmoney.vetted_wallets()) == 2  # the market maker is not admitted
    t0 = int(T0.timestamp())
    moves = {"9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM": [{"signature": "s1", "mint": "TokA", "kind": "first_buy",
                                                             "amount": 5, "ts": t0}],
             "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU": [{"signature": "s2", "mint": "TokA", "kind": "first_buy",
                                                             "amount": 9, "ts": t0 + 600}]}
    smartmoney.poll_wallets(decoder=lambda w: moves.get(w, []))
    cl = smartmoney.clusters()
    assert len(cl) == 1 and cl[0]["mint"] == "TokA" and len(cl[0]["wallets"]) == 2
    assert laneb.ingest_signals() == 1
    st = laneb._st("TokA")
    assert st["signal"]["setup"] == "smart_money_cluster" and st["status"] == "waiting"


def test_caller_scoring_vs_sol_and_muting(fresh):
    from engine import feeds, smartmoney
    from engine.cli import main
    import json as _j
    sol = [{"t": iso(T0 + dt.timedelta(hours=h)), "o": 100, "h": 100, "l": 100, "c": 100 + h * 0.1, "v": 1}
           for h in range(-2, 30)]
    feeds.cache_bars("SOL/USD", sol)
    main(["--as", "PULSE", "intel", "add", "call", "--json", _j.dumps(
        {"caller": "@loud", "token": "TokB", "call_ts": iso(T0), "onchain_price": 1.0, "paid_promo": True,
         "source": "https://x.com/loud/status/1"})])
    set_now(T0 + dt.timedelta(hours=25))
    n = smartmoney.score_calls(price_fn=lambda ms: {"TokB": 0.5})
    assert n == 2  # +1h and +24h are due, +7d is not
    card = smartmoney.caller_scorecard()["@loud"]
    assert card["scored_24h"] == 1 and card["avg_excess_24h_vs_sol"] < 0 and card["counts"] is False
