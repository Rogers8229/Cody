"""Bear layer 9: the BLOCK0 CHECK, from the article.

    9. BLOCK0 CHECK: how much supply was bought in the creation block and the
    next 3 blocks? How much of it sits with the creator wallet and wallets it
    funded? FAIL if the total is above [X]%. FAIL if the first buys were one
    transaction to many wallets. If it can't be checked, FAIL with
    "unverified".

``gather_block0_evidence`` reads the chain; ``analyze_block0`` is a pure
function of what was gathered, so every dodge the article predicts can be
tested without a network:

1. buy in block 1-2 instead of block 0   -> the window covers blocks 0..3
2. route buys through the creator wallet -> creator holdings count as linked
3. eat the fee and dump harder           -> one tx to many wallets fails
4. decoy launches                        -> Bear layer 7 (desk.py)
5. fresh wallets funded by the creator   -> funder tracing marks them linked
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Iterable, Optional

from ..config import NightConfig
from .feeds import SolanaRpc
from .http import FeedError
from .models import Block0Evidence, EarlyTx, LayerResult, RugReport, Status
from .solana_keys import pump_bonding_curve

LAYER = 9
NAME = "BLOCK0 CHECK"
_CREATE = re.compile(r"Instruction: Create(V\d+)?\s*$")


# ---------------------------------------------------------------------------
# Parsing one transaction
# ---------------------------------------------------------------------------
def _pubkeys(tx: dict) -> list[str]:
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    return [k.get("pubkey", "") if isinstance(k, dict) else str(k) for k in keys]


def _raw(balance: Optional[dict]) -> int:
    if not balance:
        return 0
    try:
        return int((balance.get("uiTokenAmount") or {}).get("amount") or 0)
    except (TypeError, ValueError):
        return 0


def parse_early_tx(signature: str, tx: dict, mint: str) -> EarlyTx:
    """Who received and who gave up ``mint`` tokens in one transaction."""
    meta = tx.get("meta") or {}
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    signers = tuple(k["pubkey"] for k in keys
                    if isinstance(k, dict) and k.get("signer") and k.get("pubkey"))
    pubkeys = _pubkeys(tx)
    pre = {b.get("accountIndex"): b for b in meta.get("preTokenBalances") or []
           if b.get("mint") == mint}
    post = {b.get("accountIndex"): b for b in meta.get("postTokenBalances") or []
            if b.get("mint") == mint}
    credits: Counter = Counter()
    debits: Counter = Counter()
    for idx in set(pre) | set(post):
        b_after, b_before = post.get(idx), pre.get(idx)
        owner = (b_after or b_before or {}).get("owner")
        if not owner:
            continue
        delta = _raw(b_after) - _raw(b_before)
        if delta > 0:
            credits[owner] += delta
        elif delta < 0:
            debits[owner] += -delta
    logs = meta.get("logMessages") or []
    return EarlyTx(
        signature=signature,
        slot=int(tx.get("slot") or 0),
        fee_payer=pubkeys[0] if pubkeys else "",
        signers=signers,
        is_create=any(_CREATE.search(line or "") for line in logs),
        failed=meta.get("err") is not None,
        credits=dict(credits),
        debits=dict(debits),
    )


def find_funder(tx: dict, wallet: str) -> Optional[str]:
    """The fee payer of a transaction that put SOL into ``wallet``.

    Works for plain transfers and for the wrapped-SOL close trick launchers
    use to hide a transfer: either way the wallet's SOL goes up and someone
    else paid for the transaction.
    """
    meta = tx.get("meta") or {}
    keys = _pubkeys(tx)
    if wallet not in keys:
        return None
    i = keys.index(wallet)
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    if i >= len(pre) or i >= len(post) or post[i] <= pre[i]:
        return None
    payer = keys[0]
    return payer if payer and payer != wallet else None


def infer_pool_owners(txs: Iterable[EarlyTx], supply_raw: int) -> set[str]:
    """The bonding curve receives most of the supply when the token is created
    and pays tokens out on every buy after. Neither is a buyer."""
    txs = [t for t in txs if not t.failed]
    pools: set[str] = set()
    for t in txs:
        if t.is_create and supply_raw > 0:
            for owner, amount in t.credits.items():
                # a curve is a program address and cannot sign; a creator who
                # buys out the whole curve at launch is a person, not a pool
                if amount > supply_raw * 0.5 and owner not in t.signers:
                    pools.add(owner)
    others = [t for t in txs if not t.is_create]
    if len(others) >= 2:
        paid_out = Counter(o for t in others for o in t.debits if o not in t.signers)
        for owner, n in paid_out.items():
            if n >= max(2, len(others) // 2):
                pools.add(owner)
    return pools


# ---------------------------------------------------------------------------
# Reading the chain
# ---------------------------------------------------------------------------
def wallet_funding(rpc: SolanaRpc, wallet: str, fresh_max_txs: int
                   ) -> tuple[bool, Optional[str]]:
    """(is the wallet fresh?, who funded it). Only fresh wallets are traced:
    a wallet with a long history was not made for this launch."""
    sigs = rpc.signatures(wallet, limit=fresh_max_txs + 1)
    if len(sigs) > fresh_max_txs:
        return False, None
    for s in list(reversed(sigs))[:3]:  # oldest first
        tx = rpc.transaction(s["signature"])
        if tx:
            funder = find_funder(tx, wallet)
            if funder:
                return True, funder
    return True, None


def oldest_signatures(rpc: SolanaRpc, address: str, max_pages: int
                      ) -> Optional[list[dict]]:
    """The oldest two pages of an address's history, or None if it is longer
    than ``max_pages`` pages (or empty)."""
    pages: list[list[dict]] = []
    before = None
    for _ in range(max_pages):
        page = rpc.signatures(address, limit=1000, before=before)
        if not page:
            break
        pages.append(page)
        if len(page) < 1000:
            break
        before = page[-1]["signature"]
    else:
        return None
    if not pages:
        return None
    return (pages[-2] if len(pages) > 1 else []) + pages[-1]


def launch_history_tail(rpc: SolanaRpc, mint: str, max_pages: int
                        ) -> tuple[list[dict], Optional[str]]:
    """Where the launch's first blocks can be read from, cheapest first.

    A pump.fun coin's bonding curve goes quiet when the coin graduates, so its
    history is short and starts at the creation block; a busy coin's own
    history can be too long to page back through. Coins from other launchpads
    have no pump.fun curve and fall through to the coin's own history.
    """
    for address in (pump_bonding_curve(mint), mint):
        if address:
            tail = oldest_signatures(rpc, address, max_pages)
            if tail:
                return tail, None
    return [], (f"more than {max_pages * 1000:,} transactions; block 0 is out "
                "of reach (a faster RPC with more pages would reach it)")


def holdings_from_report(rug: RugReport) -> tuple[dict[str, float], float]:
    """Current share of supply by owner, and the smallest share RugCheck lists
    (anyone it does not list holds less than that)."""
    held: dict[str, float] = {}
    for h in rug.top_holders:
        if h.owner not in rug.pool_owners:
            held[h.owner] = held.get(h.owner, 0.0) + h.pct
    if rug.creator and rug.creator_pct is not None:
        held[rug.creator] = max(held.get(rug.creator, 0.0), rug.creator_pct)
    listed = [h.pct for h in rug.top_holders]
    floor = min(listed) if len(listed) >= 10 else 0.0
    return held, floor


def gather_block0_evidence(rpc: SolanaRpc, mint: str, cfg: NightConfig,
                           rug: Optional[RugReport] = None,
                           pool_hints: Iterable[str] = ()) -> Block0Evidence:
    ev = Block0Evidence(
        mint=mint,
        creator=rug.creator if rug else None,
        creation_slot=None,
        supply_raw=rug.supply_raw if rug else 0,
        pool_owners=set(pool_hints) | set(rug.pool_owners if rug else ()),
    )
    try:
        tail, problem = launch_history_tail(rpc, mint, cfg.block0_max_pages)
        if problem:
            return _unverified(ev, problem)
        curve = pump_bonding_curve(mint)
        if curve:
            ev.pool_owners.add(curve)
        first = min(int(s["slot"]) for s in tail)

        def read(lo: int, hi: int) -> Optional[str]:
            sigs = sorted((s for s in tail if lo <= int(s["slot"]) <= hi),
                          key=lambda s: int(s["slot"]))
            if len(ev.early_txs) + len(sigs) > cfg.block0_max_early_txs:
                return (f"more than {cfg.block0_max_early_txs} transactions in "
                        f"the first {cfg.block0_slots + 1} blocks; too many to check")
            for s in sigs:
                if s.get("err") is not None:
                    ev.early_txs.append(EarlyTx(s["signature"], int(s["slot"]), "",
                                                (), False, True))
                    continue
                tx = rpc.transaction(s["signature"])
                if not tx:
                    return f"transaction {s['signature'][:8]} unavailable"
                ev.early_txs.append(parse_early_tx(s["signature"], tx, mint))
            return None

        problem = read(first, first + cfg.block0_slots)
        if problem:
            return _unverified(ev, problem)
        # snipers' failed transactions can reach the curve before the coin
        # exists: block 0 is the block with the create transaction
        create = next((t for t in ev.early_txs if t.is_create), None)
        ev.creation_slot = create.slot if create else first
        if create and create.slot > first:
            problem = read(first + cfg.block0_slots + 1, create.slot + cfg.block0_slots)
            if problem:
                return _unverified(ev, problem)

        if not ev.creator:
            create = next((t for t in ev.early_txs if t.is_create), None)
            ev.creator = create.fee_payer if create else None
        if not ev.creator:
            return _unverified(ev, "creator wallet unknown")
        if ev.supply_raw <= 0:
            supply = rpc.call("getTokenSupply", [mint]) or {}
            ev.supply_raw = int(((supply.get("value") or {}).get("amount")) or 0)
            if ev.supply_raw <= 0:
                return _unverified(ev, "token supply unknown")
        ev.pool_owners |= infer_pool_owners(ev.early_txs, ev.supply_raw)

        bought: Counter = Counter()
        skip = ev.pool_owners | {mint, ev.creator}
        for t in ev.early_txs:
            if not t.failed:
                for owner, amount in t.credits.items():
                    if owner not in skip:
                        bought[owner] += amount
        for wallet, _ in bought.most_common(cfg.block0_max_wallets_checked):
            fresh, funder = wallet_funding(rpc, wallet, cfg.block0_fresh_max_txs)
            if fresh:
                ev.funders[wallet] = funder
            else:
                ev.established.add(wallet)
        fresh, ev.creator_funder = wallet_funding(
            rpc, ev.creator, cfg.block0_fresh_max_txs)
        if rug:
            ev.holdings_pct, ev.smallest_listed_pct = holdings_from_report(rug)
    except FeedError as exc:
        return _unverified(ev, str(exc))
    except (KeyError, TypeError, ValueError) as exc:
        return _unverified(ev, f"unexpected chain data: {exc}")
    return ev


def _unverified(ev: Block0Evidence, problem: str) -> Block0Evidence:
    ev.complete = False
    ev.problems.append(problem)
    return ev


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------
def linked_wallets(ev: Block0Evidence, window: list[EarlyTx],
                   excluded: set[str], cluster_min: int) -> tuple[set[str], dict]:
    """The creator, wallets that signed its create transaction, wallets it
    (or its own funder) funded, and any cluster of early buyers that share a
    funder."""
    linked: set[str] = {ev.creator} if ev.creator else set()
    for t in window:
        if t.is_create:
            linked |= {s for s in t.signers if s not in excluded}
    by_funder: dict[str, set[str]] = defaultdict(set)
    for wallet, funder in ev.funders.items():
        if funder:
            by_funder[funder].add(wallet)
    roots = {ev.creator, ev.creator_funder} - {None}
    for wallet, funder in ev.funders.items():
        if funder and (funder in roots or funder in linked):
            linked.add(wallet)
    clusters = {f: sorted(ws) for f, ws in by_funder.items() if len(ws) >= cluster_min}
    for ws in clusters.values():
        linked |= set(ws)
    return linked, clusters


def analyze_block0(ev: Block0Evidence, cfg: NightConfig) -> LayerResult:
    if not ev.complete or ev.creation_slot is None or ev.supply_raw <= 0:
        why = "; ".join(ev.problems) or "creation block not found"
        return LayerResult(LAYER, NAME, Status.UNVERIFIED, f"unverified: {why}")

    supply = ev.supply_raw
    pools = ev.pool_owners | infer_pool_owners(ev.early_txs, supply)
    excluded = pools | {ev.mint}
    last_slot = ev.creation_slot + cfg.block0_slots
    window = [t for t in ev.early_txs
              if not t.failed and ev.creation_slot <= t.slot <= last_slot]

    bought: Counter = Counter()
    bundles: list[tuple[EarlyTx, dict[str, int]]] = []
    for t in window:
        to = {o: a for o, a in t.credits.items() if o not in excluded and a > 0}
        bought.update(to)
        if len(to) > cfg.block0_max_wallets_per_tx:
            bundles.append((t, to))

    linked, clusters = linked_wallets(ev, window, excluded, cfg.block0_cluster_min)

    if ev.holdings_pct is not None:
        floor = ev.smallest_listed_pct or 0.0
        source = "current holdings"

        def held(w: str) -> float:
            if w in ev.holdings_pct:
                return ev.holdings_pct[w]
            return min(bought.get(w, 0) / supply, floor)
    else:
        source = "early buys (assumes nobody sold)"

        def held(w: str) -> float:
            return bought.get(w, 0) / supply

    early_pct = sum(bought.values()) / supply
    early_held = sum(held(w) for w in bought)
    linked_held = sum(held(w) for w in linked)
    blocks = cfg.block0_slots + 1
    metrics = {
        "early_bought_pct": round(early_pct, 4),
        "early_held_pct": round(early_held, 4),
        "linked_held_pct": round(linked_held, 4),
        "linked_wallets": len(linked),
        "early_buyers": len(bought),
        "bundled_txs": len(bundles),
        "funder_clusters": {f[:8]: len(ws) for f, ws in clusters.items()},
        "holdings_source": source,
    }

    fails: list[str] = []
    if bundles:
        t, to = max(bundles, key=lambda b: len(b[1]))
        fails.append(f"first buys were one transaction to {len(to)} wallets "
                     f"(block +{t.slot - ev.creation_slot}, "
                     f"{sum(to.values()) / supply:.1%} of supply)")
    if linked_held > cfg.block0_max_linked_pct:
        fails.append(f"creator and {len(linked) - 1} wallets tied to it hold "
                     f"{linked_held:.1%} (limit {cfg.block0_max_linked_pct:.0%})")
    if early_held > cfg.block0_max_early_held_pct:
        fails.append(f"first-{blocks}-block buyers still hold {early_held:.1%} "
                     f"(limit {cfg.block0_max_early_held_pct:.0%})")
    if fails:
        return LayerResult(LAYER, NAME, Status.FAIL, "; ".join(fails), metrics)
    return LayerResult(
        LAYER, NAME, Status.PASS,
        f"{early_pct:.1%} bought in the first {blocks} blocks; creator and "
        f"linked wallets hold {linked_held:.1%}", metrics)
