"""The Trenches simulator: one event loop for the backtest and the paper trader.

Per hourly bar, in this order:

  1. open:   pending exits fill at the open (taker fee + slippage)
  2. open:   funding is charged on perps held into a settlement (real rates)
  3. open:   approved entries fill at the open, after a last re-check:
             skip if the price already ran past the chase limit or gapped
             through the stop ("re-check right before the click")
  4. bar:    resting stops and targets fill inside the bar. A stop that the
             open gapped through fills at the open, not the stop. When a bar
             touches both, the stop is assumed first (the tick order is unknown)
  5. close:  stops only tighten (breakeven, trailing); rule exits and time
             stops are scheduled for the next open; equity is marked; the
             breakers update (daily loss, kill switch, crisis)
  6. close:  every bot's proposals go through the risk layer; approved orders
             fill at the next open

Nothing here reads a future bar: decisions at bar t use data up to t's close,
and fills happen at t+1.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .bots import BotSignals, build_signals
from .config import TrenchesConfig
from .context import Ctx
from .data import hour_of
from .learn import Learner
from .regime import NAMES
from .risk import REASON_ID, Book, Order, RiskLayer

TIER_A, TIER_B = 0.67, 0.33


def tier_of(strength: float) -> tuple[str, float]:
    if strength >= TIER_A:
        return "A", 1.0
    if strength >= TIER_B:
        return "B", 0.8
    return "C", 0.6


class Position:
    __slots__ = ("j", "bot", "side", "qty", "entry", "entry_t", "stop",
                 "init_stop", "target", "r_unit", "peak", "worst",
                 "trail_mult", "trail_after", "trail_atr", "be_r",
                 "time_stop", "exit_arr", "fees", "funding", "last_px",
                 "regime", "regime_mult", "tier", "learn_mult", "strength",
                 "p_win", "exp_r", "clustered", "risk_usd", "slip", "probe")


@dataclass
class Result:
    cfg: TrenchesConfig
    symbols: list[str]
    hours: np.ndarray
    t0: int
    t1: int
    equity: np.ndarray                 # equity at each hour's close (NaN outside)
    gross: np.ndarray                  # gross exposure / equity at each close
    trades: list[dict]
    decisions: np.ndarray              # structured: t, bot, j, side, reason, risk_pct, strength
    bots: list[str]
    learner: Learner
    risk: RiskLayer
    skipped_fills: dict[str, int] = field(default_factory=dict)
    open_positions: list[dict] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)

    @property
    def final_equity(self) -> float:
        return float(self.equity[self.t1])


DEC_DTYPE = np.dtype([("t", np.int32), ("bot", np.int8), ("j", np.int16),
                      ("side", np.int8), ("reason", np.int8),
                      ("risk_pct", np.float32), ("strength", np.float32)])


def run(ctx: Ctx, cfg: TrenchesConfig,
        signals: dict[str, BotSignals] | None = None,
        record_decisions: bool = True, close_at_end: bool = True,
        learner: Learner | None = None,
        kill_resumes_utc: list[str] | None = None) -> Result:
    """Simulate the desk. Paper trading passes close_at_end=False (open
    positions stay open and are reported), a learner warmed up on the
    backtest's evidence, and kill_resumes_utc: the times a human re-armed the
    desk after a kill switch ('YYYY-MM-DD HH:00', UTC). With that list given,
    a kill lasts until the next human resume; without it (backtests), it lasts
    limits.kill_resume_days."""
    cfg.validate()
    sig = signals if signals is not None else build_signals(ctx, cfg)
    sig = {b: s for b, s in sig.items() if cfg.bots[b].enabled}
    bots = list(sig)
    T = ctx.T
    hours = ctx.p.hours
    t0 = max(0, min(T - 1, hour_of(cfg.start) - int(hours[0]))) if cfg.start else 0
    t1 = T - 1
    if cfg.end:
        t1 = max(t0, min(T - 1, hour_of(cfg.end) - int(hours[0])))

    o, h, l, c = ctx.o, ctx.h, ctx.l, ctx.c
    rank, vol24, corr = ctx.rank, ctx.vol24h, ctx.btc_corr
    regime, crisis = ctx.regime.code, ctx.regime.crisis
    f_ev, f_rate = ctx.p.funding_event, ctx.p.funding
    last_valid = ctx.last_valid
    syms = ctx.p.symbols

    C, L = cfg.costs, cfg.limits
    mult = C.multiplier
    taker, maker = C.taker_fee * mult, C.maker_fee * mult
    slip_top, slip_oth = C.slippage_top * mult, C.slippage_other * mult
    stop_x = C.stop_slippage_extra * mult
    use_funding = C.funding and cfg.venue == "perps"
    corr_thr = L.corr_threshold
    min_vol = L.min_volume_24h_usd
    max_chase = L.max_chase_atr

    risk = RiskLayer(cfg, None if kill_resumes_utc is None else
                     [hour_of(x) - int(hours[0]) for x in kill_resumes_utc])
    learner = learner if learner is not None else Learner(cfg.learn)
    cash = float(cfg.start_equity)
    positions: dict[int, Position] = {}
    pending_entries: list[tuple[Order, object]] = []
    pending_exits: dict[int, str] = {}
    eq_curve = np.full(T, np.nan)
    gross_curve = np.full(T, np.nan)
    trades: list[dict] = []
    decisions: list[tuple] = []
    skipped: dict[str, int] = {}
    bot_i = {b: i for i, b in enumerate(bots)}
    ptr = {b: int(np.searchsorted(sig[b].entries.t, t0)) for b in bots}
    bcfg = {b: cfg.bots[b] for b in bots}
    equity = cash

    def slip_of(t: int, j: int) -> float:
        return slip_top if rank[t, j] <= 10 else slip_oth

    def close_pos(pos: Position, t: int, fill: float, fee_rate: float,
                  why: str) -> None:
        nonlocal cash
        fee = pos.qty * fill * fee_rate
        gross_pnl = pos.side * pos.qty * (fill - pos.entry)
        cash += gross_pnl - fee
        pos.fees += fee
        pnl = gross_pnl - pos.fees - pos.funding
        r = pnl / (pos.qty * pos.r_unit) if pos.r_unit > 0 else 0.0
        reg = pos.regime
        cell = learner.cell(pos.bot, reg, pos.side)
        benched_now = learner.record(pos.bot, reg, pos.side, r, t)
        label = learner.label(r, pos.regime_mult, benched_now,
                              learner.shrunk_mean(pos.bot, reg, pos.side),
                              cell.trades, why)
        trades.append({
            "id": len(trades) + 1, "bot": pos.bot, "symbol": syms[pos.j],
            "side": "long" if pos.side > 0 else "short",
            "entry_t": pos.entry_t, "exit_t": t,
            "entry_time": ctx.p.iso(pos.entry_t), "exit_time": ctx.p.iso(t),
            "bars": t - pos.entry_t, "entry": pos.entry, "exit": fill,
            "stop_init": pos.init_stop, "qty": pos.qty,
            "notional": pos.qty * pos.entry, "risk_usd": pos.qty * pos.r_unit,
            "r": r, "pnl": pnl, "fees": pos.fees, "funding": pos.funding,
            "exit_reason": why, "regime": reg,
            "regime_exit": NAMES[int(regime[min(t, T - 1)])],
            "regime_mult": pos.regime_mult, "probe": pos.probe,
            "tier": pos.tier, "learn_mult": pos.learn_mult,
            "strength": pos.strength, "p_win": pos.p_win, "exp_r": pos.exp_r,
            "mfe_r": _mfe(pos), "mae_r": pos.worst,
            "label": label, "benched_cell": benched_now,
        })
        del positions[pos.j]

    def _mfe(pos: Position) -> float:
        return pos.side * (pos.peak - pos.entry) / pos.r_unit if pos.r_unit else 0.0

    for t in range(t0, t1 + 1):
        if hours[t] % 24 == 0:
            risk.on_new_day(equity)

        # 1. exits at the open
        if pending_exits:
            for j in list(pending_exits):
                why = pending_exits[j]
                pos = positions.get(j)
                if pos is None:
                    del pending_exits[j]
                    continue
                px = o[t, j]
                if px != px:
                    if t > last_valid[j]:
                        close_pos(pos, t, pos.last_px * (1 - pos.side * (pos.slip + stop_x)),
                                  taker, "data_end")
                        del pending_exits[j]
                    continue
                close_pos(pos, t, px * (1 - pos.side * pos.slip), taker, why)
                del pending_exits[j]

        # 2. funding on perps held into a settlement
        if use_funding and positions:
            for j, pos in positions.items():
                if f_ev[t, j] and pos.entry_t < t:
                    px = o[t, j]
                    if px != px:
                        px = pos.last_px
                    pay = pos.side * pos.qty * px * f_rate[t, j]
                    cash -= pay
                    pos.funding += pay

        # 3. entries at the open, after a last re-check
        if pending_entries:
            for od, dec in pending_entries:
                j = od.j
                if j in positions:
                    skipped["coin taken"] = skipped.get("coin taken", 0) + 1
                    continue
                px = o[t, j]
                if px != px:
                    skipped["no price"] = skipped.get("no price", 0) + 1
                    continue
                if abs(px - od.ref) > max_chase * od.atr:
                    skipped["chased"] = skipped.get("chased", 0) + 1
                    continue
                if od.side * (px - od.stop) <= 0:
                    skipped["gapped past stop"] = skipped.get("gapped past stop", 0) + 1
                    continue
                fill = px * (1 + od.side * od.slip)
                per_unit = abs(fill - od.stop) + fill * 2 * (taker + od.slip)
                qty = min(dec.qty, dec.risk_usd / per_unit)
                if qty * fill < L.min_notional_usd:
                    skipped["too small at fill"] = skipped.get("too small at fill", 0) + 1
                    continue
                s = sig[od.bot]
                pos = Position()
                pos.j, pos.bot, pos.side, pos.qty = j, od.bot, od.side, qty
                pos.entry, pos.entry_t = fill, t
                pos.stop = pos.init_stop = od.stop
                pos.target = od.target
                pos.r_unit = abs(fill - od.stop)
                pos.peak = fill
                pos.worst = 0.0
                pos.trail_mult, pos.trail_after = s.trail_mult, s.trail_after_r
                pos.trail_atr, pos.be_r, pos.time_stop = s.trail_atr, s.breakeven_r, s.time_stop
                pos.exit_arr = s.exit_long if od.side > 0 else s.exit_short
                pos.fees = qty * fill * taker
                pos.funding = 0.0
                pos.last_px = fill
                pos.regime, pos.regime_mult = od.regime, od.regime_mult
                pos.tier = tier_of(od.strength)[0]
                pos.learn_mult, pos.strength = od.learn_mult, od.strength
                pos.p_win = learner.p_win(od.bot, od.regime, od.side)
                pos.exp_r = learner.shrunk_mean(od.bot, od.regime, od.side)
                pos.clustered, pos.risk_usd, pos.slip = od.clustered, dec.risk_usd, od.slip
                pos.probe = od.regime_mult < 0.5 and od.regime_mult == cfg.probe_mult
                cash -= pos.fees
                positions[j] = pos
            pending_entries = []

        # 4. resting stops and targets inside the bar
        for j in list(positions):
            pos = positions[j]
            hi, lo, op = h[t, j], l[t, j], o[t, j]
            if hi != hi:
                continue
            first_bar = pos.entry_t == t
            tg = pos.target
            if pos.side > 0:
                adverse = (lo - pos.entry) / pos.r_unit if pos.r_unit else 0.0
                if adverse < pos.worst:
                    pos.worst = adverse
                stop_hit = lo <= pos.stop
                tgt_hit = tg == tg and hi >= tg
                if tgt_hit and not first_bar and op >= tg:
                    close_pos(pos, t, op, maker, "target")
                elif stop_hit:
                    px = pos.stop if first_bar else min(op, pos.stop)
                    why = "trail" if pos.stop > pos.init_stop else "stop"
                    close_pos(pos, t, px * (1 - pos.slip - stop_x), taker, why)
                elif tgt_hit:
                    close_pos(pos, t, tg, maker, "target")
            else:
                adverse = (pos.entry - hi) / pos.r_unit if pos.r_unit else 0.0
                if adverse < pos.worst:
                    pos.worst = adverse
                stop_hit = hi >= pos.stop
                tgt_hit = tg == tg and lo <= tg
                if tgt_hit and not first_bar and op <= tg:
                    close_pos(pos, t, op, maker, "target")
                elif stop_hit:
                    px = pos.stop if first_bar else max(op, pos.stop)
                    why = "trail" if pos.stop < pos.init_stop else "stop"
                    close_pos(pos, t, px * (1 + pos.slip + stop_x), taker, why)
                elif tgt_hit:
                    close_pos(pos, t, tg, maker, "target")

        # 5. the close: tighten stops, schedule exits, mark to market
        eq = cash
        gross = heat = cl_long = cl_short = 0.0
        per_bot: dict[str, int] = {}
        for j in list(positions):
            pos = positions[j]
            px = c[t, j]
            if px != px:
                if t > last_valid[j]:
                    close_pos(pos, t, pos.last_px * (1 - pos.side * (pos.slip + stop_x)),
                              taker, "data_end")
                    pending_exits.pop(j, None)
                    continue
                px = pos.last_px
            else:
                pos.last_px = px
                if pos.side > 0:
                    if h[t, j] > pos.peak:
                        pos.peak = h[t, j]
                elif l[t, j] < pos.peak:
                    pos.peak = l[t, j]
            ru = pos.r_unit
            side = pos.side
            if pos.be_r > 0 and side * (px - pos.entry) >= pos.be_r * ru:
                pos.stop = max(pos.stop, pos.entry) if side > 0 else min(pos.stop, pos.entry)
            if pos.trail_mult > 0 and pos.trail_atr is not None:
                a = pos.trail_atr[t, j]
                if a == a and side * (pos.peak - pos.entry) >= pos.trail_after * ru:
                    new = pos.peak - side * pos.trail_mult * a
                    pos.stop = max(pos.stop, new) if side > 0 else min(pos.stop, new)
            ex = pos.exit_arr
            if ex is not None and ex[t, j]:
                pending_exits.setdefault(j, "rule exit")
            if pos.time_stop and t - pos.entry_t >= pos.time_stop:
                pending_exits.setdefault(j, "time stop")
            eq += side * pos.qty * (px - pos.entry)
            gross += pos.qty * px
            orisk = pos.qty * max(0.0, side * (px - pos.stop))
            heat += orisk
            if pos.clustered:
                if side > 0:
                    cl_long += orisk
                else:
                    cl_short += orisk
            per_bot[pos.bot] = per_bot.get(pos.bot, 0) + 1
        equity = eq
        eq_curve[t] = eq
        gross_curve[t] = gross / eq if eq > 0 else np.nan
        risk.on_mark(t, eq)
        if crisis[t]:
            risk.on_crisis(t)
        if t == t1 or eq <= 0:
            break

        # 6. proposals at this close -> risk layer -> fill at the next open
        cands: list[tuple[float, Order]] = []
        reg_name = NAMES[int(regime[t])]
        for b in bots:
            e = sig[b].entries
            k, n = ptr[b], len(e)
            while k < n and e.t[k] < t:
                k += 1
            top = bcfg[b].universe_top
            while k < n and e.t[k] == t:
                j = int(e.j[k])
                if rank[t, j] <= top and vol24[t, j] >= min_vol:
                    side = int(e.side[k])
                    rm = learner.regime_mult(b, reg_name, side,
                                             cfg.regime_mult(b, reg_name, side),
                                             cfg.probe_mult)
                    strength = float(e.strength[k])
                    lm = learner.mult(b, reg_name, side)
                    cr = corr[t, j]
                    od = Order(t=t, j=j, bot=b, side=side, ref=float(c[t, j]),
                               stop=float(e.stop[k]), atr=float(e.atr[k]),
                               strength=strength, regime=reg_name,
                               regime_mult=rm, tier_mult=tier_of(strength)[1],
                               learn_mult=lm,
                               benched=learner.benched(b, reg_name, side, t),
                               clustered=bool(cr == cr and cr >= corr_thr),
                               slip=slip_of(t, j), target=float(e.target[k]))
                    cands.append((strength * rm * lm, od))
                k += 1
            ptr[b] = k
        if not cands:
            continue
        cands.sort(key=lambda x: -x[0])
        book = Book(equity=eq, gross=gross, heat=heat, cluster_long=cl_long,
                    cluster_short=cl_short, n_positions=len(positions),
                    per_bot=dict(per_bot), held=set(positions))
        for _, od in cands:
            dec = risk.check(od, book)
            if record_decisions:
                decisions.append((t, bot_i[od.bot], od.j, od.side,
                                  REASON_ID[dec.reason], dec.risk_pct, od.strength))
            if not dec.ok:
                continue
            pending_entries.append((od, dec))
            book.held.add(od.j)
            book.n_positions += 1
            book.per_bot[od.bot] = book.per_bot.get(od.bot, 0) + 1
            book.gross += dec.notional
            book.heat += dec.risk_usd
            if od.clustered:
                if od.side > 0:
                    book.cluster_long += dec.risk_usd
                else:
                    book.cluster_short += dec.risk_usd

    t_last = min(t1, T - 1)
    open_now: list[dict] = []
    if close_at_end:          # end of test: close what is still open
        for j in list(positions):
            pos = positions[j]
            px = c[t_last, j]
            if px != px:
                px = pos.last_px
            close_pos(pos, t_last, px * (1 - pos.side * pos.slip), taker, "end of test")
        eq_curve[t_last] = cash
    else:
        for j, pos in positions.items():
            px = pos.last_px
            open_now.append({
                "bot": pos.bot, "symbol": syms[j],
                "side": "long" if pos.side > 0 else "short",
                "opened": ctx.p.iso(pos.entry_t), "entry": pos.entry,
                "qty": pos.qty, "notional": pos.qty * px, "price": px,
                "stop": pos.stop, "stop_init": pos.init_stop,
                "target": pos.target if pos.target == pos.target else None,
                "unrealized": pos.side * pos.qty * (px - pos.entry),
                "r_now": pos.side * (px - pos.entry) / pos.r_unit if pos.r_unit else 0.0,
                "risk_to_stop": pos.qty * max(0.0, pos.side * (px - pos.stop)),
                "regime": pos.regime, "tier": pos.tier,
                "exit_pending": pending_exits.get(j)})

    dec_arr = np.array(decisions, dtype=DEC_DTYPE) if decisions else \
        np.empty(0, dtype=DEC_DTYPE)
    return Result(cfg=cfg, symbols=syms, hours=hours, t0=t0, t1=t_last,
                  equity=eq_curve, gross=gross_curve, trades=trades,
                  decisions=dec_arr, bots=bots, learner=learner, risk=risk,
                  skipped_fills=skipped, open_positions=open_now,
                  pending=[{"bot": od.bot, "symbol": syms[od.j],
                            "side": "long" if od.side > 0 else "short",
                            "stop": od.stop, "risk_usd": dec.risk_usd}
                           for od, dec in pending_entries])
