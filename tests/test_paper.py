"""Paper desk on canned data: no network. Fakes stand in for DexScreener and RPC."""
import json

import pytest

from cody.desk import DeskRules
from cody.desk.live import group_operators, live_auditor, top_n_share
from cody.desk.paper import PaperDesk
from cody.desk.solana import (RpcError, b58decode, b58encode,
                              bonding_curve_address, find_program_address,
                              is_on_curve, is_wallet)

WALLETS = [b58encode(bytes([i]) * 32) for i in range(1, 30)]
WALLETS = [w for w in WALLETS if is_wallet(w)]
VAULT = find_program_address([b"vault"], "11111111111111111111111111111111")[0]
DEV = WALLETS[0]
MINT = "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAApump"
PAIR = "PairAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOW = 1_800_000_000.0


def ds_pair(price=1.0, liq=50_000, age_s=1800, buys=300, sells=100, vol=150_000):
    return {"chainId": "solana", "dexId": "pumpswap", "pairAddress": PAIR,
            "baseToken": {"address": MINT, "symbol": "TEST"},
            "priceUsd": str(price), "liquidity": {"usd": liq},
            "pairCreatedAt": (NOW - age_s) * 1000,
            "txns": {"h1": {"buys": buys, "sells": sells},
                     "h24": {"buys": 3000, "sells": 1000}},
            "volume": {"h1": vol}, "priceChange": {"h1": 5}}


class FakeDex:
    def __init__(self, pair):
        self.pair = pair
        self.tokens = [MINT]

    def new_solana_tokens(self):
        return self.tokens

    def pairs_for_tokens(self, tokens):
        return [self.pair]

    def pairs(self, addrs):
        return [self.pair]


class FakeRPC:
    """Holders: a pool vault with 50%, then wallets. `payers` links them."""

    def __init__(self, shares, payers=None, dev_bal=10_000_000.0,
                 mint_authority=None):
        self.shares = shares
        self.payers = payers or {}
        self.dev_bal = dev_bal
        self.mint_authority = mint_authority
        self.calls = 0
        self.fail = False

    def _c(self):
        self.calls += 1
        if self.fail:
            raise RpcError("down")

    def token_supply(self, mint):
        self._c()
        return 1e9

    def largest_accounts(self, mint):
        self._c()
        rows = [{"address": "acct-vault", "amount": 5e8}]
        rows += [{"address": f"acct-{w}", "amount": s * 1e9}
                 for w, s in self.shares.items()]
        return rows

    def owners(self, accounts):
        self._c()
        return {a: (VAULT if a == "acct-vault" else a[5:]) for a in accounts}

    def mint_info(self, mint):
        self._c()
        return {"mintAuthority": self.mint_authority, "freezeAuthority": None}

    def account_data(self, address):
        self._c()
        return b"\0" * 49 + b58decode(DEV) + b"\0" * 8

    def balance_of(self, owner, mint):
        self._c()
        return self.dev_bal

    def first_tx(self, account):
        self._c()
        owner = account[5:]
        return {"fee_payer": self.payers.get(owner, owner), "slot": 1,
                "signature": "s", "complete": True}


def spread(n=12, each=0.02):
    return {w: each for w in WALLETS[1:n + 1]}


R = DeskRules()


# --- solana helpers ---------------------------------------------------------
def test_base58_roundtrip_and_curve():
    raw = bytes(range(32))
    assert b58decode(b58encode(raw)) == raw
    assert b58decode("11") == b"\0\0"
    pda, _ = find_program_address([b"x"], "11111111111111111111111111111111")
    assert not is_on_curve(b58decode(pda))      # a PDA is never a wallet


def test_known_pump_pda():
    # derived independently on a live token during development
    assert bonding_curve_address("28GQ3Mg66RGTA47jVvukvdfhKXgrYJ7rRF4zoNhipump") \
        == "43p4jrHUxy8zn32GcwxbaEE3U8RDwgiQZxeGUAhdBMXd"


# --- the Auditor upgrade: linked wallets count as one holder ----------------
def test_group_operators_merges_shared_funder():
    holders = [{"owner": w, "share": 0.05} for w in "ABCD"]
    groups = group_operators(holders, {"A": "X", "B": "X", "C": "C", "D": "A"})
    as_sets = sorted(sorted(g) for g in groups)
    assert as_sets == [["A", "B", "D"], ["C"]]
    assert top_n_share(holders, groups, 1) == pytest.approx(0.15)


def test_pool_vault_is_not_a_holder():
    rpc = FakeRPC(spread(12, 0.02))
    kill, rep = live_auditor(R, rpc, MINT, PAIR, "pumpswap")
    assert kill is None
    assert all(h["owner"] != VAULT for h in rep.holders)
    assert rep.top10_raw == pytest.approx(0.20)


def test_rule3_raw_kill():
    kill, _ = live_auditor(R, FakeRPC(spread(10, 0.04)), MINT, PAIR, "pumpswap")
    assert kill.rule == "3" and "top 10 hold 40%" in kill.reason


def test_rule3_catches_split_supply():
    # 20 wallets at 3% look like 30% for the top 10, but one funder made them
    shares = spread(20, 0.03)
    payers = {w: "FUNDER" for w in list(shares)[:10]}
    kill, rep = live_auditor(R, FakeRPC(shares, payers), MINT, PAIR, "pumpswap")
    assert rep.top10_raw == pytest.approx(0.30)
    assert kill.rule == "3" and "operators" in kill.reason


def test_rule4_mint_and_dev():
    k, _ = live_auditor(R, FakeRPC(spread(), mint_authority="X"), MINT, PAIR, "x")
    assert k.rule == "4" and "mint" in k.reason
    k, _ = live_auditor(R, FakeRPC(spread(), dev_bal=6e7), MINT, PAIR, "x")
    assert k.rule == "4" and "dev wallet 6.0%" in k.reason


def test_unreadable_chain_is_a_kill_not_a_pass():
    rpc = FakeRPC(spread())
    rpc.fail = True
    k, _ = live_auditor(R, rpc, MINT, PAIR, "pumpswap")
    assert k.rule == "unsure"


# --- the paper loop ----------------------------------------------------------
def make_desk(tmp_path, pair=None, rpc=None, clock=None):
    clock = clock or {"t": NOW}
    d = PaperDesk(rules=R, out=tmp_path, dex=FakeDex(pair or ds_pair()),
                  rpc=rpc or FakeRPC(spread()), now=lambda: clock["t"],
                  echo=lambda s: None)
    return d, clock


def test_enters_with_stop_and_4pct_size(tmp_path):
    d, _ = make_desk(tmp_path)
    d.tick()
    assert d.s.funnel["trades"] == 1
    pos = d.s.positions[MINT]
    assert pos["cost_usd"] == pytest.approx(4.0)
    assert pos["stop_price"] == pytest.approx(pos["entry_price"] * 0.75)
    log = (tmp_path / "desk_log.txt").read_text()
    assert "TRADE" in log and "stop" in log and "size $4.00" in log


def test_rule1_and_rule2_on_live_fields(tmp_path):
    d, _ = make_desk(tmp_path, pair=ds_pair(liq=5_000))
    d.tick()
    assert "KILL  rule 1" in (tmp_path / "desk_log.txt").read_text()
    d2, _ = make_desk(tmp_path / "b", pair=ds_pair(age_s=7 * 3600))
    d2.tick()
    assert "KILL  rule 2" in (tmp_path / "b" / "desk_log.txt").read_text()


def test_each_coin_read_once(tmp_path):
    d, _ = make_desk(tmp_path)
    d.tick()
    d.tick()
    assert d.s.funnel["scanned"] == 1


def test_rule7_dev_balance_drop_sells_everything(tmp_path):
    rpc = FakeRPC(spread())
    d, clock = make_desk(tmp_path, rpc=rpc)
    d.tick()
    rpc.dev_bal *= 0.5
    d.dex.pair = ds_pair(price=1.3)
    clock["t"] += 30
    d.tick(discover=False)
    assert not d.s.positions
    assert "rule 7" in d.s.trades[0]["causes"]
    assert "rule 7" in (tmp_path / "trades.csv").read_text()


def test_stop_and_no_reentry(tmp_path):
    d, clock = make_desk(tmp_path)
    d.tick()
    d.dex.pair = ds_pair(price=0.7)
    clock["t"] += 30
    d.tick(discover=False)
    assert MINT in d.s.stopped_out and not d.s.positions


def test_ladder_takes_half_at_double(tmp_path):
    d, clock = make_desk(tmp_path)
    d.tick()
    d.dex.pair = ds_pair(price=2.2)
    clock["t"] += 30
    d.tick(discover=False)
    pos = d.s.positions[MINT]
    assert pos["tp1_done"] and pos["qty"] == pytest.approx(pos["qty0"] * 0.5)


def test_state_survives_restart(tmp_path):
    d, clock = make_desk(tmp_path)
    d.tick()
    d2, _ = make_desk(tmp_path, clock=clock)
    assert MINT in d2.s.positions and d2.s.cash == pytest.approx(d.s.cash)
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["funnel"]["trades"] == 1


def test_daily_stop(tmp_path):
    d, clock = make_desk(tmp_path)
    d.tick()
    d.s.day_open = d.equity() / 0.85       # pretend the day is down 15%
    clock["t"] += 30
    d.dex.tokens = []
    d.tick()
    assert d.s.halted
    assert "HALT" in (tmp_path / "desk_log.txt").read_text()


def test_reports_at_0800_and_2000_utc(tmp_path):
    from datetime import datetime, timezone
    t0 = datetime(2026, 12, 1, 7, 59, tzinfo=timezone.utc).timestamp()
    d, clock = make_desk(tmp_path, clock={"t": t0})
    d.dex.tokens = []
    d.tick()                         # sets the clock
    clock["t"] = t0 + 120            # 08:01
    d.tick()
    clock["t"] = t0 + 12 * 3600 + 60  # 20:00
    d.tick()
    lines = (tmp_path / "reports.txt").read_text().splitlines()
    assert [l[:16] for l in lines] == ["2026-12-01 08:00", "2026-12-01 20:00"]
    assert all("HONESTY:" in l for l in lines)


def test_loose_mode_logs_unread_instead_of_killing():
    from dataclasses import replace

    class NoHolders(FakeRPC):
        def largest_accounts(self, mint):
            raise RpcError("429")

    strict, _ = live_auditor(R, NoHolders(spread()), MINT, PAIR, "pumpswap")
    assert strict.rule == "unsure"
    loose = replace(R, skip_if_unsure=False)
    kill, rep = live_auditor(loose, NoHolders(spread()), MINT, PAIR, "pumpswap")
    assert kill is None and rep.not_read == ["rule 3"]


def test_loose_yaml_loads():
    r = DeskRules.load("config/desk-loose.yaml")
    assert r.min_liquidity_usd == 5000 and not r.skip_if_unsure
    assert r.position_pct == 0.04 and r.stop_pct == 0.25   # capital rules unchanged


# --- chain discovery: pump.fun migrations ------------------------------------
class FakeFeedRPC:
    def __init__(self):
        self.sigs = []          # newest first
        self.txs = {}

    def add(self, sig, mint, err=None):
        self.sigs.insert(0, {"signature": sig, "err": err})
        self.txs[sig] = {"meta": {"postTokenBalances": [
            {"mint": mint}, {"mint": "So11111111111111111111111111111111111111112"}]}}

    def call(self, method, params):
        if method == "getSignaturesForAddress":
            until = params[1].get("until")
            out = []
            for s in self.sigs:
                if s["signature"] == until:
                    break
                out.append(s)
            return out[:params[1]["limit"]]
        return self.txs[params[0]]


def test_migration_feed_reads_each_new_mint_once():
    from cody.desk.discovery import MigrationFeed

    rpc = FakeFeedRPC()
    rpc.add("s1", "MINT1")
    rpc.add("s2", "MINT1")          # Migrate + MigrateV2 touch the same mint
    rpc.add("s3", "MINT2", err={"x": 1})
    feed = MigrationFeed(rpc)
    assert feed.poll() == ["MINT1"]
    rpc.add("s4", "MINT3")
    assert feed.poll() == ["MINT3"]
    assert feed.poll() == []


def test_unlisted_pool_waits_then_is_killed(tmp_path):
    class LateDex(FakeDex):
        listed = False

        def pairs_for_tokens(self, tokens):
            return [self.pair] if self.listed else []

    clock = {"t": NOW}
    d = PaperDesk(rules=R, out=tmp_path, dex=LateDex(ds_pair()),
                  rpc=FakeRPC(spread()), now=lambda: clock["t"], echo=lambda s: None)
    d.tick()
    assert MINT in d.s.pending and not d.s.funnel.get("scanned")
    clock["t"] += 120
    d.dex.listed = True             # DexScreener catches up within the grace
    d.tick()
    assert d.s.funnel["trades"] == 1 and not d.s.pending

    d2 = PaperDesk(rules=R, out=tmp_path / "b", dex=LateDex(ds_pair()),
                   rpc=FakeRPC(spread()), now=lambda: clock["t"], echo=lambda s: None)
    d2.tick()
    clock["t"] += 301
    d2.tick()
    assert "no pool found" in (tmp_path / "b" / "desk_log.txt").read_text()


def test_paper_status_reads_the_book(tmp_path, capsys):
    from cody.cli import main

    d, _ = make_desk(tmp_path)
    d.tick()
    assert main(["paper-status", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "running" in out and "$TEST" in out and "trades 1" in out
    assert main(["paper-status", "--out", str(tmp_path / "none")]) == 1
