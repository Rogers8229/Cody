"""Score 0-10: source quality 0-3, contract safety 0-3, timing 0-2, trade quality 0-2. Under min_score -> watchlist."""
from __future__ import annotations


def score(lane: str, gate_results: list[dict], snap: dict, entry: float, stop: float, qty_ok: bool) -> dict:
    passed = {r["gate"]: r["passed"] for r in gate_results}
    srcs = {s for s, v in (snap.get("prices") or {}).items() if v}
    source = min(3, len(srcs) + (1 if snap.get("onchain_confirmed") else 0))
    if lane == "A":
        contract = 3 if passed.get("event", False) else 0          # listed spot coin on a US venue, no delisting
    else:
        rug_keys = ["mint_authority", "freeze_authority", "token_extensions", "lp", "top10", "dev_holdings",
                    "bundled", "deployer"]
        ok = sum(1 for k in rug_keys if passed.get(k))
        contract = 3 if ok == len(rug_keys) and (snap.get("rug") or {}).get("source", "").find("onchain") >= 0 \
            else (2 if ok == len(rug_keys) else 0)
    lab = (snap.get("regime") or {}).get("regime")
    timing = 0 if not passed.get("late", False) else (2 if lab == "CALM" else 1)
    risk_pct = (entry - stop) / entry if entry > 0 else 1
    trade = (1 if 0.01 <= risk_pct <= 0.15 and snap.get("stop_at_structure") else 0) + (1 if qty_ok else 0)
    total = source + contract + timing + trade
    return {"total": total, "source": source, "contract": contract, "timing": timing, "trade": trade}
