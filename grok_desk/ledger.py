# ledger.py -- every decision, every veto, every exit. the desk learns from this file only
import csv, os, threading, time
from collections import Counter

FILE = "ledger.csv"
COLS = ["ts", "mint", "symbol", "event", "agent", "reason", "price", "pnl_pct"]
_write_lock = threading.Lock()   # the scan thread and the guard thread both write here


def log(mint, symbol, event, agent="", reason="", price="", pnl_pct=""):
    with _write_lock:
        new = not os.path.exists(FILE)
        with open(FILE, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(COLS)
            w.writerow([int(time.time()), mint, symbol, event, agent, reason, price, pnl_pct])


def realized_usd_today(ticket_usd: float) -> float:
    """Realized paper P&L for the current UTC day, from HALF and EXIT rows (flat tickets).
    A HALF books half the ticket; the EXIT after it books the other half."""
    with _write_lock:
        if not os.path.exists(FILE):
            return 0.0
        with open(FILE, newline="") as f:
            rows = list(csv.DictReader(f))
    today = time.strftime("%Y-%m-%d", time.gmtime())
    halved, total = set(), 0.0
    for r in rows:                                   # rows are in time order
        if r.get("event") not in ("HALF", "EXIT") or not r.get("pnl_pct"):
            continue
        pnl = float(r["pnl_pct"]) / 100
        if r["event"] == "HALF":
            usd = ticket_usd / 2 * pnl
            halved.add(r["mint"])
        else:
            usd = (ticket_usd / 2 if r["mint"] in halved else ticket_usd) * pnl
            halved.discard(r["mint"])
        if time.strftime("%Y-%m-%d", time.gmtime(int(r["ts"]))) == today:
            total += usd
    return round(total, 2)


def report():
    if not os.path.exists(FILE):
        print("ledger is empty"); return
    from config import TICKET_USD, DAILY_LOSS_LIMIT_USD
    print(f"realized today (UTC): ${realized_usd_today(TICKET_USD):+.2f} | daily loss limit -${DAILY_LOSS_LIMIT_USD}")
    rows = list(csv.DictReader(open(FILE)))
    vetoes = Counter(r["agent"] for r in rows if r["event"] == "VETO")
    exits = [r for r in rows if r["event"] == "EXIT"]
    print("vetoes by agent:", dict(vetoes.most_common()))
    print("court passes:", sum(r["event"] == "PASS" for r in rows),
          "| paper buys:", sum(r["event"] == "BUY" for r in rows))
    for why, n in Counter(r["reason"].split(":")[0] for r in exits).most_common():
        pnl = [float(r["pnl_pct"]) for r in exits if r["reason"].startswith(why)]
        print(f"exit {why:<12} x{n}  avg {sum(pnl) / len(pnl):+.1f}%")


if __name__ == "__main__":
    report()
