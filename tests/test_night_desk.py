"""The Bull makes the case, the Bear can veto, the Judge sizes. The Bear's veto
is final and the Judge goes paranoid for two weeks after December 4."""
from datetime import datetime, timezone

import pytest

from cody.config import NightConfig
from cody.night.desk import (
    Bear,
    Dossier,
    LaunchRecord,
    LaunchRegistry,
    bull_case,
    in_paranoid_window,
    judge,
    last_settled_minute,
    layer_dev_sold,
    similar_symbols,
    volume_spike,
)
from cody.night.models import (
    Block0Evidence,
    BearVerdict,
    BullCase,
    EarlyTx,
    Holder,
    LayerResult,
    MarketView,
    RugReport,
    Status,
)

NOW = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc).timestamp()
SUPPLY = 10**15
CFG = NightConfig()


def mv(**kw) -> MarketView:
    base = dict(mint="M1", symbol="OMEGA", name="Omega", dex="pumpswap",
                pair_address="POOL1", price_usd=0.000046, liquidity_usd=20_000.0,
                market_cap_usd=46_000.0, volume_m5=6_000.0, volume_h1=40_000.0,
                buys_m5=70, sells_m5=30, buys_h1=400, sells_h1=300,
                change_m5=0.12, change_h1=0.5, pair_created_ts=NOW - 3 * 3600,
                ts=NOW)
    base.update(kw)
    return MarketView(**base)


def rug(**kw) -> RugReport:
    base = dict(mint="M1", creator="DEV", creator_pct=0.01, mint_authority=None,
                freeze_authority=None, supply_raw=SUPPLY, decimals=6,
                top_holders=tuple(Holder(f"H{i}", 0.02) for i in range(10)) +
                (Holder("CURVE", 0.30),),
                pool_owners=frozenset({"CURVE"}), risks=(), total_holders=800,
                liquidity_usd=20_000.0, insiders_detected=0, rugged=False,
                transfer_fee_pct=0.0, dangerous_extensions=(), creator_tokens=())
    base.update(kw)
    return RugReport(**base)


def clean_evidence(dev_buy_pct=0.01) -> Block0Evidence:
    create = EarlyTx("c", 100, "DEV", ("DEV", "M1"), True, False,
                     {"CURVE": SUPPLY - int(SUPPLY * dev_buy_pct),
                      "DEV": int(SUPPLY * dev_buy_pct)})
    ev = Block0Evidence(mint="M1", creator="DEV", creation_slot=100,
                        supply_raw=SUPPLY, pool_owners={"CURVE"},
                        early_txs=[create])
    ev.holdings_pct = {"DEV": dev_buy_pct}
    ev.smallest_listed_pct = 0.0
    return ev


def candles(base_vol=100.0, last_vol=300.0, minutes=30, now=NOW):
    last = last_settled_minute(now, 90.0)
    rows = [(last - 60 * i, base_vol) for i in range(1, minutes + 1)]
    return rows + [(last, last_vol)]


# ---------------------------------------------------------------------------
# Bull
# ---------------------------------------------------------------------------
def test_volume_spike_compares_last_minute_to_average():
    assert volume_spike(candles(100, 300), NOW, 30) == pytest.approx(3.0)


def test_quiet_minutes_count_as_zero_volume():
    last = last_settled_minute(NOW, 90.0)
    sparse = [(last - 600, 600.0), (last, 100.0)]  # one busy minute in 30
    assert volume_spike(sparse, NOW, 30) == pytest.approx(100 / 20)


def test_a_half_filled_minute_is_not_read_as_quiet():
    """Seen live: the newest candles are late and still filling in. The spike
    is measured on the newest minute that ended at least 90 seconds ago."""
    now = NOW + 50  # 50 seconds into a minute
    settled = last_settled_minute(now, 90.0)
    rows = [(settled - 60 * i, 100.0) for i in range(1, 31)] + [(settled, 300.0)]
    rows += [(settled + 60, 14.0), (settled + 120, 2.0)]  # still filling in
    assert volume_spike(rows, now, 30) == pytest.approx(3.0)
    assert int(now) - (settled + 60) >= 90


def test_too_new_for_a_volume_average():
    assert volume_spike(candles(), NOW, 30, created_ts=NOW - 180) is None


def test_bull_needs_two_x_volume():
    d = Dossier(mv())
    assert bull_case(d, candles(100, 300), CFG, NOW).ok
    weak = bull_case(d, candles(100, 150), CFG, NOW)
    assert not weak.ok
    assert "1m volume 1.5x average (needs 2x)" in weak.reasons


def test_bull_needs_buyers_and_a_rising_price():
    assert not bull_case(Dossier(mv(buys_m5=30, sells_m5=70)),
                         candles(), CFG, NOW).ok
    assert not bull_case(Dossier(mv(change_m5=-0.05)), candles(), CFG, NOW).ok


def test_scanner_rule_can_require_a_tracked_wallet():
    cfg = NightConfig(tracked_wallets=["W1"], require_tracked_wallet=True)
    assert not bull_case(Dossier(mv()), candles(), cfg, NOW).ok
    case = bull_case(Dossier(mv(), tracked_buyers=["W1"]), candles(), cfg, NOW)
    assert case.ok
    assert case.tracked_wallets == ["W1"]


# ---------------------------------------------------------------------------
# Bear
# ---------------------------------------------------------------------------
def examine(d, ev=None, registry=None, cfg=CFG):
    calls = []

    def block0():
        calls.append(1)
        return ev or clean_evidence()

    verdict = Bear(cfg, registry or LaunchRegistry()).examine(d, NOW, block0)
    return verdict, calls


def test_clean_coin_passes_all_nine_layers():
    verdict, _ = examine(Dossier(mv(), rug()))
    assert not verdict.veto, [r.line() for r in verdict.layers]
    assert [r.layer for r in verdict.layers] == list(range(1, 10))


@pytest.mark.parametrize("report,layer,words", [
    (rug(mint_authority="DEV"), 1, "mint authority not revoked"),
    (rug(freeze_authority="DEV"), 1, "can be frozen"),
    (rug(dangerous_extensions=("permanent delegate",)), 1, "permanent delegate"),
    (rug(liquidity_usd=2_000.0), 2, "thin"),
    (rug(top_holders=(Holder("WHALE", 0.25),)), 3, "one wallet holds 25%"),
    (rug(total_holders=40), 3, "only 40 holders"),
    (rug(creator_pct=0.12), 4, "dev holds 12.0%"),
    (rug(risks=(("Copycat token", "X", "warn"),)), 6, "contract looks copied"),
    (rug(insiders_detected=3), 8, "3 insider wallets"),
])
def test_each_layer_can_veto(report, layer, words):
    market = mv(liquidity_usd=None) if layer == 2 else mv()
    verdict, calls = examine(Dossier(market, report))
    failure = verdict.first_failure()
    assert verdict.veto
    assert failure.layer == layer
    assert words in failure.reason
    assert calls == []  # vetoed before the expensive chain reads


def test_no_sells_in_the_last_hour_is_a_veto():
    verdict, _ = examine(Dossier(mv(sells_h1=2), rug()))
    assert verdict.first_failure().layer == 8


def test_devsold_is_a_veto():
    d = Dossier(mv(), rug(creator_pct=0.002))
    res = layer_dev_sold(d, clean_evidence(dev_buy_pct=0.04), CFG)
    assert res.status is Status.FAIL
    assert res.reason.startswith("DEVSOLD")


def test_block0_failure_is_a_veto():
    ev = clean_evidence(dev_buy_pct=0.01)
    ev.early_txs.append(EarlyTx("b", 101, "B0", ("B0", "B1", "B2"), False, False,
                                {"B0": SUPPLY // 20, "B1": SUPPLY // 20,
                                 "B2": SUPPLY // 20}))
    verdict, calls = examine(Dossier(mv(), rug()), ev)
    assert calls == [1]
    assert verdict.first_failure().name == "BLOCK0 CHECK"


def test_missing_data_fails_as_unverified():
    verdict, _ = examine(Dossier(mv(), None, rug_error="api.rugcheck.xyz: HTTP 502"))
    failure = verdict.first_failure()
    assert failure.status is Status.UNVERIFIED
    assert "HTTP 502" in failure.reason


def test_unverified_can_be_allowed_but_is_not_by_default():
    cfg = NightConfig(unverified_fails=False)
    ev = Block0Evidence(mint="M1", creator="DEV", creation_slot=None, supply_raw=0,
                        complete=False, problems=["rpc down"])
    verdict, _ = examine(Dossier(mv(), rug()), ev, cfg=cfg)
    assert not verdict.veto
    assert any(r.reason.startswith("not checked") for r in verdict.layers)


def test_decoys_three_linked_launches_in_a_day():
    registry = LaunchRegistry()
    registry.add(LaunchRecord("A", "OMEGA1", "DEV", None, NOW - 3600))
    registry.add(LaunchRecord("B", "0MEGA", "DEV", None, NOW - 7200))
    verdict, _ = examine(Dossier(mv(), rug()), registry=registry)
    failure = verdict.first_failure()
    assert failure.name == "DECOYS"
    assert "3 similar tickers from linked wallets" in failure.reason


def test_decoys_linked_through_a_shared_funder():
    registry = LaunchRegistry()
    registry.add(LaunchRecord("A", "CAT", "DEV2", "SOURCE", NOW - 600))
    registry.add(LaunchRecord("B", "DOG", "DEV3", "SOURCE", NOW - 900))
    ev = clean_evidence()
    ev.creator_funder = "SOURCE"
    verdict, _ = examine(Dossier(mv(), rug()), ev, registry)
    assert verdict.first_failure().name == "DECOYS"


def test_old_launches_are_not_decoys():
    registry = LaunchRegistry()
    registry.add(LaunchRecord("A", "OMEGA", "DEV", None, NOW - 2 * 86_400))
    registry.add(LaunchRecord("B", "OMEGA", "DEV", None, NOW - 3 * 86_400))
    verdict, _ = examine(Dossier(mv(), rug()), registry=registry)
    assert not verdict.veto


def test_similar_symbols():
    assert similar_symbols("$OMEGA", "omega")
    assert similar_symbols("OMEGA", "OMEGA2")
    assert similar_symbols("OMEGA", "0MEGA")
    assert not similar_symbols("CAT", "DOG")


# ---------------------------------------------------------------------------
# Judge
# ---------------------------------------------------------------------------
def passing_bear() -> BearVerdict:
    return BearVerdict([LayerResult(n, "X", Status.PASS, "ok") for n in range(1, 10)])


def vetoing_bear() -> BearVerdict:
    return BearVerdict([LayerResult(9, "BLOCK0 CHECK", Status.FAIL, "bundle")])


def bull(score=0.5, ok=True) -> BullCase:
    return BullCase("M1", "OMEGA", ok, score, ["1m volume 3.0x average"])


AFTER_WINDOW = datetime(2027, 1, 10, tzinfo=timezone.utc).timestamp()


def test_bear_veto_is_final_even_for_a_perfect_bull():
    d = judge(bull(score=1.0), vetoing_bear(), mv(), 50.0, 0, CFG, NOW)
    assert not d.buy
    assert "Bear veto (final)" in d.line


def test_judge_sizes_between_forty_and_sixty_percent():
    m = mv(pair_created_ts=AFTER_WINDOW - 3600)
    low = judge(bull(0.0), passing_bear(), m, 50.0, 0, CFG, AFTER_WINDOW)
    high = judge(bull(1.0), passing_bear(), m, 50.0, 0, CFG, AFTER_WINDOW)
    assert low.size_pct == pytest.approx(0.40)
    assert high.size_pct == pytest.approx(0.60)
    assert high.notional_usd == pytest.approx(30.0)


def test_paranoid_half_cap_for_new_tokens_after_december_4():
    d = judge(bull(1.0), passing_bear(), mv(), 50.0, 0, CFG, NOW)
    assert d.buy and d.paranoid
    assert d.size_pct == pytest.approx(0.30)
    assert "paranoid half cap" in d.line


def test_paranoid_window_dates():
    dec5 = datetime(2026, 12, 5, tzinfo=timezone.utc).timestamp()
    dec3 = datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp()
    assert in_paranoid_window(dec5 + 3600, dec5, CFG)
    assert not in_paranoid_window(dec5 + 3600, dec3, CFG)  # older token
    assert not in_paranoid_window(AFTER_WINDOW, AFTER_WINDOW - 60, CFG)


def test_judge_respects_open_positions_and_minimum_order():
    assert not judge(bull(), passing_bear(), mv(), 50.0, 2, CFG, NOW).buy
    assert not judge(bull(), passing_bear(), mv(), 10.0, 0, CFG, NOW).buy


def test_judge_line_reads_like_the_article():
    bear = examine(Dossier(mv(), rug()))[0]
    d = judge(bull(0.5), bear, mv(), 50.0, 0, CFG, NOW)
    assert d.buy
    assert "clean contract, real holders, no dev sells" in d.line
