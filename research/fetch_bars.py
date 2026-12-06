"""Download daily bars, adjusted for splits and dividends, into data/<SYMBOL>.csv.

Usage:  python -m research.fetch_bars SPY

A stopgap so Section III can run. Section IV replaces it with the full data
pipeline: delisting coverage and the validation checks of Section IV-B.
"""
import sys
from pathlib import Path

import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent


def fetch(symbol: str, start: str = "2010-01-01") -> Path:
    df = yf.download(symbol, start=start, auto_adjust=True, progress=False,
                     multi_level_index=False)
    if df.empty:
        raise SystemExit(f"no bars returned for {symbol}")
    df = df[["Open", "High", "Low", "Close", "Volume"]]
    df.columns = [c.lower() for c in df.columns]
    df.index.name = "date"
    out = ROOT / "data" / f"{symbol}.csv"
    df.to_csv(out, float_format="%.6f")
    return out


if __name__ == "__main__":
    for sym in sys.argv[1:] or ["SPY"]:
        print(fetch(sym))
