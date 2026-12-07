"""The Karate bot (volatility scalper). Most tests run the real engine against
the paper exchange with a price script, so they exercise the same code that
trades live. Each FMEA row for the bot names one of these tests."""
import logging
import math
import random
import re
import sys
import types
from pathlib import Path

import pytest

from cody.config import ConfigError
from cody.karate.backtest import run_sessions
from cody.karate.cli import main as karate_main
from cody.karate.cli import make_exchange
from cody.karate.config import KarateConfig
from cody.karate.data import load_csv, save_csv, synthetic_candles
from cody.karate.engine import KarateBot
from cody.karate.grid import atr_pct, ceil_to, economics, floor_to, grid_step
from cody.karate.paper import PaperExchange, ReplayFeed, make_market
from cody.risk import fmea_table

ROOT = Path(__file__).resolve().parents[1]


class ScriptFeed:
    """Prices we set by hand; flat candles whose range sets the ATR."""

    def __init__(self, price: float, atr: float = 0.0) -> None:
        self.price = price
        self.atr = atr
        self.t = 1_700_000_000.0

    def now(self) -> float:
        return self.t

    def quote(self):
        return self.price, self.price, self.price

    def candles(self, limit):
        n, p = limit or 30, self.price
        return [[(self.t - 60 * (n - k)) * 1000, p, p * (1 + self.atr / 2),
                 p * (1 - self.atr / 2), p, 1.0] for k in range(n)]


def make_bot(price=100.0, *, atr=0.0, balances=None, report_fees=True,
             market=None, **over):
    cfg = KarateConfig(**over)
    cfg.validate()
    feed = ScriptFeed(price, atr)
    ex = PaperExchange(
        feed, symbol=cfg.symbol,
        market=market or make_market(cfg.symbol, price_tick=0.01,
                                     amount_step=0.0001, min_amount=0.0001,
                                     min_cost=1.0, fee_pct=cfg.fee_pct),
        balances=balances or {cfg.quote: cfg.capital}, fee_pct=cfg.fee_pct,
        report_fees=report_fees)
    bot = KarateBot(cfg, ex, clock=feed.now)
    bot.start()
    bot.tick()
    return bot, ex, feed


def move(bot, feed, price, dt=5.0):
    feed.price = price
    feed.t += dt
    bot.tick()


def own_open(ex, bot):
    return [o for o in ex.fetch_open_orders(bot.symbol)
            if str(o["clientOrderId"]).startswith("karate-")]


# --- the arithmetic ----------------------------------------------------------
def test_config_refuses_a_step_that_cannot_pay_fees():
    with pytest.raises(ConfigError, match="cannot pay two fees"):
        KarateConfig(max_step_pct=0.002, fee_pct=0.001,
                     min_edge_pct=0.001).validate()
    cfg = KarateConfig()
    assert cfg.step_floor == pytest.approx(0.003)
    assert grid_step(None, cfg) == pytest.approx(0.003)      # no data: the floor
    assert grid_step(0.00001, cfg) == pytest.approx(0.003)   # calm: the floor
    assert grid_step(0.002, cfg) == pytest.approx(0.004)     # 2 x ATR
    assert grid_step(0.05, cfg) == pytest.approx(0.005)      # wild: the cap


def test_step_uses_atr_percent_not_dollars():
    def candles(price):
        rows = []
        for k in range(20):
            p = price * (1 + 0.0003 * math.sin(k))
            rows.append([k * 60_000, p, p * 1.0008, p * 0.9992, p, 1.0])
        return rows
    cheap, dear = atr_pct(candles(60.0), 14), atr_pct(candles(60_000.0), 14)
    assert cheap == pytest.approx(dear)
    cfg = KarateConfig()
    assert grid_step(cheap, cfg) == pytest.approx(grid_step(dear, cfg))
    assert cfg.step_floor < grid_step(cheap, cfg) < cfg.max_step_pct


def test_config_rejects_unknown_keys_credentials_and_tight_stops():
    with pytest.raises(ConfigError, match="unknown keys"):
        KarateConfig.from_dict({"GRID_SPACING": 0.001})
    with pytest.raises(ConfigError, match="credentials"):
        KarateConfig.from_dict({"ccxt_options": {"apiKey": "abc"}})
    with pytest.raises(ConfigError, match="inside two grid steps"):
        KarateConfig.from_dict({"stop_loss_pct": 0.008})
    with pytest.raises(ConfigError, match="order_pct"):
        KarateConfig.from_dict({"order_pct": 0.3, "max_position_pct": 0.2})


def test_shipped_configs_load():
    binance = KarateConfig.load(ROOT / "config" / "karate.yaml")
    kraken = KarateConfig.load(ROOT / "config" / "karate-kraken.yaml")
    assert binance.dry_run and kraken.dry_run
    assert kraken.step_floor > binance.step_floor  # higher fees, wider grid


def test_economics_put_a_10x_out_of_reach():
    e = economics(KarateConfig())
    assert e["trip_lo"] == pytest.approx(0.00995, abs=1e-4)
    assert e["stop_cost"] == pytest.approx(0.2196, abs=1e-3)
    assert e["trips_for_10x"] > 10_000


# --- strike: buys, take-profits, the moving grid ------------------------------
def test_take_profit_sits_one_step_above_entry_and_banks_the_step():
    bot, ex, feed = make_bot()
    assert [t.price for t in sorted(bot._pending_buys(), key=lambda t: t.level)] \
        == [99.70, 99.40, 99.10, 98.80, 98.51]
    move(bot, feed, 99.65)                      # trades through level 1
    (lot,) = bot.lots.values()
    assert lot.entry == pytest.approx(99.70)
    assert ex.fetch_order(lot.sell_id)["price"] == ceil_to(99.70 * 1.003, 0.01)
    move(bot, feed, 100.05)                     # trades through the take-profit
    trip = bot.trips[-1]
    assert trip.reason == "take_profit"
    assert 0.005 < trip.pnl < 0.02              # ~ $10 x (0.3% step - 0.2% fees)
    assert any(t.level == 1 for t in bot._pending_buys())  # level re-armed


def test_take_profit_never_sells_below_entry():
    rng = random.Random(3)
    bot, ex, feed = make_bot(atr=0.002)         # step 0.4%
    price = 100.0
    for _ in range(4000):
        price *= math.exp(rng.gauss(0, 0.0012))
        move(bot, feed, round(price, 2))
        if bot.halted:
            break
    take_profits = [t for t in bot.trips if t.reason == "take_profit"]
    assert len(take_profits) > 30
    assert bot.generation > 5                   # the grid moved many times
    for t in take_profits:
        assert t.exit >= t.entry * 1.004 - 0.01
        assert t.pnl > 0


def test_position_cap_limits_open_buys():
    bot, ex, feed = make_bot(max_position_pct=0.2)
    assert len(bot._pending_buys()) == 2        # 2 x 10% of the budget


def test_partial_fill_on_cancel_becomes_a_lot():
    bot, ex, feed = make_bot()
    buy = next(t for t in bot._pending_buys() if t.level == 1)
    ex.partial_fill(buy.id, 0.05)
    move(bot, feed, 100.40)                     # grid moves up, buy cancelled
    trip = bot.trips[-1]                        # its take-profit filled at once
    assert trip.qty == pytest.approx(floor_to(0.05 * 0.999, 0.0001))
    assert trip.reason == "take_profit" and trip.pnl > 0


# --- guard: stops, the ledger, the kill switch --------------------------------
def test_stop_loss_sells_the_lot_and_cools_down():
    bot, ex, feed = make_bot(buy_levels=1)
    move(bot, feed, 99.65)
    assert len(bot.lots) == 1
    move(bot, feed, 97.60)                      # under 99.70 x 0.98
    assert not bot.lots
    trip = bot.trips[-1]
    assert trip.reason == "stop_loss" and trip.pnl < 0
    assert own_open(ex, bot) == []              # take-profit gone, no new buys
    move(bot, feed, 97.60, dt=60)               # inside the 15-minute cooldown
    assert not bot._pending_buys()
    move(bot, feed, 97.60, dt=900)              # cooldown over: a fresh grid
    assert bot._pending_buys()
    assert bot.anchor == pytest.approx(97.60)


def test_resting_buys_are_not_losses():
    bot, ex, feed = make_bot()
    assert len(bot._pending_buys()) == 5
    free = ex.fetch_balance()["USDT"]["free"]
    assert free < 55   # ~$50 sits in orders: a free-balance bot would see -50%
    assert bot.equity() == pytest.approx(100.0, abs=1e-6)
    for _ in range(10):
        move(bot, feed, 100.0)
    assert not bot.halted


def test_drawdown_halt_cancels_and_sells_everything():
    bot, ex, feed = make_bot()
    move(bot, feed, 75.0)                       # all five levels fill, then -25%
    assert bot.halted and "drawdown" in bot.halt_reason
    assert own_open(ex, bot) == []
    assert not bot.lots
    assert ex.fetch_balance()["SOL"]["total"] < 0.001  # dust at most
    move(bot, feed, 80.0)                       # a halted bot stays down
    assert own_open(ex, bot) == []


def test_budget_is_capital_not_account_balance():
    bot, ex, feed = make_bot(balances={"USDT": 10_000.0})
    assert ex.fetch_balance()["USDT"]["used"] <= 50.0 + 1e-6
    move(bot, feed, 90.0)                       # every level fills, then stops
    bought = sum(o["cost"] for o in ex.orders.values() if o["side"] == "buy")
    assert bought <= 100.0 * 0.5 + 1e-6         # never past the position cap
    assert ex.fetch_balance()["USDT"]["total"] > 10_000.0 - 100.0


def test_only_its_own_orders_are_touched():
    bot, ex, feed = make_bot(balances={"USDT": 1_000.0})
    mine = ex.create_order("SOL/USDT", "limit", "buy", 0.05, 90.0,
                           {"clientOrderId": "manual-1"})
    move(bot, feed, 100.40)                     # the grid moves up
    assert bot.generation >= 2
    bot.shutdown()
    assert ex.fetch_order(mine["id"])["status"] == "open"
    assert [o["id"] for o in ex.fetch_open_orders("SOL/USDT")] == [mine["id"]]


def test_orphans_from_an_earlier_run_are_cancelled():
    cfg = KarateConfig()
    feed = ScriptFeed(100.0)
    ex = PaperExchange(feed, symbol=cfg.symbol, market=make_market(cfg.symbol),
                       balances={"USDT": 300.0}, fee_pct=cfg.fee_pct)
    ex.fetch_ticker(cfg.symbol)
    orphan = ex.create_order(cfg.symbol, "limit", "buy", 0.1, 90.0,
                             {"clientOrderId": "karate-dead-7"})
    manual = ex.create_order(cfg.symbol, "limit", "buy", 0.1, 90.0,
                             {"clientOrderId": "manual-2"})
    KarateBot(cfg, ex, clock=feed.now).start()
    assert ex.fetch_order(orphan["id"])["status"] == "canceled"
    assert ex.fetch_order(manual["id"])["status"] == "open"


def test_coin_fee_never_oversells(caplog):
    binance = make_market("SOL/USDT", price_tick=0.01, amount_step=0.001,
                          min_amount=0.001, min_cost=5.0)
    with caplog.at_level(logging.WARNING, logger="cody.karate"):
        bot, ex, feed = make_bot(60.0, report_fees=False, market=binance)
        for p in [59.7, 60.4, 59.5, 60.5, 59.2, 60.6] * 5:
            move(bot, feed, p)
    assert not [r for r in caplog.records if "refused" in r.getMessage()]
    assert len([t for t in bot.trips if t.reason == "take_profit"]) >= 5
    assert bot.coin == pytest.approx(ex.fetch_balance()["SOL"]["total"], abs=1e-9)


def test_shutdown_leaves_nothing_open():
    bot, ex, feed = make_bot()
    move(bot, feed, 99.30)                      # two lots, three buys resting
    assert bot.lots and bot._pending_buys()
    bot.shutdown()
    assert own_open(ex, bot) == []
    assert not bot.lots and not bot.orders
    assert ex.fetch_balance()["SOL"]["total"] < 0.001


# --- going live ---------------------------------------------------------------
def test_testnet_switch_happens_before_markets_load(monkeypatch):
    calls = []

    class FakeExchange:
        def __init__(self, options):
            self.options = options
            calls.append("init")

        def set_sandbox_mode(self, on):
            calls.append(f"sandbox:{on}")

        def load_markets(self):
            calls.append("load_markets")
            return {}

    monkeypatch.setitem(sys.modules, "ccxt", types.SimpleNamespace(fakex=FakeExchange))
    monkeypatch.setenv("KARATE_API_KEY", "key")
    monkeypatch.setenv("KARATE_API_SECRET", "secret")
    cfg = KarateConfig(exchange="fakex", testnet=True)
    ex = make_exchange(cfg, keys=True)
    assert calls == ["init", "sandbox:True", "load_markets"]
    assert ex.options["apiKey"] == "key"
    calls.clear()
    ex = make_exchange(cfg, keys=False)         # paper mode: public data only
    assert "apiKey" not in ex.options and calls == ["init", "load_markets"]


def test_live_refuses_without_confirm_dry_run_off_and_keys(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("no exchange may be built when live is refused")
    monkeypatch.setattr("cody.karate.cli.make_exchange", boom)
    monkeypatch.delenv("KARATE_API_KEY", raising=False)
    monkeypatch.delenv("KARATE_API_SECRET", raising=False)
    paper = ROOT / "config" / "karate.yaml"
    real = tmp_path / "real.yaml"
    real.write_text(paper.read_text().replace("dry_run: true", "dry_run: false"))
    assert karate_main(["--config", str(paper), "live"]) == 2
    assert karate_main(["--config", str(paper), "live", "--confirm"]) == 2
    assert karate_main(["--config", str(real), "live", "--confirm"]) == 2
    out = capsys.readouterr().out
    assert "--confirm" in out and "dry_run" in out and "KARATE_API_KEY" in out


def test_cody_cli_forwards_to_karate(capsys):
    from cody.cli import main
    assert main(["karate", "--config", str(ROOT / "config" / "karate.yaml"),
                 "doctor"]) == 0
    out = capsys.readouterr().out
    assert "one stop loss" in out and "10x" in out
    kraken = str(ROOT / "config" / "karate-kraken.yaml")
    assert main(["karate", "doctor", "--config", kraken]) == 0  # either order
    assert "SOL/USD on kraken" in capsys.readouterr().out


# --- backtest plumbing --------------------------------------------------------
def test_replay_feed_never_shows_the_future():
    candles = [[0, 10.0, 12.0, 9.0, 11.0, 1.0], [60_000, 11.0, 13.0, 8.0, 9.0, 1.0]]
    feed = ReplayFeed(candles, start=1)
    assert feed.quote()[0] == 11.0              # the open
    assert feed.candles(5)[-1][2:5] == [11.0, 11.0, 11.0]
    feed.advance()                              # falling candle: high first
    assert feed.quote()[0] == 13.0
    assert feed.candles(5)[-1][2:5] == [13.0, 11.0, 13.0]
    feed.advance(); feed.advance()
    assert feed.quote()[0] == 9.0 and not feed.advance()


def test_backtest_is_deterministic_and_take_profits_always_win():
    cfg = KarateConfig()
    candles = synthetic_candles(1440 + 16, seed=11)
    a = run_sessions(cfg, candles, 12)
    b = run_sessions(cfg, candles, 12)
    assert len(a) == 2
    assert [r.as_dict() for r in a] == [r.as_dict() for r in b]
    assert all(t.pnl > 0 for r in a for t in r.trips if t.reason == "take_profit")


def test_csv_round_trip(tmp_path):
    rows = synthetic_candles(30, seed=1)
    assert load_csv(save_csv(tmp_path / "c.csv", rows)) == rows


def test_every_fmea_row_names_a_real_test():
    names = set()
    for path in Path(__file__).parent.glob("test_*.py"):
        names |= set(re.findall(r"^def (test_\w+)", path.read_text(), re.M))
    missing = [f.test for f in fmea_table() if f.test not in names]
    assert not missing, f"FMEA rows point at tests that do not exist: {missing}"
