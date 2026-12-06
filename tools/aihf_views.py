"""Ask ai-hedge-fund's investor agents for their view on one ticker.

Runs inside the environment where `aihf` is installed (it does not import
cody). Prints one JSON object on stdout:

    {"ticker": ..., "date": ..., "views": [{"investor", "conviction",
     "signal", "rationale", "abstained", "horizon_days", "approach"}, ...]}

Usage: python tools/aihf_views.py --ticker AAPL --date 2026-12-04 \
           [--agents buffett,munger,graham,lynch,druckenmiller] [--model ID]
"""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--agents", default="buffett,munger,graham,lynch,druckenmiller")
    ap.add_argument("--model", default="")
    args = ap.parse_args()

    from hedge_fund.data.cached import CachedDataClient
    from hedge_fund.data.client import FDClient
    from hedge_fund.llm.client import make_llm
    from hedge_fund.signals import ALPHA_MODEL_REGISTRY, LLMAgent

    views, errors = [], []
    with FDClient() as raw:
        data = CachedDataClient(raw)
        for name in [a.strip() for a in args.agents.split(",") if a.strip()]:
            cls = ALPHA_MODEL_REGISTRY.get(name)
            if cls is None:
                errors.append(f"unknown agent {name!r}")
                continue
            try:
                if issubclass(cls, LLMAgent):
                    llm = make_llm(args.model or None)
                    model = cls(llm=llm, blind=False)
                else:
                    model = cls()
                sig = model.predict(args.ticker, args.date, data)
            except Exception as exc:  # missing key, data error: report, go on
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            v = float(sig.value)
            views.append({
                "investor": name,
                "conviction": round(v, 3),
                "signal": "bullish" if v > 0.15 else "bearish" if v < -0.15 else "neutral",
                "rationale": sig.reasoning or "",
                "abstained": bool(sig.metadata.get("abstained", False)),
                "horizon_days": sig.horizon_days,
                "approach": getattr(cls, "investment_approach", None),
            })
    json.dump({"ticker": args.ticker, "date": args.date, "views": views,
               "errors": errors}, sys.stdout)
    return 0 if views and not all(v["abstained"] for v in views) else 1


if __name__ == "__main__":
    raise SystemExit(main())
