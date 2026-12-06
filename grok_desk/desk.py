# desk.py -- the loop. scan -> watch -> RUG, SNIPER, LIQUIDITY -> NARRATIVE -> COURT -> paper buy
import time, datetime as dt
from collections import defaultdict
from config import TICKET_USD, MAX_OPEN, SCAN_EVERY_S, GUARD_EVERY_S, MIN_SIGHTINGS, SNIPER
from facts import new_solana_tokens, chain, market
from agents import run_rules
from prompts import Narrative, Ruling, NARRATIVE_PROMPT, COURT_PROMPT
from grok import ask
import guard, ledger

seen = defaultdict(list)     # mint -> market snapshots, oldest first
done = set()                 # judged once, never again
book = {}                    # open paper positions


def judge(mint: str):
    m = market(mint)
    if m is None:
        return
    seen[mint].append(m)
    if len(seen[mint]) < MIN_SIGHTINGS or mint in done:
        return
    if m["age_min"] is not None and m["age_min"] < SNIPER["min_age_min"]:
        return                                   # too young: keep watching, judge it once it's old enough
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
    if ruling.verdict != "BUY" or len(book) >= MAX_OPEN:
        ledger.log(mint, sym, "PASS", "court", f"{ruling.likely_death} | {ruling.why}", m["price"])
        return
    book[mint] = {"mint": mint, "symbol": sym, "entry": m["price"], "entry_liq": m["liq"],
                  "peak": m["price"], "opened": time.time(), "half_taken": False, "usd": size}
    ledger.log(mint, sym, "BUY", "court", ruling.likely_death, m["price"])
    print(f"PAPER BUY {sym} ${size:.0f} | watch for: {ruling.likely_death}")


def main():
    last_scan = 0
    while True:
        if time.time() - last_scan > SCAN_EVERY_S:
            last_scan = time.time()
            try:
                fresh = new_solana_tokens()
            except Exception as e:
                print("feed error", e); fresh = []
            for mint in set(fresh) | {k for k in seen if k not in done}:
                try:
                    judge(mint)
                except Exception as e:
                    print("skip", mint[:6], e)
        guard.sweep(book)
        time.sleep(GUARD_EVERY_S)


if __name__ == "__main__":
    main()
