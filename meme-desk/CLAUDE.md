# CLAUDE.md — for every future Claude Code session on meme-desk

Read MASTER_PROMPT.md (the spec), CONSTITUTION.md (limits and rules), HANDOFF.md (state), GROKBOT_FACTS.md, data/SOURCES.md.

## Ground rules
- Paper only. Never add a live-order path, a withdraw/transfer call, account-wide cancel/close, wallet signing, or any seed-phrase/private-key handling. `tests/test_isolation.py` fails the build if you do.
- Every HTTP call goes through `engine/net.py`, which only allows hosts in `data/SOURCES.md` (`allowed-hosts` block) plus configured webhook hosts. A new source: verify docs first, add a row and the host, then code.
- Dependencies: stdlib + PyYAML + jsonschema, pinned in `requirements.txt`. Keep it that way unless the owner agrees.
- Risk-direction rule lives in `engine/permissions.py`. Bots can only reduce risk. Anything riskier comes from the pipeline or the owner's Telegram.
- The DB (`runtime/desk.db`) is the source of truth. Ledger tables are append-only (SQLite triggers block UPDATE/DELETE). Corrections are new rows pointing to the old.
- Every number in a report comes from `desk report` JSON; SCRIBE text is checked by `engine/reports.py:check_numbers`.
- Never invent an API field. Unknown → "not sure" + how to check, and the gate FAILS closed.

## Workflow
- `bash bootstrap.sh` → venv, pinned packages, migrations, selftest.
- `.venv/bin/python -m pytest -q` before every commit. Tests come first for any risk, gate, permission or kill-switch change.
- COACH's CHANGE REQUEST → implement approved rules as code + a named test, bump version in `engine/__init__.py`, tag `vX.Y.Z`, `bash scripts/release.sh`.
- End every session by updating HANDOFF.md: built, tested, UNTESTED, broken, next step.
