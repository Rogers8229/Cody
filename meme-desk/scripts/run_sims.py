"""Run every Bot-double simulation and write its transcript to docs/sims/<name>.md."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import sim  # noqa: E402

out = ROOT / "docs" / "sims"
out.mkdir(parents=True, exist_ok=True)
for name, fn in sim.SCENARIOS.items():
    text, _ = fn()
    (out / f"{name}.md").write_text(
        f"# Simulation: {name}\n\nSIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. "
        f"Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED "
        f"every setup).\n\n```\n{text}\n```\n")
    print(name, "ok", len(text.splitlines()), "lines")
