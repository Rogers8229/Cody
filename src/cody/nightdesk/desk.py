"""The night desk: the BOSS's session loop.

Every token moves through exactly this sequence, and no stage can be skipped:

    SCOUT -> GUARD -> WHALE + PULSE -> SNIPER -> BANKER -> BOSS

Around that pipeline, on every tick:

* TRIP races the two RPCs; a bad read pauses entries (never exits).
* BANKER manages exits on every open position and sweeps profit to the vault.
* The BOSS watches equity: down 12% from tonight's high closes everything and
  halts the desk until the operator restarts it.
* Every tool call goes through `ToolRunner`. A tool that keeps failing stops
  the run and wakes the operator instead of retrying forever.

Approved tickets fill on the NEXT tick's price: the desk pays one tick of
latency on every entry.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from ..execution import compute_slippage_bps
from ..models import TokenSnapshot
from .agents import (
    BANKER, BOSS, GUARD, PULSE, SCOUT, SNIPER, TRIP, WHALE,
    Authority, Banker, Boss, Guard, NightPosition, Pulse, Scout, Sniper,
    Ticket, TrackRecord, Trip, Whale)
from .config import NightConfig
from .world import TOKEN_LIFE_S, NightWorld, ToolFailure
from .workspace import Workspace


# A rug pulls liquidity in minutes; a dead pump bleeds it over hours. Only the
# first is evidence against the deployer.
RUG_WINDOW_S = 600
RUG_DROP = 0.80


class DeskHalt(RuntimeError):
    def __init__(self, kind: str, why: str):
        super().__init__(f"{kind}: {why}")
        self.kind, self.why = kind, why


@dataclass
class ToolRunner:
    max_attempts: int
    calls: int = 0
    failures: int = 0

    def call(self, tool: str, fn: Callable[..., Any], *args: Any) -> Any:
        last: Exception | None = None
        for _ in range(self.max_attempts):
            self.calls += 1
            try:
                return fn(*args)
            except ToolFailure as exc:
                self.failures += 1
                last = exc
        raise DeskHalt("broken_tool",
                       f"{tool} failed {self.max_attempts} times: {last}")


@dataclass
class NightResult:
    night: int
    status: str                      # ok | halted | broken_tool | refused
    why: str
    start_equity: float
    end_equity: float                # trading book, vault excluded
    vault: float
    vaulted_tonight: float
    high: float
    funnel: dict[str, int]
    kills: dict[str, int]
    trades: list[dict[str, Any]]
    trip_pauses: int
    trip_paused_minutes: float
    report_path: str = ""

    @property
    def pnl(self) -> float:
        return self.end_equity + self.vaulted_tonight - self.start_equity


@dataclass
class Desk:
    cfg: NightConfig
    world: NightWorld
    ws: Workspace
    cash: float = 0.0
    vault: float = 0.0
    realized_total: float = 0.0
    vaulted_steps: int = 0
    authority: Authority = field(default_factory=Authority)

    def __post_init__(self) -> None:
        a, c = self.authority, self.cfg
        self.scout, self.guard = Scout(a, c), Guard(a, c)
        self.whale, self.pulse = Whale(a, c), Pulse(a, c)
        self.sniper, self.banker = Sniper(a, c), Banker(a, c)
        self.trip, self.boss = Trip(a, c), Boss(a, c)
        self.tools = ToolRunner(c.boss.tool_max_attempts)
        # the desk remembers: the SNIPER's track record survives across runs
        self.record = TrackRecord()
        for d in self.ws.load("PLAYBOOK"):
            for t in d.get("trades", []):
                if not t.get("still_open") and t.get("cost_usd"):
                    self.record.add(t["p_pred"], t["pnl_usd"] / t["cost_usd"])
        if self.cash == 0.0:
            self.cash = c.session.start_equity_usd

    # ------------------------------------------------------------------
    # money
    # ------------------------------------------------------------------
    def _buy(self, ticket: Ticket, snap: TokenSnapshot, deployer: str) -> NightPosition:
        self.authority.require(BOSS, "buy")
        ex = self.cfg.execution
        notional = min(ticket.size.notional_usd, self.cash / (1 + ex.taker_fee_bps / 1e4))
        slip = compute_slippage_bps(notional, snap.liquidity_usd, ex) / 1e4
        price = snap.price * (1 + slip)
        fee = notional * ex.taker_fee_bps / 1e4
        qty = notional / price
        self.cash -= notional + fee
        return NightPosition(ticket.mint, ticket.symbol, deployer, snap.ts, price,
                             notional + fee, qty, qty, price, ticket.size.p)

    def _sell(self, pos: NightPosition, qty: float, price: float,
              liquidity: float, ts: float, reason: str) -> float:
        self.authority.require(BANKER, "sell")
        ex = self.cfg.execution
        qty = min(qty, pos.qty)
        slip = compute_slippage_bps(qty * price, liquidity, ex) / 1e4
        fill = max(0.0, price * (1 - slip))
        gross = qty * fill
        fee = gross * ex.taker_fee_bps / 1e4
        basis = pos.cost_basis * qty / pos.entry_qty
        pnl = gross - fee - basis
        self.cash += gross - fee
        pos.qty -= qty
        pos.realized += pnl
        self.realized_total += pnl
        pos.exits.append({"ts": ts, "qty": qty, "price": fill, "reason": reason,
                          "pnl": round(pnl, 2)})
        return pnl

    def _sweep_vault(self, ts: float) -> float:
        steps = self.banker.vault_due(self.realized_total, self.vaulted_steps)
        moved = 0.0
        step = self.cfg.banker.vault_step_usd
        for _ in range(steps):
            if self.cash < step:
                break
            self.cash -= step
            self.vault += step
            self.vaulted_steps += 1
            moved += step
            self.ws.record("VAULT_LOG", ts, "vault_lock", BANKER, {
                "locked_usd": step, "vault_balance_usd": self.vault,
                "realized_profit_usd": round(self.realized_total, 2)})
        return moved

    def _equity(self, positions: dict[str, NightPosition],
                prices: dict[str, float]) -> float:
        return self.cash + sum(p.qty * prices.get(m, p.entry_price)
                               for m, p in positions.items())

    # ------------------------------------------------------------------
    # graveyard
    # ------------------------------------------------------------------
    def bootstrap_graveyard(self, t0: float) -> int:
        """First run only: GUARD replays the 30-day history and buries every
        deployer whose token was seen to rug (liquidity collapse) or failed a
        sell simulation, before tonight began."""
        if self.ws.load("GRAVEYARD"):
            return 0
        self.guard.bury("history")
        dead = set()
        for tok in self.world.tokens:
            end = tok.launch_ts + TOKEN_LIFE_S
            if end > t0:
                break
            collapsed, prev = False, None
            for k in range(0, int(TOKEN_LIFE_S), RUG_WINDOW_S):
                liq = tok.liquidity_at(tok.launch_ts + k)
                if prev and liq < (1 - RUG_DROP) * prev:
                    collapsed = True
                    break
                prev = liq
            if collapsed or tok.honeypot:
                dead.add(self.world.deployer_of_mint[tok.mint])
        self.ws.record("GRAVEYARD", t0, "graveyard_history", GUARD, {
            "reason": "observed rug or failed sell before tonight",
            "deployers": sorted(dead)})
        return len(dead)

    def _graveyard(self) -> set[str]:
        out = set()
        for d in self.ws.load("GRAVEYARD"):
            if "deployer" in d:
                out.add(d["deployer"])
            out.update(d.get("deployers", []))
        return out

    # ------------------------------------------------------------------
    # one night
    # ------------------------------------------------------------------
    def run_night(self, night: int, operator: str | None = None) -> NightResult:
        s = self.cfg.session
        t0 = night * 86_400.0
        t_end = t0 + s.hours * 3600.0
        start_eq = self.cash
        funnel = {k: 0 for k in ("pinged", "green_arc", "guard_pass", "rated",
                                 "sized", "approved", "filled", "cancelled",
                                 "no_trade")}
        kills: dict[str, int] = {}
        trades: list[dict[str, Any]] = []
        pauses, paused_min = 0, 0.0
        vaulted_before = self.vault

        def result(status: str, why: str, high: float) -> NightResult:
            r = NightResult(night, status, why, start_eq, self.cash, self.vault,
                            self.vault - vaulted_before, high, funnel, kills,
                            trades, pauses, paused_min)
            r.report_path = str(self._report(r, t_end if status == "ok" else ts))
            return r

        halt = self.ws.halted()
        if halt:
            if not operator:
                ts = t0
                return result("refused", "desk is halted since "
                              f"{halt['time']} ({halt['why']}); only the "
                              "operator can restart", start_eq)
            self.ws.record("PLAYBOOK", t0, "restart", f"OPERATOR:{operator}",
                           {"why": f"operator {operator} restarted the desk",
                            "halt_was": halt["why"]})

        positions: dict[str, NightPosition] = {}
        pending: list[tuple[Ticket, str]] = []
        decided: set[str] = set()
        best: dict[str, float] = {}          # scout's best distance per mint
        watch: dict[str, tuple[str, list[tuple[float, float]]]] = {}
        high = self.cash + self.vault
        paused = False
        last_prices: dict[str, float] = {}
        last_liq: dict[str, float] = {}
        ts = t0

        try:
            graveyard = self._graveyard()
            self.whale.rank(self.tools.call(
                "wallets", self.world.wallet_hit_rates, t0,
                self.cfg.whale.lookback_s, self.cfg.whale.min_resolved_trades))
            self.ws.record("TRACES", t0, "whale_roster", WHALE, {
                "tracked": len(self.whale.tracked),
                "lookback_days": self.cfg.whale.lookback_s / 86_400,
                "best_hit_rate": max(self.whale.tracked.values(), default=0),
                "worst_tracked_hit_rate": min(self.whale.tracked.values(), default=0),
                "wallets": sorted(self.whale.tracked)})

            while ts <= t_end:
                # 1. TRIP races the RPCs
                st = self.trip.check(self.tools.call("rpc", self.world.rpc_race, ts))
                if st.paused != paused:
                    paused = st.paused
                    if paused:
                        pauses += 1
                    self.ws.record("PLAYBOOK", ts,
                                   "trip_pause" if paused else "trip_resume",
                                   TRIP, {"why": st.why})
                if paused:
                    paused_min += s.step_s / 60.0

                snaps = self.tools.call("snapshots", self.world.snapshots, ts)
                for m, sn in snaps.items():
                    last_prices[m], last_liq[m] = sn.price, sn.liquidity_usd

                # 2. fill last tick's approvals (one tick of latency)
                for ticket, dep in pending:
                    sn = snaps.get(ticket.mint)
                    if paused or sn is None or len(positions) >= self.cfg.sniper.max_open:
                        funnel["cancelled"] += 1
                        continue
                    positions[ticket.mint] = self._buy(ticket, sn, dep)
                    funnel["filled"] += 1
                pending = []

                # 3. exits: never paused
                for mint, pos in list(positions.items()):
                    sn = snaps.get(mint)
                    if sn is None:
                        orders = self.banker.liquidate(pos, "pair_closed")
                        price, liq = last_prices.get(mint, pos.entry_price), \
                            last_liq.get(mint, 1.0)
                    else:
                        orders = self.banker.exits(pos, sn.price)
                        price, liq = sn.price, sn.liquidity_usd
                    for qty, why in orders:
                        self._sell(pos, qty, price, liq, ts, why)
                    if pos.qty <= 1e-12:
                        trades.append(self._close_record(pos, ts))
                        del positions[mint]
                self._sweep_vault(ts)

                # 4. rug watch: a lot whose liquidity is pulled is buried
                for mint, (dep, hist) in list(watch.items()):
                    sn = snaps.get(mint)
                    if sn is None:
                        del watch[mint]
                        continue
                    hist.append((ts, sn.liquidity_usd))
                    while hist[0][0] < ts - RUG_WINDOW_S:
                        hist.pop(0)
                    recent_max = max(l for _, l in hist)
                    if sn.liquidity_usd < (1 - RUG_DROP) * recent_max:
                        if dep not in graveyard:
                            self.guard.bury(dep)
                            graveyard.add(dep)
                            self.ws.record("GRAVEYARD", ts, f"rug_{sn.symbol}", GUARD, {
                                "deployer": dep, "mint": mint,
                                "reason": "liquidity pulled: down >80% within "
                                          "10 minutes"})
                        del watch[mint]

                # 5. kill switch
                eq = self._equity(positions, last_prices) + self.vault
                high = max(high, eq)
                if eq < high * (1 - self.cfg.boss.kill_switch_pct):
                    for mint, pos in list(positions.items()):
                        for qty, why in self.banker.liquidate(pos, "kill_switch"):
                            self._sell(pos, qty, last_prices.get(mint, 0.0),
                                       last_liq.get(mint, 1.0), ts, why)
                        trades.append(self._close_record(pos, ts))
                    positions.clear()
                    raise DeskHalt("halted", f"kill switch: equity ${eq:,.0f} is "
                                   f"more than {self.cfg.boss.kill_switch_pct:.0%} "
                                   f"below tonight's high ${high:,.0f}")

                # 6. entries
                if not paused:
                    for mint, sn in snaps.items():
                        if mint in decided or sn.age_s > self.cfg.scout.window_s:
                            if (mint not in decided and mint in best):
                                self._write_lot_miss(sn, best.pop(mint))
                                decided.add(mint)
                            continue
                        open_n = len(positions) + len(pending)
                        out = self._pipeline(sn, graveyard, open_n, positions,
                                             last_prices, funnel, kills, best)
                        if out is None:
                            continue
                        decided.add(mint)
                        ticket, dep = out
                        watch[mint] = (dep, [(ts, sn.liquidity_usd)])
                        if ticket is not None:
                            pending.append((ticket, dep))
                ts += s.step_s
            status, why = "ok", "clean night"
        except DeskHalt as h:
            status, why = h.kind, h.why
            self.ws.record("PLAYBOOK", ts, "halt", BOSS, {
                "why": why, "trigger": h.kind,
                "restart": "operator only: cody night restart --operator NAME"})
            self.ws.note("PLAYBOOK", ts, "ALERT_wake_operator",
                         f"# WAKE UP\n\n{why}\n\nThe desk is halted. Open "
                         "positions were closed. Only the operator can "
                         "restart it.\n")

        if status == "ok" and self.cfg.boss.close_at_session_end:
            for mint, pos in list(positions.items()):
                for qty, why2 in self.banker.liquidate(pos, "session_end"):
                    self._sell(pos, qty, last_prices.get(mint, pos.entry_price),
                               last_liq.get(mint, 1.0), ts, why2)
                trades.append(self._close_record(pos, ts))
            positions.clear()
            self._sweep_vault(ts)
        elif status == "broken_tool":
            for mint, pos in list(positions.items()):
                trades.append(self._close_record(pos, ts, still_open=True))
        return result(status, why, high)

    # ------------------------------------------------------------------
    def _pipeline(self, sn: TokenSnapshot, graveyard: set[str], open_n: int,
                  positions: dict[str, NightPosition], prices: dict[str, float],
                  funnel: dict[str, int], kills: dict[str, int],
                  best: dict[str, float]) -> tuple[Ticket | None, str] | None:
        """Returns None while SCOUT keeps watching, else (ticket or None,
        deployer) once the token has been decided."""
        w = self.world
        social = self.tools.call("social", w.social_obs, sn.mint, sn.ts)
        buys = self.tools.call("wallets", w.wallet_buys, sn.mint, sn.ts)
        smart = sum(1 for b in buys if b.wallet in self.whale.tracked)
        if sn.mint not in best:
            funnel["pinged"] += 1
        # SCOUT
        lot = self.scout.ping(sn, social, smart)
        if lot is None:
            return None
        if not lot.passed:
            best[sn.mint] = min(best.get(sn.mint, 1.0), lot.distance)
            return None
        best.pop(sn.mint, None)
        funnel["green_arc"] += 1
        self.ws.record("LOTS", sn.ts, f"lot_{sn.symbol}", SCOUT,
                       {"mint": sn.mint, "symbol": sn.symbol, "age_s": sn.age_s,
                        "dims": lot.dims, "distance": lot.distance,
                        "green_arc": self.cfg.scout.green_arc, "passed": True},
                       reviewer=GUARD)
        ticket = Ticket(sn.mint, sn.symbol, sn.ts, sn.price, sn.liquidity_usd, lot=lot)
        # GUARD
        dep = self.tools.call("deployer", w.deployer, sn.mint)
        lineage = self.tools.call("lineage", w.lineage, dep, self.cfg.guard.trace_hops)
        sell_ok = self.tools.call("sell_sim", w.sell_simulation_ok, sn.mint, sn.ts)
        verdict = self.guard.trace(sn, dep, lineage, w.wallet_age_s(dep, sn.ts),
                                   sell_ok, graveyard)
        ticket.guard = verdict
        self.ws.record("TRACES", sn.ts, f"guard_{sn.symbol}", GUARD, {
            "mint": sn.mint, "deployer": dep, "lineage": lineage,
            "flags": verdict.flags, "p_rug": verdict.p_rug, "kill": verdict.kill,
            "why": verdict.why}, reviewer=BOSS)
        if verdict.kill:
            key = "graveyard_lineage" if verdict.graveyard_hit else "p_rug"
            kills[key] = kills.get(key, 0) + 1
            if dep not in graveyard:
                self.guard.bury(dep)
                graveyard.add(dep)
                self.ws.record("GRAVEYARD", sn.ts, f"kill_{sn.symbol}", GUARD, {
                    "deployer": dep, "mint": sn.mint, "reason": verdict.why})
            return None, dep
        funnel["guard_pass"] += 1
        # WHALE + PULSE
        ticket.whale = self.whale.rate(buys, sn.age_s)
        ticket.pulse = self.pulse.rate(social, sn.age_s)
        funnel["rated"] += 1
        self.ws.record("TRACES", sn.ts, f"whale_pulse_{sn.symbol}", WHALE, {
            "mint": sn.mint, "whale": asdict(ticket.whale),
            "pulse": asdict(ticket.pulse)}, reviewer=SNIPER)
        # SNIPER
        equity = self._equity(positions, prices)
        ticket.size = self.sniper.size(ticket, equity, open_n, self.record)
        if ticket.size.notional_usd <= 0:
            funnel["no_trade"] += 1
            self.ws.record("TRACES", sn.ts, f"no_trade_{sn.symbol}", SNIPER, {
                "mint": sn.mint, "size": asdict(ticket.size)}, reviewer=BOSS)
            return None, dep
        funnel["sized"] += 1
        # BANKER
        ticket.plan = self.banker.plan(ticket)
        # BOSS
        ok, why = self.boss.approve(ticket, equity, open_n, entries_paused=False)
        if not ok:
            funnel["no_trade"] += 1
            self.ws.record("TRACES", sn.ts, f"boss_no_{sn.symbol}", BOSS, {
                "mint": sn.mint, "why": why}, reviewer=SNIPER)
            return None, dep
        funnel["approved"] += 1
        self.ws.record("TICKETS", sn.ts, f"ticket_{sn.symbol}", BOSS, {
            "mint": sn.mint, "symbol": sn.symbol, "ref_price": sn.price,
            "notional_usd": ticket.size.notional_usd, "why": why,
            "fills": "next tick", "evidence": ticket.evidence()}, reviewer=SNIPER)
        return ticket, dep

    def _write_lot_miss(self, sn: TokenSnapshot, dist: float) -> None:
        self.ws.record("LOTS", sn.ts, f"lot_{sn.symbol}", SCOUT, {
            "mint": sn.mint, "symbol": sn.symbol, "passed": False,
            "best_distance": dist, "green_arc": self.cfg.scout.green_arc,
            "why": "never inside the green arc in its first 15 minutes"},
            reviewer=BOSS)

    def _close_record(self, pos: NightPosition, ts: float,
                      still_open: bool = False) -> dict[str, Any]:
        if not still_open and pos.cost_basis:
            self.record.add(pos.p_pred, pos.realized / pos.cost_basis)
        return {"mint": pos.mint, "symbol": pos.symbol, "opened_ts": pos.opened_ts,
                "closed_ts": None if still_open else ts,
                "entry_price": pos.entry_price, "cost_usd": round(pos.cost_basis, 2),
                "pnl_usd": round(pos.realized, 2),
                "return_pct": round(pos.realized / pos.cost_basis * 100, 2)
                if pos.cost_basis else 0.0,
                "p_pred": round(pos.p_pred, 4), "hit_first_rung": pos.rungs_hit >= 1,
                "rungs_hit": pos.rungs_hit,
                "exits": [e["reason"] for e in pos.exits],
                "still_open": still_open}

    # ------------------------------------------------------------------
    def _report(self, r: NightResult, ts: float) -> str:
        self.authority.require(BOSS, "report")
        from .report import morning_report
        text = morning_report(r, self.ws.iso(r.night * 86_400.0), self.cfg)
        self.ws.record("PLAYBOOK", ts, f"night_{r.night}_summary", BOSS, {
            "night": r.night, "status": r.status, "why": r.why,
            "start_equity": round(r.start_equity, 2),
            "end_equity": round(r.end_equity, 2), "vault": r.vault,
            "pnl_usd": round(r.pnl, 2), "funnel": r.funnel, "kills": r.kills,
            "trades": r.trades})
        return str(self.ws.note("PLAYBOOK", ts, f"morning_report_night_{r.night}", text))


def run_nights(cfg: NightConfig, workspace: str, nights: int = 1,
               operator: str | None = None) -> list[NightResult]:
    world = NightWorld.build(cfg, nights)
    ws = Workspace.open(workspace, cfg.session.session_start_utc)
    desk = Desk(cfg, world, ws)
    desk.bootstrap_graveyard(0.0)
    out = []
    for n in range(nights):
        r = desk.run_night(n, operator)
        out.append(r)
        if r.status in ("refused", "broken_tool"):
            break
        if r.status == "halted" and not operator:
            break
    return out
