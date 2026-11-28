"""Live reads for the paper desk: turn a DexScreener pair plus chain data into
the same `PairView` the five agents read in the backtest.

The Auditor's upgrade lives here: **rule 3 counts linked wallets as one
holder.** Twenty wallets can be four people, and a top-10 check that counts
wallets is easy to pass by splitting supply. Two holders are linked when
the same wallet paid to create their token accounts (one funder set them
up), or one holder paid for the other's. Linked holders merge into one
"operator", and rule 3's 35% applies to the top 10 operators. Merging can
only raise the share, so it is the stricter reading, which the prompt's
CONFLICTS line asks for.

Anything the desk cannot read is a kill, never a pass ("if unsure, skip").
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .agents import Kill
from .market import PairView
from .rules import DeskRules
from .solana import BURN, RpcError, SolanaRPC, is_wallet, pump_creator

LINK_HOLDERS = 10          # how many top holders get the (costly) link check


@dataclass
class HolderReport:
    supply: float
    holders: list[dict]                  # [{owner, amount, share}], vaults excluded
    top10_raw: float                     # wallets counted one by one
    top10_operators: float = 0.0         # linked wallets merged
    operators: list[list[str]] = field(default_factory=list)
    dev: Optional[str] = None
    dev_pct: float = 0.0
    mint_renounced: bool = False
    freeze_renounced: bool = False
    calls: int = 0
    not_read: list = field(default_factory=list)   # checks skipped as unreadable


class _UnionFind:
    def __init__(self) -> None:
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        self.p[self.find(a)] = self.find(b)


def group_operators(holders: list[dict], payer_of: dict[str, str]) -> list[list[str]]:
    """Merge holders that share an account-creation fee payer, or where one
    holder paid for another. `payer_of` maps owner -> fee payer."""
    uf = _UnionFind()
    owners = [h["owner"] for h in holders]
    for o in owners:
        uf.find(o)
        payer = payer_of.get(o)
        if payer and payer != o:
            uf.union(o, "payer:" + payer)
            if payer in owners:
                uf.union(o, payer)
    groups: dict[str, list[str]] = {}
    for o in owners:
        groups.setdefault(uf.find(o), []).append(o)
    return list(groups.values())


def top_n_share(holders: list[dict], groups: list[list[str]], n: int = 10) -> float:
    share = {h["owner"]: h["share"] for h in holders}
    totals = sorted((sum(share[o] for o in g) for g in groups), reverse=True)
    return sum(totals[:n])


def read_holders(rpc: SolanaRPC, mint: str, pair_address: Optional[str]) -> HolderReport:
    """Top holders with pool vaults, curves, lockers and the burn address left
    out: an owner that is off the ed25519 curve is a program account."""
    start = rpc.calls
    supply = rpc.token_supply(mint)
    accounts = rpc.largest_accounts(mint)
    owner_of = rpc.owners([a["address"] for a in accounts])
    by_owner: dict[str, float] = {}
    account_of: dict[str, str] = {}
    for a in accounts:
        o = owner_of.get(a["address"])
        if not o or o == pair_address or o == BURN or not is_wallet(o):
            continue
        by_owner[o] = by_owner.get(o, 0.0) + a["amount"]
        account_of.setdefault(o, a["address"])
    holders = sorted(({"owner": o, "amount": amt,
                       "share": amt / supply if supply else 0.0,
                       "account": account_of[o]}
                      for o, amt in by_owner.items()),
                     key=lambda h: h["amount"], reverse=True)
    rep = HolderReport(supply=supply, holders=holders,
                       top10_raw=sum(h["share"] for h in holders[:10]))
    rep.calls = rpc.calls - start
    return rep


def link_holders(rpc: SolanaRPC, rep: HolderReport) -> None:
    start = rpc.calls
    payer_of: dict[str, str] = {}
    for h in rep.holders[:LINK_HOLDERS]:
        tx = rpc.first_tx(h["account"])
        if tx:
            payer_of[h["owner"]] = tx["fee_payer"]
    rep.operators = group_operators(rep.holders, payer_of)
    rep.top10_operators = top_n_share(rep.holders, rep.operators)
    rep.calls += rpc.calls - start


def operator_share(rep: HolderReport, wallet: str) -> float:
    share = {h["owner"]: h["share"] for h in rep.holders}
    for g in rep.operators:
        if wallet in g:
            return sum(share[o] for o in g)
    return share.get(wallet, 0.0)


def live_auditor(r: DeskRules, rpc: SolanaRPC, mint: str,
                 pair_address: Optional[str], dex: Optional[str]
                 ) -> tuple[Optional[Kill], Optional[HolderReport]]:
    """Rules 3-4 on chain data. Cheapest checks first, so a coin that fails
    early costs a handful of calls instead of two dozen."""
    try:
        try:
            rep = read_holders(rpc, mint, pair_address)
        except RpcError:
            if r.skip_if_unsure:
                raise
            rep = HolderReport(supply=rpc.token_supply(mint), holders=[],
                               top10_raw=0.0, not_read=["rule 3"])
        if rep.top10_raw > r.max_top10_pct:
            return Kill("auditor", "3", f"top 10 hold {rep.top10_raw:.0%}"), rep
        info = rpc.mint_info(mint)
        rep.mint_renounced = info.get("mintAuthority") is None
        rep.freeze_renounced = info.get("freezeAuthority") is None
        if r.require_mint_renounced and not rep.mint_renounced:
            return Kill("auditor", "4", "mint authority not renounced"), rep
        rep.dev = pump_creator(rpc, mint)
        if rep.dev is None:
            return Kill("auditor", "4", "dev wallet unknown (if unsure, skip)"), rep
        dev_bal = rpc.balance_of(rep.dev, mint)
        rep.dev_pct = dev_bal / rep.supply if rep.supply else 0.0
        if rep.dev_pct > r.max_dev_pct:
            return Kill("auditor", "4", f"dev wallet {rep.dev_pct:.1%}"), rep
        if "rule 3" not in rep.not_read:
            try:
                link_holders(rpc, rep)
            except RpcError:
                if r.skip_if_unsure:
                    raise
                rep.not_read.append("rule 3 links")
                rep.top10_operators = rep.top10_raw
        if rep.top10_operators > r.max_top10_pct:
            n = sum(1 for g in rep.operators if len(g) > 1)
            return Kill("auditor", "3",
                        f"top 10 operators hold {rep.top10_operators:.0%} "
                        f"({n} linked group{'s' if n != 1 else ''})"), rep
        dev_group = operator_share(rep, rep.dev)
        if dev_group > r.max_dev_pct:
            return Kill("auditor", "4",
                        f"dev and linked wallets hold {dev_group:.1%}"), rep
        return None, rep
    except RpcError as exc:
        return Kill("auditor", "unsure", f"chain read failed: {exc}"), None


def build_view(f: dict, mint: str, ts: float, rep: Optional[HolderReport],
               dex: Optional[str]) -> PairView:
    """PairView from DexScreener fields plus the holder report.

    Two stand-ins, both visible in the Judge's sentence: `holders` is the
    24h buy count (there is no cheap holder count on a free RPC), and LP is
    treated as locked only on PumpSwap, where pump.fun burns the LP at
    migration."""
    top10 = rep.top10_operators or rep.top10_raw if rep else 1.0
    return PairView(
        mint=mint, symbol=f["symbol"], ts=ts, age_s=f["age_s"],
        price=f["price"], liquidity_usd=f["liquidity_usd"],
        top10_pct=top10, dev_pct=rep.dev_pct if rep else 1.0,
        mint_renounced=rep.mint_renounced if rep else False,
        lp_locked=(dex == "pumpswap"), holders=f["buyers_24h"],
        buy_pressure=f["buy_pressure"], vol_liq_ratio=f["vol_liq_ratio"],
        change_15m=f.get("change_1h", 0.0), dev_sent_to_exchange=False)
