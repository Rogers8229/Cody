# desk.py -- the loop. scan -> watch -> RUG, SNIPER, LIQUIDITY -> NARRATIVE -> COURT -> paper buy
# the EXIT GUARD runs on its own thread: a Grok call can take minutes, an exit can't wait that long
import threading, time, datetime as dt
from collections import defaultdict
from config import (TICKET_USD, MAX_OPEN, SCAN_EVERY_S, GUARD_EVERY_S, MIN_SIGHTINGS, SNIPER,
                    DAILY_LOSS_LIMIT_USD)
from facts import new_solana_tokens, chain, market
from agents import run_rules
from prompts import Narrative, Ruling, NARRATIVE_PROMPT, COURT_PROMPT
from grok import ask
import guard, ledger

seen = defaultdict(list)     # mint -> market snapshots, oldest first
done = set()                 # judged once, never again
book = {}                    # open paper positions
book_lock = threading.Lock() # the scan thread adds positions, the guard thread removes them
_halt_day = None             # UTC day the daily loss limit was hit (logged once per day)


def daily_limit_hit() -> bool:
    """Daily loss limit: once realized paper losses today reach the limit, judge nothing new until
    00:00 UTC. Coins stay on watch and open positions stay with the guard. Read from the ledger,
    so a restart mid-day still knows."""
    global _halt_day
    pnl = ledger.realized_usd_today(TICKET_USD)
    if pnl > -DAILY_LOSS_LIMIT_USD:
        return False
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if _halt_day != today:
        _halt_day = today
        why = f"realized ${pnl:.2f} today, limit -${DAILY_LOSS_LIMIT_USD}: nothing new until 00:00 UTC"
        ledger.log("", "", "HALT", "daily_limit", why)
        print("HALT", why)
    return True


def judge(mint: str):
    m = market(mint)
    if m is None:
        return
    seen[mint].append(m)
    if len(seen[mint]) < MIN_SIGHTINGS or mint in done:
        return
    if m["age_min"] is not None and m["age_min"] < SNIPER["min_age_min"]:
        return                                   # too young: keep watching, judge it once it's old enough
    if daily_limit_hit():
        return                                   # daily loss limit: keep watching, judge it tomorrow
    done.add(mint)
    c = chain(mint)
    sym = c["symbol"] or mint[:6]
    report = run_rules(c, m, seen[mint])
    vetoes = {k: v for k, v in report.items() if v}
    if vetoes:                                   # one veto kills. no vote, no override
        for agent, why in vetoes.items():
            ledger.log(mint, sym, "VETO", agent, why, m["price"])
        return
    size = TICKET_USD
    since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    story = ask(NARRATIVE_PROMPT, {"mint": mint, "symbol": sym}, Narrative, x_from=since)
    ruling = ask(COURT_PROMPT, {"chain": c, "market": m, "narrative": story.model_dump()}, Ruling)
    with book_lock:
        full = len(book) >= MAX_OPEN
    if ruling.verdict != "BUY" or full:
        ledger.log(mint, sym, "PASS", "court", f"{ruling.likely_death} | {ruling.why}", m["price"])
        return
    with book_lock:
        book[mint] = {"mint": mint, "symbol": sym, "entry": m["price"], "entry_liq": m["liq"],
                      "peak": m["price"], "opened": time.time(), "half_taken": False, "usd": size}
    ledger.log(mint, sym, "BUY", "court", ruling.likely_death, m["price"])
    print(f"PAPER BUY {sym} ${size:.0f} | watch for: {ruling.likely_death}")


def guard_loop(stop: threading.Event, every_s: float | None = None):
    """EXIT GUARD on its own clock, so a slow scan or Grok call never delays an exit."""
    while not stop.is_set():
        try:
            guard.sweep(book, book_lock)
        except Exception as e:                   # the guard must never die quietly
            print("guard loop error", e)
        stop.wait(GUARD_EVERY_S if every_s is None else every_s)


def scan_once():
    try:
        fresh = new_solana_tokens()
    except Exception as e:
        print("feed error", e); fresh = []
    for mint in set(fresh) | {k for k in seen if k not in done}:
        try:
            judge(mint)
        except Exception as e:
            print("skip", mint[:6], e)


def main():
    stop = threading.Event()
    threading.Thread(target=guard_loop, args=(stop,), name="exit-guard", daemon=True).start()
    try:
        while True:
            started = time.time()
            scan_once()
            time.sleep(max(0.0, SCAN_EVERY_S - (time.time() - started)))
    finally:
        stop.set()


if __name__ == "__main__":
    main()
