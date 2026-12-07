"""A whole night on a scripted market: find, check, buy, take profit, trail,
skip the bundled launch, sell everything at the wake-up time, write the
morning report, and pick the night back up after a restart."""
import json
from datetime import datetime, timezone

import pytest

from cody.config import NightConfig
from cody.night.http import FeedError
from cody.night.models import Block0Evidence, EarlyTx, Holder, MarketView, RugReport
from cody.night.session import NightSession
from cody.night.watch import WatchEntry, first_look

START = datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc).timestamp()
END = START + 4 * 3600
SUPPLY = 10**15


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(dt, 0.0)


def path_good(t):
    """Rises 2.6x over the first hour, then bleeds back."""
    m = (t - START) / 60.0
    if m <= 60:
        return 1.0 + 1.6 * m / 60.0
    return max(0.5, 2.6 - 0.02 * (m - 60))


class FakeFeeds:
    def __init__(self, clock, fail_rug=False):
        self.clock = clock
        self.fail_rug = fail_rug
        self.block0_calls = []
        self.coins = {
            "GOOD": dict(path=path_good, liq=40_000.0, bundled=False),
            "BUNDLED": dict(path=lambda t: 1.0 + (t - START) / 7200, liq=40_000.0,
                            bundled=True),
            "THIN": dict(path=lambda t: 1.0 + (t - START) / 7200, liq=3_000.0,
                         bundled=False),
            "NEWBORN": dict(path=lambda t: 1.0 + (t - START) / 7200, liq=40_000.0,
                            bundled=False, created=START + 3 * 3600),
        }

    def discover(self, now):
        return [WatchEntry(m, now, "fake", f"POOL-{m}", c["liq"],
                           c.get("created", START - 3 * 3600))
                for m, c in self.coins.items()]

    def tracked_buys(self, wallets, now):
        return []

    def _mv(self, mint, now):
        c = self.coins[mint]
        p, p5 = c["path"](now), c["path"](now - 300)
        return MarketView(
            mint=mint, symbol=mint, name=mint, dex="pumpswap",
            pair_address=f"POOL-{mint}", price_usd=p * 1e-5,
            liquidity_usd=c["liq"], market_cap_usd=46_000.0 * p,
            volume_m5=6_000.0, volume_h1=40_000.0,
            buys_m5=70 if p >= p5 else 30, sells_m5=30 if p >= p5 else 70,
            buys_h1=400, sells_h1=300, change_m5=p / p5 - 1.0, change_h1=0.3,
            pair_created_ts=c.get("created", START - 3 * 3600), ts=now)

    def markets(self, mints, now):
        return {m: self._mv(m, now) for m in mints
                if m in self.coins and now >= self.coins[m].get("created", 0)}

    def minute_candles(self, pool):
        from cody.night.desk import last_settled_minute
        last = last_settled_minute(self.clock(), 90.0)
        return [(last - 60 * i, 100.0) for i in range(1, 31)] + [(last, 400.0)]

    def rug_report(self, mint):
        if self.fail_rug:
            raise FeedError("api.rugcheck.xyz: HTTP 502")
        c = self.coins[mint]
        return RugReport(
            mint=mint, creator=f"DEV-{mint}", creator_pct=0.01,
            mint_authority=None, freeze_authority=None, supply_raw=SUPPLY,
            decimals=6, top_holders=tuple(Holder(f"H{i}", 0.02) for i in range(10)),
            pool_owners=frozenset({"CURVE"}), risks=(), total_holders=900,
            liquidity_usd=c["liq"], insiders_detected=0, rugged=False,
            transfer_fee_pct=0.0, dangerous_extensions=(), creator_tokens=())

    def block0(self, mint, rug, pools):
        self.block0_calls.append(mint)
        dev = f"DEV-{mint}"
        txs = [EarlyTx("c", 10, dev, (dev, mint), True, False,
                       {"CURVE": SUPPLY - SUPPLY // 100, dev: SUPPLY // 100})]
        if self.coins[mint]["bundled"]:
            txs.append(EarlyTx("b", 11, "B0", ("B0", "B1", "B2", "B3"), False, False,
                               {f"B{i}": SUPPLY // 25 for i in range(4)}))
        ev = Block0Evidence(mint=mint, creator=dev, creation_slot=10,
                            supply_raw=SUPPLY, pool_owners={"CURVE"}, early_txs=txs)
        ev.holdings_pct = {dev: 0.01}
        ev.smallest_listed_pct = 0.02
        return ev

    def health(self):
        return {"api_calls": 0, "api_failures": 0}


def night(tmp_path, cfg=None, clock=None, feeds=None, end=END):
    clock = clock or Clock(START)
    feeds = feeds or FakeFeeds(clock)
    lines = []
    s = NightSession(cfg or NightConfig(), feeds, tmp_path, START, end,
                     clock=clock, sleep=clock.sleep, echo=lines.append)
    return s, clock, feeds, lines


def test_a_whole_night(tmp_path):
    s, clock, feeds, lines = night(tmp_path)
    result = s.run()

    assert result["finished"] and result["errors"] == 0
    trades = (tmp_path / "trades.log").read_text().splitlines()
    buys = [t for t in trades if "  BUY " in t]
    sells = [t for t in trades if "  SELL" in t]
    assert [b.split()[2] for b in buys] == ["GOOD", "NEWBORN"]
    assert "paranoid half cap" in buys[0]  # Dec 7: inside the two-week window
    newborn_buy = next(t for t in s.book.trades
                       if t.side == "BUY" and t.mint == "NEWBORN")
    assert newborn_buy.ts >= START + 3 * 3600 + 10 * 60  # not in its first blocks
    assert any("take profit" in t for t in sells)
    assert any("trailing stop" in t for t in sells)
    assert result["end_balance"] > result["start_balance"]
    assert not s.book.positions

    decisions = [json.loads(x) for x in
                 (tmp_path / "decisions.jsonl").read_text().splitlines()]
    skips = {d["symbol"]: d["line"] for d in decisions if d["action"] == "SKIP"}
    assert "Bear veto (final) - BLOCK0 CHECK" in skips["BUNDLED"]
    assert "Bear veto (final) - LIQUIDITY" in skips["THIN"]
    assert "THIN" not in feeds.block0_calls  # vetoed before the chain reads

    report = (tmp_path / "report.txt").read_text()
    assert "Balance:      $50.00 ->" in report
    assert "passed on 2 coins" in report
    # THIN is looked at again every 30 minutes in case its pool grows
    assert "Why the Bear said no (checks): LIQUIDITY x7, BLOCK0 CHECK x1" in report
    assert (tmp_path / "report.html").exists()


def test_never_buys_a_coin_in_its_first_minutes(tmp_path):
    s, clock, feeds, _ = night(tmp_path)
    clock.t = START + 3 * 3600 + 120  # NEWBORN is two minutes old
    mv = feeds._mv("NEWBORN", clock.t)
    assert first_look(mv, NightConfig(), clock.t).startswith("too new")


def test_rugcheck_down_means_no_buys(tmp_path):
    clock = Clock(START)
    s, clock, feeds, _ = night(tmp_path, clock=clock,
                               feeds=FakeFeeds(clock, fail_rug=True))
    result = s.run()
    assert result["buys"] == 0
    assert s.veto_layers["CONTRACT"] >= 1
    assert s.stats["unverified"] >= 1


def test_no_new_buys_close_to_wake_up(tmp_path):
    cfg = NightConfig(stop_entries_min_before=30)
    s, clock, _, _ = night(tmp_path, cfg=cfg, end=START + 20 * 60)
    assert s.run()["buys"] == 0


def test_night_picks_back_up_after_a_restart(tmp_path):
    s, clock, feeds, _ = night(tmp_path)
    s.scan(clock())
    assert s.pending and not s.book.positions  # decided, not filled yet
    clock.t += 20
    s.manage(clock())  # the next price check fills it
    assert s.book.positions and not s.pending
    s.save()
    cash, held = s.book.cash, set(s.book.positions)

    again, _, _, lines = night(tmp_path, clock=clock, feeds=feeds)
    assert again.resumed
    assert again.book.cash == pytest.approx(cash)
    assert set(again.book.positions) == held
    again.run()
    assert any("picking the night back up" in x for x in lines)
    assert not again.book.positions


def test_drawdown_stops_new_buys_for_the_night(tmp_path):
    cfg = NightConfig(max_night_drawdown_pct=0.05)
    s, clock, feeds, _ = night(tmp_path, cfg=cfg)
    feeds.coins["GOOD"]["path"] = (
        lambda t: 1.0 + (t - START) / 7200 if t < START + 600 else 0.5)
    s.run()
    assert s.halt_reason and "no new buys tonight" in s.halt_reason
    assert s.stats["buys"] == 1


def test_losing_streak_pauses_buying(tmp_path):
    s, clock, _, _ = night(tmp_path)
    from cody.night.models import TradeRecord
    for i in range(3):
        sell = TradeRecord(START, "SELL", f"L{i}", "L", 1, 0.8, 8, 0, "stop",
                           -2.0, -0.2, True)
        s.book.trades += [TradeRecord(START, "BUY", f"L{i}", "L", 1, 1, 10, 0, "x"),
                          sell]  # what PaperBook.sell records
        s._record_trade(sell, START)
    assert s.paused_until == pytest.approx(START + 30 * 60)
    assert s.entries_blocked(START + 60) == "paused after a losing streak"


def test_orders_fill_at_the_next_price_check_not_the_decision_price(tmp_path):
    s, clock, feeds, _ = night(tmp_path)
    s.scan(clock())
    decided = s.pending["GOOD"][1]
    clock.t += 20
    s.manage(clock())
    fill = s.book.trades[0]
    assert fill.ts == clock()
    assert fill.price > decided  # the price moved on, plus slippage


def test_order_cancelled_when_the_price_runs_away_first(tmp_path):
    s, clock, feeds, lines = night(tmp_path)
    s.scan(clock())
    feeds.coins["GOOD"]["path"] = lambda t: 1.5  # +50% before the fill
    clock.t += 20
    s.manage(clock())
    assert not s.book.positions
    assert s.stats["cancelled"] == 1
    assert any("cancelled: price ran +" in x for x in lines)


def test_a_full_watchlist_still_lets_new_coins_in():
    """Seen live: once the list hit 400 coins, every new coin had no volume
    on record yet, ranked last, and was dropped before it was ever priced."""
    from cody.night.watch import prune
    cfg = NightConfig()
    now = START + 3600
    watch = {f"OLD{i}": WatchEntry(f"OLD{i}", START, "fake",
                                   last_volume_h1=1000.0 + i) for i in range(400)}
    for i in range(30):
        watch[f"NEW{i}"] = WatchEntry(f"NEW{i}", now, "fake")
    prune(watch, now, cfg, keep={"OLD0"})
    assert len(watch) == 400
    assert all(f"NEW{i}" in watch for i in range(30))
    assert "OLD0" in watch  # held coins are never dropped
    assert "OLD1" not in watch  # the quietest old coins make room
