# test_fixes.py -- offline tests for the fixes to the article's code.
# run: cd grok_desk && python -m pytest test_fixes.py
import csv, threading, time
import pytest
import desk, facts, guard, ledger
from facts import lp_locked_pct, parse_report

POOL = "PoolOwner111"


@pytest.fixture(autouse=True)
def isolated_ledger(tmp_path, monkeypatch):
    """every test gets its own empty ledger and a fresh feed cache, so nothing leaks between tests"""
    monkeypatch.setattr(ledger, "FILE", str(tmp_path / "ledger.csv"))
    monkeypatch.setattr(desk, "_halt_day", None)
    monkeypatch.setattr(facts, "_gecko", {"at": 0.0, "mints": []})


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


# fix 4: the exit guard runs on its own thread, so a slow scan or Grok call can't delay an exit
class StopDesk(Exception):
    pass


def position(mint="M", entry_liq=50_000):
    return {"mint": mint, "symbol": "T", "entry": 1.0, "entry_liq": entry_liq, "peak": 1.0,
            "opened": time.time(), "half_taken": False, "usd": 20}


def test_guard_keeps_sweeping_while_scan_waits_on_grok(monkeypatch):
    desk.book.clear()
    desk.book["M"] = position()
    sweeps = []
    monkeypatch.setattr(desk.guard, "sweep", lambda book, lock=None: sweeps.append(time.time()))
    monkeypatch.setattr(desk, "GUARD_EVERY_S", 0.02)

    def stuck_scan():                       # one scan stuck on a slow Grok call, then shut down
        time.sleep(0.5)
        raise StopDesk

    monkeypatch.setattr(desk, "scan_once", stuck_scan)
    with pytest.raises(StopDesk):
        desk.main()
    assert len(sweeps) >= 10                # the old loop swept 0 times until the scan finished
    desk.book.clear()


def test_guard_exit_removes_position_and_logs_once(monkeypatch):
    book = {"M": position()}
    logged = []
    monkeypatch.setattr(guard, "check", lambda pos: "stop: -20%")
    monkeypatch.setattr(guard.ledger, "log", lambda *a, **k: logged.append(a))
    guard.sweep(book, threading.Lock())
    assert book == {}
    assert [row[2] for row in logged] == ["EXIT"]


def test_guard_survives_zero_entry_liquidity(monkeypatch):
    m = {"price": 1.0, "liq": 0, "fdv": 0, "vol_1h": 0, "buys_1h": 0, "sells_1h": 0,
         "chg_5m": 0, "age_min": 30}
    monkeypatch.setattr(guard, "market", lambda mint: m)
    assert guard.check(position(entry_liq=0)) is None      # used to raise ZeroDivisionError


def test_ledger_writes_from_many_threads_stay_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "FILE", str(tmp_path / "ledger.csv"))

    def writer(tag):
        for i in range(200):
            ledger.log(f"{tag}{i}", "T", "VETO", "rug_agent", "reason, with a comma", 1.0)

    threads = [threading.Thread(target=writer, args=(t,)) for t in "ABCDEFGH"]
    for t in threads: t.start()
    for t in threads: t.join()
    rows = list(csv.reader(open(ledger.FILE)))
    assert rows[0] == ledger.COLS and sum(r == ledger.COLS for r in rows) == 1
    assert len(rows) == 1 + 8 * 200 and all(len(r) == len(ledger.COLS) for r in rows)


# aggressive settings: Rugcheck flags that repeat our own checks no longer veto; the rest still do
def test_duplicate_danger_flags_ignored_real_ones_still_veto():
    from agents import rug_agent
    c = {"risk_score": 5, "mint_open": False, "freeze_open": False, "lp_locked_pct": 100,
         "insider_nets": 0, "top10_pct": 20, "creator_pct": 0}
    assert rug_agent({**c, "danger": ["Low Liquidity", "Top 10 holders high ownership"]}, {}, []) is None
    assert rug_agent({**c, "danger": ["Low Liquidity", "Creator history of rugged tokens"]}, {}, []) \
        == "danger: Creator history of rugged tokens"


# missing price: a pool without a USD price is ignored instead of crashing the scan
class FakeResp:
    def __init__(self, data): self.data = data
    def raise_for_status(self): pass
    def json(self): return self.data


def pair(price, liq):
    p = {"chainId": "solana", "liquidity": {"usd": liq}, "fdv": 100_000, "volume": {"h1": 1},
         "txns": {"h1": {"buys": 1, "sells": 1}}, "priceChange": {"m5": 0}, "pairCreatedAt": None}
    if price is not None:
        p["priceUsd"] = price
    return p


def test_market_skips_pools_without_usd_price(monkeypatch):
    monkeypatch.setattr(facts.requests, "get", lambda url, **k: FakeResp({"pairs": [pair(None, 99_000), pair("0.5", 20_000)]}))
    assert facts.market("M")["price"] == 0.5               # the bigger pool has no price: skipped
    monkeypatch.setattr(facts.requests, "get", lambda url, **k: FakeResp({"pairs": [pair(None, 99_000)]}))
    assert facts.market("M") is None                       # used to raise KeyError 'priceUsd'


# bigger feed: DexScreener profiles + GeckoTerminal new and trending pools
def gt_pool(mint, reserve, age_min):
    born = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_min * 60))
    return {"attributes": {"reserve_in_usd": str(reserve), "pool_created_at": born},
            "relationships": {"base_token": {"data": {"id": f"solana_{mint}"}}}}


def fake_feeds(gt_fails=False):
    def get(url, **k):
        if "token-profiles" in url:
            return FakeResp([{"chainId": "solana", "tokenAddress": "A"}, {"chainId": "base", "tokenAddress": "X"}])
        if gt_fails:
            raise RuntimeError("geckoterminal down")
        if url.endswith("new_pools"):
            return FakeResp({"data": [gt_pool("CURVE", 1_200, 1),            # pump.fun-size curve: too small
                                      gt_pool("B", 24_000, 1),
                                      gt_pool(next(iter(facts.QUOTES)), 50_000, 1)]})  # SOL itself: never
        return FakeResp({"data": [gt_pool("OLD", 900_000, 400_000),          # years old: past max age
                                  gt_pool("C", 30_000, 900), gt_pool("A", 30_000, 900)]})  # A is a duplicate
    return get


def test_feed_merges_three_sources_and_filters(monkeypatch):
    monkeypatch.setattr(facts.requests, "get", fake_feeds())
    assert facts.new_solana_tokens() == ["A", "B", "C"]


def test_feed_survives_one_source_failing(monkeypatch):
    monkeypatch.setattr(facts.requests, "get", fake_feeds(gt_fails=True))
    assert facts.new_solana_tokens() == ["A"]


# daily loss limit: realized paper P&L for today, from the ledger
def write_rows(rows):
    with open(ledger.FILE, "w", newline="") as f:
        w = csv.writer(f); w.writerow(ledger.COLS); w.writerows(rows)


def test_realized_today_counts_halves_and_skips_yesterday():
    now, yesterday = int(time.time()), int(time.time()) - 86_400
    write_rows([[yesterday, "X", "X", "EXIT", "guard", "stop", 1, -50],   # -$10, but yesterday
                [now, "Y", "Y", "HALF", "", "take_half", 1, 100],          # +$10 on half the ticket
                [now, "Y", "Y", "EXIT", "guard", "trail", 1, -20],         # -$2 on the other half
                [now, "Z", "Z", "BUY", "court", "", 1, ""],                # not realized
                [now, "Z", "Z", "EXIT", "guard", "lp_pull", 1, -90]])      # -$18 on a full ticket
    assert ledger.realized_usd_today(20) == -10.0


def test_daily_limit_stops_new_judging_and_logs_once(monkeypatch):
    desk.seen.clear(); desk.done.clear()
    monkeypatch.setattr(ledger, "realized_usd_today", lambda ticket: -25.0)
    monkeypatch.setattr(desk, "market", lambda mint: {"price": 1.0, "liq": 50_000, "fdv": 200_000, "vol_1h": 1,
                                                      "buys_1h": 100, "sells_1h": 50, "chg_5m": 0, "age_min": 30})
    judged, logged = [], []
    monkeypatch.setattr(desk, "chain", lambda mint: judged.append(mint))
    monkeypatch.setattr(desk.ledger, "log", lambda *a, **k: logged.append(a))
    for _ in range(4):
        desk.judge("MINT")
    assert judged == [] and "MINT" not in desk.done        # watched, not judged, not burned
    assert [row[2] for row in logged] == ["HALT"]          # one HALT row for the day


def test_daily_limit_not_hit_lets_judging_continue(monkeypatch):
    monkeypatch.setattr(ledger, "realized_usd_today", lambda ticket: -19.99)
    assert desk.daily_limit_hit() is False


def test_geckoterminal_polled_at_most_every_two_minutes(monkeypatch):
    calls = []
    real = fake_feeds()
    monkeypatch.setattr(facts.requests, "get", lambda url, **k: calls.append(url) or real(url, **k))
    first = facts.new_solana_tokens()
    second = facts.new_solana_tokens()                     # right after: reuse the last poll
    assert first == second == ["A", "B", "C"]
    assert sum("geckoterminal" in u for u in calls) == 2   # new_pools + trending once, not twice
