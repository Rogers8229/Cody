"""`desk selftest`: the gate OPS must pass before any deploy. Runs the offline test suite (no network) in a throwaway
DESK_HOME and checks the schemas, permissions and limits load. Returns ok/false and the pytest summary line."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

from .util import code_root


def run() -> dict:
    env = {**os.environ, "DESK_HOME": tempfile.mkdtemp(prefix="selftest-"), "PYTHONPATH": str(code_root())}
    for k in list(env):
        if k.startswith(("WEBHOOK_", "TELEGRAM_", "ALPACA_", "ANTHROPIC_", "HELIUS_", "JUPITER_", "XAI_")):
            env.pop(k)
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                       cwd=str(code_root()), env=env, capture_output=True, text=True, timeout=1800)
    tail = [ln for ln in p.stdout.strip().splitlines() if ln.strip()][-1:] or ["(no output)"]
    return {"ok": p.returncode == 0, "summary": tail[0], "returncode": p.returncode,
            "failures": [ln for ln in p.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))][:20]}
