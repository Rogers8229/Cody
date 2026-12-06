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


def report():
    if not os.path.exists(FILE):
        print("ledger is empty"); return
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
