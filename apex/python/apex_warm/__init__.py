"""APEX DESK warm path (Python 3.12 + uvloop).

The warm path hosts the agents with a ~2 s budget (sentiment, narrative, wallet
analytics, memory, evolution). It shares the event bus with the Rust hot path; the
wire format is defined once in ``apex/rust/crates/apex-core`` and mirrored here.
"""

__all__ = ["bus"]
