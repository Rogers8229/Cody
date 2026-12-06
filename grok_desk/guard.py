# guard.py -- EXIT GUARD. watches open paper positions. it never asks Grok, it just leaves
# desk.py runs sweep() on its own thread, so it shares the book with the scan thread through a lock
import contextlib, time
from config import EXIT
from facts import market
import ledger


def check(pos: dict) -> str | None:
    """pos = {mint, symbol, entry, entry_liq, peak, opened, half_taken}. returns exit reason or None"""
    m = market(pos["mint"])
    if m is None:
        return "pair_gone: no priced pool left"
    p = m["price"]
    pos["peak"] = max(pos["peak"], p)
    pnl = (p / pos["entry"] - 1) * 100
    pos["last"] = p
    if pos["entry_liq"] and (1 - m["liq"] / pos["entry_liq"]) * 100 > EXIT["lp_drop_pct"]:
        return f"lp_pull: liquidity -{(1 - m['liq'] / pos['entry_liq']) * 100:.0f}%"
    if m["chg_5m"] <= EXIT["flash_5m_pct"]:
        return f"flash_dump: {m['chg_5m']}% in 5m"
    if pnl <= EXIT["stop_pct"]:
        return f"stop: {pnl:.0f}%"
    if not pos["half_taken"] and pnl >= EXIT["take_half_pct"]:
        pos["half_taken"] = True                         # book half, let the rest ride
        ledger.log(pos["mint"], pos["symbol"], "HALF", reason="take_half", price=p, pnl_pct=round(pnl, 1))
    if pos["half_taken"] and p < pos["peak"] * (1 - EXIT["trail_pct"] / 100):
        return f"trail: {EXIT['trail_pct']}% off peak"
    if time.time() - pos["opened"] > EXIT["max_hold_h"] * 3600:
        return "time: young memes bleed after day one"
    return None


def sweep(book: dict, lock=None):
    if lock is None:
        lock = contextlib.nullcontext()
    with lock:
        positions = list(book.items())          # snapshot; the price checks run outside the lock
    for mint, pos in positions:
        try:
            why = check(pos)
        except Exception as e:
            print("guard error", mint, e); continue
        if why:
            pnl = (pos.get("last", pos["entry"]) / pos["entry"] - 1) * 100
            ledger.log(mint, pos["symbol"], "EXIT", "guard", why, pos.get("last", ""), round(pnl, 1))
            print(f"EXIT {pos['symbol']} {why} {pnl:+.1f}%")
            with lock:
                book.pop(mint, None)
