"""Bridges from Cody to third-party engines.

* ``market_frames``  — turn Cody's snapshot tape into pandas OHLCV bars
* ``backtesting_py`` — cross-check the Gambler rule with backtesting.py
* ``vbt_sweep``      — sweep Gambler settings with vectorbt, then re-test the
                       best ones out of sample in Cody's own simulator
* ``ohlcv_features`` — Gambler features from plain exchange candles (freqtrade)

These need the optional ``lab`` extra (pandas, numpy, backtesting, vectorbt).
The core desk does not: ``import cody`` never pulls any of them in.
"""


def require(module: str, extra: str = "lab"):
    """Import an optional dependency or fail with the install command."""
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise SystemExit(
            f"'{module}' is not installed. Run:  pip install -e '.[{extra}]'"
        ) from exc
