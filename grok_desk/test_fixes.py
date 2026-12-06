# test_fixes.py -- offline tests for the three fixes to the article's code.
# run: cd grok_desk && python -m pytest test_fixes.py
import desk
from facts import lp_locked_pct, parse_report

POOL = "PoolOwner111"


def report(markets, holders, known=None):
    return {"token": {"supply": 1000, "mintAuthority": None, "freezeAuthority": None},
            "tokenMeta": {"symbol": "T"}, "score_normalised": 1, "risks": [],
            "markets": markets, "topHolders": holders, "knownAccounts": known or {},
            "insiderNetworks": [], "creatorBalance": 0}


def mk(pct, usd, pubkey=POOL):
    return {"pubkey": pubkey, "lp": {"lpLockedPct": pct, "baseUSD": usd / 2, "quoteUSD": usd / 2}}


# fix 1: LP lock comes from markets[].lp, weighted by pool size
def test_lp_locked_read_from_markets():
    assert parse_report(report([mk(100, 50_000)], []))["lp_locked_pct"] == 100


def test_lp_locked_weighted_by_pool_size():
    assert lp_locked_pct([mk(100, 99_000), mk(0, 1_000)]) == 99.0      # dust pool barely counts
    assert lp_locked_pct([mk(100, 1_000), mk(0, 99_000)]) == 1.0       # big unlocked pool dominates


def test_lp_locked_missing_stays_none():
    assert parse_report(report([], []))["lp_locked_pct"] is None


# fix 2: the pool is not a holder
def test_pool_excluded_from_top10():
    holders = [{"owner": POOL, "address": "a1", "pct": 70},
               {"owner": "whale", "address": "a2", "pct": 10}]
    assert parse_report(report([mk(100, 50_000)], holders))["top10_pct"] == 10


def test_known_amm_excluded_from_top10():
    holders = [{"owner": "OtherAMM", "address": "a1", "pct": 40},
               {"owner": "whale", "address": "a2", "pct": 5}]
    known = {"OtherAMM": {"type": "AMM"}}
    assert parse_report(report([mk(100, 50_000)], holders, known))["top10_pct"] == 5


# fix 3: a coin that is too young is watched again, not vetoed forever
def test_young_coin_is_rejudged_later(monkeypatch):
    desk.seen.clear(); desk.done.clear(); desk.book.clear()
    age = {"v": 5}
    snap = lambda: {"price": 1.0, "liq": 50_000, "fdv": 200_000, "vol_1h": 10_000,
                    "buys_1h": 200, "sells_1h": 100, "chg_5m": 0, "age_min": age["v"]}
    monkeypatch.setattr(desk, "market", lambda mint: snap())
    judged = []
    monkeypatch.setattr(desk, "chain", lambda mint: judged.append(mint) or {"symbol": "T"})
    monkeypatch.setattr(desk, "run_rules", lambda c, m, h: {"rug_agent": "stop here"})
    monkeypatch.setattr(desk.ledger, "log", lambda *a, **k: None)

    for _ in range(5):
        desk.judge("MINT")
    assert judged == [] and "MINT" not in desk.done          # young: still waiting

    age["v"] = 25
    desk.judge("MINT")
    assert judged == ["MINT"] and "MINT" in desk.done        # old enough: judged once
