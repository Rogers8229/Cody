"""Bear layer 9, the BLOCK0 CHECK: one test per dodge the article predicts,
plus a real bundled launch captured from Solana mainnet."""
import json
from pathlib import Path

import pytest

from cody.config import NightConfig
from cody.night.block0 import (
    analyze_block0,
    find_funder,
    gather_block0_evidence,
    holdings_from_report,
    infer_pool_owners,
    parse_early_tx,
)
from cody.night.feeds import parse_rugcheck
from cody.night.http import FeedError
from cody.night.models import Block0Evidence, EarlyTx, Status

FIX = Path(__file__).parent / "fixtures" / "night"
SUPPLY = 10**15  # 1B tokens, 6 decimals, like every pump.fun launch
PCT = SUPPLY // 100
MINT = "MINTpump"
CREATOR = "CREATOR"
CURVE = "CURVE"
S0 = 1000


def tx(sig, slot, credits, signers=None, create=False, debits=None, failed=False):
    signers = tuple(signers or [next(iter(credits), "X")])
    return EarlyTx(sig, slot, signers[0], signers, create, failed,
                   dict(credits), dict(debits or {}))


def create_tx(dev_buy_pct=2, extra=None, signers=None):
    credits = {CURVE: SUPPLY - dev_buy_pct * PCT, CREATOR: dev_buy_pct * PCT}
    credits.update(extra or {})
    return tx("create", S0, credits, signers or [CREATOR, MINT], create=True)


def buy(sig, slot, wallet, pct):
    return tx(sig, slot, {wallet: int(pct * PCT)}, [wallet],
              debits={CURVE: int(pct * PCT)})


def evidence(txs, funders=None, holdings="bought", creator_funder=None):
    ev = Block0Evidence(mint=MINT, creator=CREATOR, creation_slot=S0,
                        supply_raw=SUPPLY, pool_owners={CURVE}, early_txs=txs,
                        funders=funders or {}, creator_funder=creator_funder)
    if holdings != "bought":
        ev.holdings_pct = holdings
        ev.smallest_listed_pct = 0.0
    return ev


CFG = NightConfig()


def test_clean_launch_passes():
    txs = [create_tx(dev_buy_pct=2)]
    txs += [buy(f"b{i}", S0 + 1 + i % 3, f"W{i}", 1.0) for i in range(8)]
    funders = {f"W{i}": f"FUNDER{i}" for i in range(8)}
    res = analyze_block0(evidence(txs, funders), CFG)
    assert res.status is Status.PASS, res.reason
    assert res.metrics["early_bought_pct"] == pytest.approx(0.10)
    assert res.metrics["linked_held_pct"] == pytest.approx(0.02)


def test_dodge1_bundle_moved_to_block_one():
    """'Buy one block later. The fee only covers block 0.'"""
    bundle = tx("bundle", S0 + 1, {f"B{i}": 2 * PCT for i in range(5)},
                signers=[f"B{i}" for i in range(5)])
    res = analyze_block0(evidence([create_tx(), bundle]), CFG)
    assert res.status is Status.FAIL
    assert "one transaction to 5 wallets (block +1" in res.reason


def test_dodge1_buys_after_block_three_are_outside_the_window():
    late = tx("late", S0 + 4, {f"B{i}": 2 * PCT for i in range(5)},
              signers=[f"B{i}" for i in range(5)])
    res = analyze_block0(evidence([create_tx(), late]), CFG)
    assert res.status is Status.PASS


def test_dodge2_route_buys_through_the_exempt_creator_wallet():
    """'Route buys through the creator wallet. It's exempt.'"""
    res = analyze_block0(evidence([create_tx(dev_buy_pct=15)]), CFG)
    assert res.status is Status.FAIL
    assert "creator and 0 wallets tied to it hold 15.0%" in res.reason


def test_dodge3_eat_the_fee_and_dump_still_shows_the_bundle():
    """'Eat the fee and dump harder.' Even after the dump, the first buys
    were one transaction to many wallets."""
    bundle = tx("bundle", S0, {f"B{i}": 3 * PCT for i in range(8)},
                signers=[CREATOR] + [f"B{i}" for i in range(8)])
    sold = {f"B{i}": 0.0 for i in range(8)} | {CREATOR: 0.0}
    res = analyze_block0(evidence([create_tx(), bundle], holdings=sold), CFG)
    assert res.status is Status.FAIL
    assert "one transaction to 8 wallets" in res.reason


def test_dodge5_fresh_wallets_funded_by_the_creator():
    """'Fresh wallets funded by the creator. Looks organic. Isn't.'"""
    txs = [create_tx(dev_buy_pct=1)]
    txs += [buy(f"b{i}", S0 + 1 + i % 2, f"F{i}", 2.5) for i in range(4)]
    funders = {f"F{i}": CREATOR for i in range(4)}
    res = analyze_block0(evidence(txs, funders), CFG)
    assert res.status is Status.FAIL
    assert "creator and 4 wallets tied to it hold 11.0%" in res.reason


def test_dodge5_wallets_funded_by_the_creators_own_funder():
    txs = [create_tx(dev_buy_pct=1)]
    txs += [buy(f"b{i}", S0 + 2, f"F{i}", 3.5) for i in range(3)]
    funders = {f"F{i}": "SOURCE" for i in range(3)}
    res = analyze_block0(evidence(txs, funders, creator_funder="SOURCE"), CFG)
    assert res.status is Status.FAIL
    assert res.metrics["linked_wallets"] == 4


def test_one_funder_behind_three_early_buyers_is_a_cluster():
    txs = [create_tx(dev_buy_pct=1)]
    txs += [buy(f"b{i}", S0 + 1, f"F{i}", 4.0) for i in range(3)]
    funders = {f"F{i}": "HIDDEN" for i in range(3)}
    res = analyze_block0(evidence(txs, funders), CFG)
    assert res.status is Status.FAIL
    assert res.metrics["funder_clusters"] == {"HIDDEN": 3}


def test_linked_wallets_that_already_sold_do_not_count_as_holding():
    txs = [create_tx(dev_buy_pct=1)]
    txs += [buy(f"b{i}", S0 + 1, f"F{i}", 4.0) for i in range(3)]
    funders = {f"F{i}": CREATOR for i in range(3)}
    holdings = {CREATOR: 0.0, "F0": 0.0, "F1": 0.0, "F2": 0.0}
    res = analyze_block0(evidence(txs, funders, holdings=holdings), CFG)
    assert res.status is Status.PASS
    assert res.metrics["holdings_source"] == "current holdings"


def test_without_holdings_data_assume_nobody_sold():
    txs = [create_tx(dev_buy_pct=12)]
    res = analyze_block0(evidence(txs), CFG)
    assert res.metrics["holdings_source"].startswith("early buys")
    assert res.status is Status.FAIL


def test_the_x_threshold_is_yours_to_set():
    txs = [create_tx(dev_buy_pct=8)]
    assert analyze_block0(evidence(txs), CFG).status is Status.PASS
    strict = NightConfig(block0_max_linked_pct=0.05)
    assert analyze_block0(evidence(txs), strict).status is Status.FAIL


def test_if_it_cant_be_checked_it_fails_as_unverified():
    ev = evidence([create_tx()])
    ev.complete = False
    ev.problems.append("rpc: HTTP 429")
    res = analyze_block0(ev, CFG)
    assert res.status is Status.UNVERIFIED
    assert res.reason == "unverified: rpc: HTTP 429"
    assert not res.passed


def test_failed_transactions_are_ignored():
    bad = tx("bad", S0, {f"B{i}": 5 * PCT for i in range(5)},
             signers=["B0"], failed=True)
    assert analyze_block0(evidence([create_tx(), bad]), CFG).passed


def test_bonding_curve_is_inferred_not_counted_as_a_buyer():
    txs = [create_tx()] + [buy(f"b{i}", S0 + 1, f"W{i}", 0.5) for i in range(4)]
    assert infer_pool_owners(txs, SUPPLY) == {CURVE}


# ---------------------------------------------------------------------------
# Real data: a bundled launch captured from Solana mainnet on 2026-12-07
# ---------------------------------------------------------------------------
def _real_evidence():
    data = json.loads((FIX / "rpc_bundled_launch.json").read_text())
    rug = parse_rugcheck(json.loads((FIX / "rugcheck_copycat_bundled.json").read_text()))
    txs = [parse_early_tx(sig, t, data["mint"])
           for sig, t in data["transactions"].items()]
    ev = Block0Evidence(mint=data["mint"], creator=rug.creator,
                        creation_slot=min(t.slot for t in txs),
                        supply_raw=rug.supply_raw,
                        pool_owners=set(rug.pool_owners), early_txs=txs)
    ev.holdings_pct, ev.smallest_listed_pct = holdings_from_report(rug)
    return ev


def test_real_bundled_launch_fails_all_three_ways():
    res = analyze_block0(_real_evidence(), CFG)
    assert res.status is Status.FAIL
    assert "one transaction to 6 wallets (block +0" in res.reason
    assert "creator and 3 wallets tied to it" in res.reason
    assert res.metrics["early_bought_pct"] == pytest.approx(0.462, abs=0.001)


def test_real_create_transaction_is_detected():
    ev = _real_evidence()
    creates = [t for t in ev.early_txs if t.is_create]
    assert len(creates) == 1
    assert creates[0].fee_payer == "G5GU6BfwvRXfsNfvUX1Fsa1LS2Z3aXFmqt4TFaog59Db"


def test_funder_found_through_the_wrapped_sol_close_trick():
    data = json.loads((FIX / "rpc_creator_first_tx.json").read_text())
    funder = find_funder(data, "G5GU6BfwvRXfsNfvUX1Fsa1LS2Z3aXFmqt4TFaog59Db")
    assert funder == "2mWHe9jZj6BnpmCEjKbtvdCzLr3FjWKQ9ruBMVBaD8t9"


# ---------------------------------------------------------------------------
# Gathering, with a fake chain
# ---------------------------------------------------------------------------
def _rpc_tx(slot, credits, signers, create=False, debits=None):
    keys = [{"pubkey": s, "signer": True} for s in signers]
    pre, post = [], []
    for i, (owner, amount) in enumerate({**credits, **(debits or {})}.items()):
        before = (debits or {}).get(owner, 0)
        after = credits.get(owner, 0) if owner in credits else 0
        pre.append({"accountIndex": 100 + i, "mint": MINT, "owner": owner,
                    "uiTokenAmount": {"amount": str(before)}})
        post.append({"accountIndex": 100 + i, "mint": MINT, "owner": owner,
                     "uiTokenAmount": {"amount": str(after)}})
    return {"slot": slot, "meta": {
        "err": None, "preTokenBalances": pre, "postTokenBalances": post,
        "preBalances": [], "postBalances": [],
        "logMessages": ["Program log: Instruction: Create"] if create else []},
        "transaction": {"message": {"accountKeys": keys}}}


class FakeRpc:
    def __init__(self, sigs, txs, wallet_sigs=None, fail=False):
        self.sigs, self.txs, self.wallet_sigs = sigs, txs, wallet_sigs or {}
        self.fail = fail
        self.calls = 0

    def signatures(self, address, limit=1000, before=None):
        self.calls += 1
        if self.fail:
            raise FeedError("api.mainnet-beta.solana.com: HTTP 429")
        if address == MINT:
            return self.sigs[:limit]
        return self.wallet_sigs.get(address, [])[:limit]

    def transaction(self, sig):
        self.calls += 1
        return self.txs.get(sig)

    def call(self, method, params):
        return {"value": {"amount": str(SUPPLY)}}


def test_gather_reads_block_zero_and_finds_the_creator():
    txs = {
        "s_create": _rpc_tx(S0, {CURVE: SUPPLY - 2 * PCT, CREATOR: 2 * PCT},
                            [CREATOR, MINT], create=True),
        "s_buy": _rpc_tx(S0 + 1, {"W1": PCT}, ["W1"], debits={CURVE: PCT}),
    }
    sigs = [{"signature": "s_later", "slot": S0 + 50, "err": None},
            {"signature": "s_buy", "slot": S0 + 1, "err": None},
            {"signature": "s_create", "slot": S0, "err": None}]
    rpc = FakeRpc(sigs, txs)
    ev = gather_block0_evidence(rpc, MINT, CFG)
    assert ev.complete, ev.problems
    assert ev.creator == CREATOR
    assert ev.creation_slot == S0
    assert len(ev.early_txs) == 2
    assert CURVE in ev.pool_owners
    assert analyze_block0(ev, CFG).passed


def test_gather_turns_api_failure_into_unverified():
    ev = gather_block0_evidence(FakeRpc([], {}, fail=True), MINT, CFG)
    assert not ev.complete
    assert analyze_block0(ev, CFG).status is Status.UNVERIFIED


def test_gather_gives_up_when_block_zero_is_too_far_back():
    many = [{"signature": f"s{i}", "slot": S0 + 5000 - i, "err": None}
            for i in range(1000)]
    cfg = NightConfig(block0_max_pages=2)
    ev = gather_block0_evidence(FakeRpc(many, {}), MINT, cfg)
    assert not ev.complete
    assert "out of reach" in ev.problems[0]


def test_holdings_exclude_pools_and_include_the_creator():
    rug = parse_rugcheck(json.loads((FIX / "rugcheck_copycat_bundled.json").read_text()))
    held, floor = holdings_from_report(rug)
    assert not set(held) & set(rug.pool_owners)
    assert held[rug.creator] == pytest.approx(0.1109, abs=0.0001)
    assert floor > 0


# ---------------------------------------------------------------------------
# Busy coins: block 0 through the pump.fun bonding curve
# ---------------------------------------------------------------------------
FIGHT = "7HKSnZNt2sygiBJ4FijmafBcBv4cPGHZqBjJ9cKvpump"
FIGHT_CURVE = "BxW7PJST93NrxMCsJHajvtCwpw78wyvrQ7qVZEfEyS1L"


def test_bonding_curve_address_matches_the_chain():
    from cody.night.solana_keys import b58decode, b58encode, pump_bonding_curve
    assert pump_bonding_curve(FIGHT) == FIGHT_CURVE
    assert pump_bonding_curve("8XhWDbnCNTJ95trNNzhNVKpP1onvZrdGD1Thr6Atpump") == \
        "7tLzjLbmmpeJ7Uux2AdqYuE1L81FJXKcjUhoeGsiwe2a"
    assert pump_bonding_curve("not-a-key!") is None
    sol = "So11111111111111111111111111111111111111112"
    assert b58encode(b58decode(sol)) == sol


class BusyCoinRpc:
    """The coin's own history is endless; its bonding curve's is short."""

    def __init__(self):
        data = json.loads((FIX / "rpc_bundled_launch.json").read_text())
        self.curve_sigs = list(reversed(sorted(
            data["oldest_signatures"], key=lambda s: s["slot"])))
        self.txs = data["transactions"]
        self.mint_pages = 0

    def signatures(self, address, limit=1000, before=None):
        if address == FIGHT:
            self.mint_pages += 1
            return [{"signature": f"x{self.mint_pages}-{i}", "slot": 10**9 - i,
                     "err": None} for i in range(limit)]
        if address == FIGHT_CURVE:
            return self.curve_sigs[:limit]
        return []  # buyers' wallets: fresh, funder unknown

    def transaction(self, sig):
        return self.txs.get(sig)

    def call(self, method, params):
        return {"value": {"amount": str(SUPPLY)}}


def test_busy_coin_is_read_through_its_bonding_curve():
    rug = parse_rugcheck(json.loads((FIX / "rugcheck_copycat_bundled.json").read_text()))
    rpc = BusyCoinRpc()
    ev = gather_block0_evidence(rpc, FIGHT, NightConfig(block0_max_pages=3), rug)
    assert ev.complete, ev.problems
    assert rpc.mint_pages == 0  # never had to page through the busy history
    res = analyze_block0(ev, CFG)
    assert res.status is Status.FAIL
    assert "one transaction to 6 wallets (block +0" in res.reason


def test_creator_who_buys_out_the_curve_is_not_mistaken_for_the_curve():
    """Seen live on 2026-12-07: the creator bought 79.4% in the create
    transaction and the curve kept 20.7%. A signer is a person, never a pool."""
    create = tx("create", S0, {CURVE: int(20.7 * PCT), CREATOR: int(79.3 * PCT)},
                [CREATOR, MINT], create=True)
    assert infer_pool_owners([create], SUPPLY) == set()
    res = analyze_block0(evidence([create]), CFG)
    assert res.status is Status.FAIL
    assert "creator and 0 wallets tied to it hold 79.3%" in res.reason


def test_block_zero_starts_at_the_create_transaction():
    """Snipers' failed transactions can hit the curve address a slot or two
    before the coin exists; the window must start at the create."""
    early_fail = {"signature": "f1", "slot": S0 - 2, "err": {"x": 1}}
    txs = {
        "s_create": _rpc_tx(S0, {CURVE: SUPPLY - PCT, CREATOR: PCT},
                            [CREATOR, MINT], create=True),
        "s_bundle": _rpc_tx(S0 + 3, {f"B{i}": 2 * PCT for i in range(4)},
                            [f"B{i}" for i in range(4)],
                            debits={CURVE: 8 * PCT}),
    }
    sigs = [{"signature": "s_bundle", "slot": S0 + 3, "err": None},
            {"signature": "s_create", "slot": S0, "err": None}, early_fail]
    ev = gather_block0_evidence(FakeRpc(sigs, txs), MINT, CFG)
    assert ev.complete, ev.problems
    assert ev.creation_slot == S0
    res = analyze_block0(ev, CFG)
    assert res.status is Status.FAIL  # the bundle at block +3 is inside the window
    assert "block +3" in res.reason
