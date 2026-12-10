"""Night Desk: every rule in the desk prompt has a test that fails the build
if the rule stops holding."""
import inspect
import json

import pytest

from cody.config import ConfigError
from cody.nightdesk.agents import (
    BANKER, BOSS, GUARD, PULSE, SCOUT, SNIPER, TRIP, WHALE,
    Authority, AuthorityError, Banker, Boss, ExitPlan, Guard, GuardVerdict,
    Lot, NightPosition, Pulse, PulseView, Scout, SizeDecision, Sniper, Ticket,
    TrackRecord, Trip, Whale, WhaleView)
from cody.nightdesk.config import NightConfig
from cody.nightdesk.desk import Desk, ToolRunner, DeskHalt, run_nights
from cody.nightdesk.world import NightWorld, RpcReading, SocialObs, ToolFailure, WalletBuy
from cody.nightdesk.workspace import (
    FOLDERS, OverwriteRefused, SecretRefused, Workspace, find_secret)

from .conftest import make_snap


@pytest.fixture
def cfg():
    c = NightConfig.load(None)
    c.session.tokens_per_day = 60      # keep the suite fast
    return c


@pytest.fixture
def auth():
    return Authority()


def good_ticket(cfg, **kw):
    t = Ticket("M1", "$M1", 0.0, 0.001, 100_000.0)
    t.lot = Lot("M1", "$M1", 0.0, 120.0, {}, 0.2, True)
    t.guard = GuardVerdict("M1", "D", [], [], 0.05, False, "pass")
    t.whale = WhaleView(["W"], 0.5)
    t.pulse = PulseView(30, 20, 1.5, 0.7, False)
    t.size = SizeDecision(0.55, 1.6, 0.02, 0.27, 0.06, 600.0, "ok")
    t.plan = ExitPlan(0.22, [(1.6, 0.4)], 0.3, 1)
    for k, v in kw.items():
        setattr(t, k, v)
    return t


# ---------------------------------------------------------------------------
# config: the defaults are the prompt
# ---------------------------------------------------------------------------
def test_defaults_are_the_prompt(cfg):
    assert cfg.scout.window_s == 15 * 60
    assert cfg.guard.trace_hops == 3 and cfg.guard.kill_p_rug == 0.35
    assert cfg.whale.tracked_wallets == 140
    assert cfg.whale.lookback_s == 30 * 86_400
    assert cfg.pulse.max_posts_per_account == 4
    assert cfg.sniper.kelly_fraction == 0.25
    assert cfg.sniper.max_position_pct == 0.06 and cfg.sniper.max_open == 4
    assert cfg.banker.ladder == [[1.6, 0.40], [2.4, 0.30], [4.0, 0.20]]
    assert cfg.banker.hard_stop_pct == 0.22
    assert cfg.banker.vault_step_usd == 1_000
    assert cfg.trip.max_latency_ms == 900 and cfg.trip.max_data_age_s == 2
    assert cfg.boss.kill_switch_pct == 0.12


def test_yaml_config_matches_defaults():
    c = NightConfig.load("config/nightdesk.yaml")
    assert c.banker.ladder == NightConfig().banker.ladder
    assert c.sniper.max_open == 4


def test_unknown_key_rejected():
    with pytest.raises(ConfigError):
        NightConfig.from_dict({"sniper": {"martingale": True}})


def test_ladder_must_leave_a_rest_to_trail():
    with pytest.raises(ConfigError):
        NightConfig.from_dict({"banker": {"ladder": [[1.6, 0.5], [2.4, 0.5]]}})


# ---------------------------------------------------------------------------
# one role each: the authority table
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", ["trace", "size", "buy", "sell"])
def test_scout_may_not_trace_size_or_buy(auth, action):
    with pytest.raises(AuthorityError):
        auth.require(SCOUT, action)


@pytest.mark.parametrize("agent", [SCOUT, GUARD, WHALE, PULSE, SNIPER, TRIP])
def test_only_boss_buys_and_only_banker_sells(auth, agent):
    with pytest.raises(AuthorityError):
        auth.require(agent, "buy")
    if agent != BANKER:
        with pytest.raises(AuthorityError):
            auth.require(agent, "sell")


def test_boss_closes_through_banker_not_by_itself(auth):
    with pytest.raises(AuthorityError):
        auth.require(BOSS, "sell")


def test_whale_never_approves(auth, cfg):
    with pytest.raises(AuthorityError):
        auth.require(WHALE, "approve")
    assert not hasattr(WhaleView, "approved")
    assert "approve" not in {n for n, _ in inspect.getmembers(Whale)}


def test_sniper_has_zero_authority_to_choose_the_token():
    params = set(inspect.signature(Sniper.size).parameters)
    assert params == {"self", "ticket", "equity", "open_positions", "record"}
    with pytest.raises(AuthorityError):
        Authority().require(SNIPER, "ping")


# ---------------------------------------------------------------------------
# SCOUT
# ---------------------------------------------------------------------------
def test_scout_only_pings_in_first_15_minutes(auth, cfg):
    s = Scout(auth, cfg)
    assert s.ping(make_snap(age_s=901), SocialObs(10, 5), 1) is None
    lot = s.ping(make_snap(age_s=300), SocialObs(10, 5), 1)
    assert set(lot.dims) == {"gap", "liquidity", "speed", "whales", "pulse"}
    assert 0 <= lot.distance <= 1
    assert lot.passed == (lot.distance <= cfg.scout.green_arc)


def test_scout_strong_token_inside_arc_weak_outside(auth, cfg):
    s = Scout(auth, cfg)
    strong = s.ping(make_snap(age_s=180, price=0.0016, price_1h_ago=0.001,
                              volume_5m_usd=60_000, buy_pressure=0.8),
                    SocialObs(150, 80), 3)
    weak = s.ping(make_snap(age_s=600, price=0.00095, price_1h_ago=0.001,
                            liquidity_usd=12_000, volume_5m_usd=500,
                            buy_pressure=0.4), SocialObs(2, 2), 0)
    assert strong.passed and not weak.passed


# ---------------------------------------------------------------------------
# GUARD
# ---------------------------------------------------------------------------
def clean_trace(g, **kw):
    args = dict(snap=make_snap(), deployer="D0", lineage=["D1", "D2", "D3", "D4"],
                deployer_age_s=30 * 86_400, sell_ok=True, graveyard=set())
    args.update(kw)
    return g.trace(**args)


def test_guard_passes_clean_token(auth, cfg):
    v = clean_trace(Guard(auth, cfg))
    assert not v.kill and v.p_rug < 0.35


@pytest.mark.parametrize("dead", ["D0", "D1", "D2", "D3"])
def test_one_dead_ancestor_within_3_hops_is_kill(auth, cfg, dead):
    v = clean_trace(Guard(auth, cfg), graveyard={dead})
    assert v.kill and v.graveyard_hit == dead and "graveyard" in v.why


def test_ancestor_4_hops_back_is_out_of_range(auth, cfg):
    v = clean_trace(Guard(auth, cfg), graveyard={"D4"})
    assert v.graveyard_hit is None and not v.kill


def test_p_rug_above_035_is_kill_with_one_line_why(auth, cfg):
    snap = make_snap(mint_authority_revoked=False, lp_locked=False)
    v = clean_trace(Guard(auth, cfg), snap=snap)
    assert v.p_rug > 0.35 and v.kill
    assert "\n" not in v.why and "mint_authority_live" in v.why


def test_failed_sell_simulation_is_kill(auth, cfg):
    assert clean_trace(Guard(auth, cfg), sell_ok=False).kill


def test_every_token_starts_as_a_rug(cfg):
    assert cfg.guard.prior_p_rug >= cfg.guard.kill_p_rug


# ---------------------------------------------------------------------------
# WHALE and PULSE
# ---------------------------------------------------------------------------
def test_whale_tracks_the_140_best(auth, cfg):
    rates = {f"W{i:03d}": (i / 300, 10) for i in range(300)}
    tracked = Whale(auth, cfg).rank(rates)
    assert len(tracked) == 140
    assert min(tracked.values()) == 160 / 300


def test_whale_raises_and_lowers_confidence(auth, cfg):
    w = Whale(auth, cfg)
    w.rank({f"W{i}": (0.9, 10) for i in range(5)})
    many = w.rate([WalletBuy(f"W{i}", 0) for i in range(5)], age_s=300)
    none = w.rate([WalletBuy("stranger", 0)], age_s=300)
    assert many.delta_logit > 0 > none.delta_logit


def test_pulse_50_posts_from_4_accounts_is_a_campaign(auth, cfg):
    v = Pulse(auth, cfg).rate(SocialObs(posts=50, accounts=4), age_s=600)
    assert v.campaign and v.pulse == 0.0 and v.ratio == 12.5


def test_pulse_counts_people_not_posts(auth, cfg):
    p = Pulse(auth, cfg)
    crowd = p.rate(SocialObs(posts=60, accounts=40), age_s=600)
    shill = p.rate(SocialObs(posts=400, accounts=20), age_s=600)
    assert crowd.pulse > 0 and shill.pulse == 0


# ---------------------------------------------------------------------------
# SNIPER
# ---------------------------------------------------------------------------
def zero_cost(cfg):
    cfg.execution.taker_fee_bps = 0
    cfg.execution.base_slippage_bps = 0
    cfg.execution.impact_coeff = 0
    return cfg


def test_kelly_formula(auth, cfg):
    cfg = zero_cost(cfg)
    s = Sniper(auth, cfg)
    t = good_ticket(cfg)
    d = s.size(t, equity=10_000, open_positions=0)
    p, b = d.p, d.b
    assert d.f_star == pytest.approx((p * b - (1 - p)) / b)
    assert d.fraction == pytest.approx(min(0.25 * d.f_star, 0.06))


def test_negative_edge_does_nothing(auth, cfg):
    t = good_ticket(cfg, guard=GuardVerdict("M1", "D", [], [], 0.34, False, ""),
                    whale=WhaleView([], -0.8),
                    pulse=PulseView(0, 0, 0, 0.0, False))
    d = Sniper(auth, cfg).size(t, 10_000, 0)
    assert d.f_star <= 0 and d.notional_usd == 0


def test_size_capped_at_6pct(auth, cfg):
    cfg = zero_cost(cfg)
    t = good_ticket(cfg, whale=WhaleView(["a", "b", "c"], 1.2),
                    guard=GuardVerdict("M1", "D", [], [], 0.0, False, ""))
    d = Sniper(auth, cfg).size(t, 10_000, 0, TrackRecord())
    assert d.notional_usd <= 600.0 + 1e-6


def test_max_4_open(auth, cfg):
    d = Sniper(auth, cfg).size(good_ticket(cfg), 10_000, open_positions=4)
    assert d.notional_usd == 0 and "4 open" in d.why


def test_track_record_pulls_p_down_after_losses(auth, cfg):
    s = Sniper(auth, cfg)
    fresh = s.size(good_ticket(cfg), 10_000, 0, TrackRecord())
    losing = TrackRecord([(0.6, -0.27)] * 60 + [(0.6, 0.2)] * 10)
    burned = s.size(good_ticket(cfg), 10_000, 0, losing)
    assert burned.p < fresh.p
    assert burned.notional_usd < fresh.notional_usd


# ---------------------------------------------------------------------------
# BANKER
# ---------------------------------------------------------------------------
def pos(entry=1.0, qty=100.0):
    return NightPosition("M1", "$M1", "D", 0, entry, entry * qty, qty, qty, entry, 0.5)


def test_ladder_40_30_20_then_trail(auth, cfg):
    b, p = Banker(auth, cfg), pos()
    assert b.exits(p, 1.59) == []
    assert b.exits(p, 1.6) == [(40.0, "rung_1@1.6x")]
    p.qty -= 40
    assert b.exits(p, 2.4) == [(30.0, "rung_2@2.4x")]
    p.qty -= 30
    assert b.exits(p, 4.0) == [(20.0, "rung_3@4.0x")]
    p.qty -= 20
    assert b.exits(p, 5.0) == []                 # the rest rides
    assert b.exits(p, 5.0 * 0.70) == [(10.0, "trail")]


def test_ladder_skips_rungs_on_a_gap_up(auth, cfg):
    out = Banker(auth, cfg).exits(pos(), 4.5)
    assert [q for q, _ in out] == [40.0, 30.0, 20.0]


def test_hard_stop_minus_22(auth, cfg):
    b = Banker(auth, cfg)
    assert b.exits(pos(), 0.79) == []
    assert b.exits(pos(), 0.78) == [(100.0, "hard_stop")]


def test_every_1000_goes_to_vault(auth, cfg):
    b = Banker(auth, cfg)
    assert b.vault_due(999.0, 0) == 0
    assert b.vault_due(1000.0, 0) == 1
    assert b.vault_due(3500.0, 1) == 2
    assert b.vault_due(500.0, 3) == 0            # losses never un-vault


# ---------------------------------------------------------------------------
# TRIP
# ---------------------------------------------------------------------------
def test_trip_pauses_on_latency_or_stale_data(auth, cfg):
    t = Trip(auth, cfg)
    assert t.check([RpcReading("a", 901, 0.5), RpcReading("b", 950, 0.5)]).paused
    assert t.check([RpcReading("a", 100, 2.1), RpcReading("b", 200, 3.0)]).paused
    ok = t.check([RpcReading("a", 1500, 0.5), RpcReading("b", 300, 0.9)])
    assert not ok.paused and ok.winner.name == "b"


# ---------------------------------------------------------------------------
# BOSS: the workflow
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stage", ["lot", "guard", "whale", "pulse", "size", "plan"])
def test_no_evidence_means_no_trade(auth, cfg, stage):
    ok, why = Boss(auth, cfg).approve(good_ticket(cfg, **{stage: None}),
                                      10_000, 0, False)
    assert not ok and stage in why


def test_stage_done_by_the_wrong_agent_is_refused(auth, cfg):
    forged = SizeDecision(0.6, 1.6, 0.0, 0.3, 0.06, 600.0, "", author=SCOUT)
    ok, why = Boss(auth, cfg).approve(good_ticket(cfg, size=forged), 10_000, 0, False)
    assert not ok and "SCOUT" in why


def test_boss_regrades_the_sniper(auth, cfg):
    greedy = SizeDecision(0.6, 1.6, 0.0, 0.3, 0.10, 1000.0, "")
    ok, why = Boss(auth, cfg).approve(good_ticket(cfg, size=greedy), 10_000, 0, False)
    assert not ok and "6%" in why


def test_boss_approves_complete_ticket(auth, cfg):
    assert Boss(auth, cfg).approve(good_ticket(cfg), 10_000, 0, False) == (True, "approved")


def test_boss_refuses_entry_while_trip_paused(auth, cfg):
    ok, why = Boss(auth, cfg).approve(good_ticket(cfg), 10_000, 0, True)
    assert not ok and "TRIP" in why


# ---------------------------------------------------------------------------
# NIGHT_DESK workspace
# ---------------------------------------------------------------------------
def test_workspace_has_the_six_folders(tmp_path):
    Workspace.open(tmp_path / "NIGHT_DESK", "2026-01-05T22:00:00Z")
    assert {p.name for p in (tmp_path / "NIGHT_DESK").iterdir()} == set(FOLDERS)


def test_files_are_timestamped_and_never_overwritten(tmp_path):
    ws = Workspace.open(tmp_path, "2026-01-05T22:00:00Z")
    p = ws.record("LOTS", 90.0, "lot_$ABC", SCOUT, {"mint": "M"})
    assert p.name.startswith("20260105T220130Z_")
    with pytest.raises(OverwriteRefused):
        ws._write(p, "replacement")
    assert json.loads(p.read_text())["mint"] == "M"


def test_numbering_continues_across_runs(tmp_path):
    a = Workspace.open(tmp_path, "2026-01-05T22:00:00Z")
    first = a.record("LOTS", 0.0, "x", SCOUT, {})
    b = Workspace.open(tmp_path, "2026-01-05T22:00:00Z")
    second = b.record("LOTS", 0.0, "x", SCOUT, {})
    assert first != second and first.exists() and second.exists()


@pytest.mark.parametrize("payload", [
    {"private_key": "x"},
    {"note": "4" + "Z" * 87},                                   # base58 secret key
    {"note": "ab" * 32},                                        # 64 hex chars
    {"keypair": list(range(64))},
    {"bytes": list(range(64))},                                 # keypair file
    {"note": "abandon ability able about above absent absorb abstract "
             "absurd abuse access accident"},                    # seed phrase
    {"note": "your verification code is 482913"},              # one-time code
])
def test_secrets_never_stored(tmp_path, payload):
    ws = Workspace.open(tmp_path, "2026-01-05T22:00:00Z")
    with pytest.raises(SecretRefused):
        ws.record("TRACES", 0.0, "x", GUARD, payload)
    assert not list((tmp_path / "TRACES").iterdir())


def test_secret_scan_allows_normal_records():
    assert find_secret({"mint": "MINT000123", "deployer": "DEP000042",
                        "p_rug": 0.12, "why": "pass"}) is None


def test_no_agent_reviews_its_own_work(tmp_path):
    ws = Workspace.open(tmp_path, "2026-01-05T22:00:00Z")
    with pytest.raises(PermissionError):
        ws.record("LOTS", 0.0, "x", SCOUT, {}, reviewer=SCOUT)


# ---------------------------------------------------------------------------
# the desk, end to end
# ---------------------------------------------------------------------------
def test_tool_runner_stops_instead_of_retrying_forever():
    calls = []

    def broken():
        calls.append(1)
        raise ToolFailure("503")

    with pytest.raises(DeskHalt) as e:
        ToolRunner(max_attempts=3).call("rpc", broken)
    assert len(calls) == 3 and e.value.kind == "broken_tool"


def test_broken_tool_stops_the_run_and_wakes_operator(tmp_path, cfg):
    world = NightWorld.build(cfg, 1)
    world.broken_tools = {"social"}
    desk = Desk(cfg, world, Workspace.open(tmp_path, cfg.session.session_start_utc))
    r = desk.run_night(0)
    assert r.status == "broken_tool" and "social" in r.why
    assert list((tmp_path / "PLAYBOOK").glob("*ALERT_wake_operator*"))


def test_full_night_follows_the_workflow(tmp_path, cfg):
    [r] = run_nights(cfg, tmp_path, nights=1)
    assert r.status == "ok"
    f = r.funnel
    assert f["pinged"] >= f["green_arc"] >= f["guard_pass"] >= f["rated"]
    assert f["rated"] >= f["sized"] >= f["approved"] >= f["filled"]
    for p in (tmp_path / "TICKETS").glob("*.json"):
        ev = json.loads(p.read_text())["evidence"]
        assert [ev[k]["author"] for k in ("lot", "guard", "whale", "pulse",
                                          "size", "plan")] == \
            [SCOUT, GUARD, WHALE, PULSE, SNIPER, BANKER]
    for folder in FOLDERS:
        for p in (tmp_path / folder).glob("*.json"):
            d = json.loads(p.read_text())
            assert d["reviewer"] != d["author"]
    assert list((tmp_path / "PLAYBOOK").glob("*morning_report*.md"))
    assert all(not t["still_open"] for t in r.trades)


def test_trip_pauses_entries_never_exits(tmp_path, cfg):
    """Feeds go bad right after the first fill: that position must still be
    managed to the end, and nothing new may open."""
    world = NightWorld.build(cfg, 1)
    real = world.rpc_race
    desk = Desk(cfg, world, Workspace.open(tmp_path, cfg.session.session_start_utc))
    first_fill: list[float] = []
    real_buy = desk._buy

    def buy(ticket, snap, dep):
        first_fill.append(snap.ts)
        return real_buy(ticket, snap, dep)

    def rpc(ts):
        if first_fill and ts > first_fill[0]:
            return [RpcReading("a", 2000, 0.3), RpcReading("b", 2000, 0.3)]
        return real(ts)

    desk._buy, world.rpc_race = buy, rpc
    r = desk.run_night(0)
    assert first_fill, "seed produced no fill; pick another"
    assert r.trip_pauses >= 1
    assert all(t["opened_ts"] <= first_fill[0] for t in r.trades)
    assert all(not t["still_open"] for t in r.trades)
    managed = [t for t in r.trades if t["closed_ts"] > first_fill[0]]
    assert managed and managed[0]["exits"]


def test_kill_switch_closes_everything_and_only_operator_restarts(tmp_path, cfg):
    cfg.boss.kill_switch_pct = 0.005          # trip it on the first wobble
    [r] = run_nights(cfg, tmp_path, nights=1)
    assert r.status == "halted" and "kill switch" in r.why
    assert all(not t["still_open"] for t in r.trades)
    again = run_nights(cfg, tmp_path, nights=1)
    assert again[0].status == "refused"
    restarted = run_nights(cfg, tmp_path, nights=1, operator="sam")
    assert restarted[0].status in ("ok", "halted")
    restarts = [p for p in (tmp_path / "PLAYBOOK").glob("*restart*")]
    assert restarts and "OPERATOR:sam" in restarts[0].read_text()


def test_same_seed_same_night(tmp_path, cfg):
    a = run_nights(cfg, tmp_path / "a", nights=2)
    b = run_nights(cfg, tmp_path / "b", nights=2)
    assert [(x.pnl, x.funnel, len(x.trades)) for x in a] == \
        [(x.pnl, x.funnel, len(x.trades)) for x in b]
