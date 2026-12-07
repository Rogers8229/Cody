"""Exchange errors: the real ccxt classes when ccxt is installed, look-alikes
otherwise. The paper exchange raises the same classes a real exchange would,
so the engine handles one set and backtests run without ccxt installed."""
from __future__ import annotations

try:
    from ccxt import (  # noqa: F401
        ExchangeError,
        InsufficientFunds,
        InvalidOrder,
        NetworkError,
        OrderNotFound,
    )
except ImportError:  # pragma: no cover - only without ccxt
    class _BaseError(Exception):
        pass

    class ExchangeError(_BaseError):
        pass

    class NetworkError(_BaseError):
        pass

    class InsufficientFunds(ExchangeError):
        pass

    class InvalidOrder(ExchangeError):
        pass

    class OrderNotFound(InvalidOrder):
        pass


class StartupError(RuntimeError):
    """The bot refused to start. The message says why and what to change."""
