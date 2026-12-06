# CLAUDE.md: for every future Claude Code session on meme-desk

Read first: MASTER_PROMPT.md (v3 spec), CONSTITUTION.md (limits, rules, known risks), HANDOFF.md (state),
GROKBOT_FACTS.md, data/SOURCES.md.

## Ground rules
- Paper only. Never add a live-order path, a withdraw/transfer call, account-wide cancel/close, wallet signing, or
  any seed-phrase/private-key handling. `tests/test_isolation.py` fails the build if you do.
- Every HTTP call goes through `engine/net.py`, which allows only hosts in `data/SOURCES.md` (`allowed-hosts`) plus
  configured https webhook hosts. A new source: verify its docs, add a row and the host, then code.
- Dependencies: stdlib + PyYAML + jsonschema (+ anthropic for COUNSEL), pinned in requirements.txt.
- Limits live in the database after first start (`engine/limits.py`); config/desk.yaml only seeds them. Raising a
  limit is the owner's alone (Telegram LIMIT + one-time code).
- Risk direction lives in `engine/permissions.py`: Bots can only reduce risk. Riskier = Engine pipeline or owner.
- The DB is the source of truth; ledger tables are append-only (SQLite triggers). Corrections are new rows.
- Every report number comes from `desk report` JSON; SCRIBE's text passes `reports.check_numbers`.
- Never invent an API field. Unknown → "not sure" + how to check, and the gate FAILS closed.
- COUNSEL uses the official `anthropic` SDK, model `claude-opus-5-5`, server-side refusal fallback; any refusal,
  malformed output or error = NO.

## Workflow
- `bash bootstrap.sh` → venv, pinned packages, migrations, first-start limits, strategy book, selftest.
- `.venv/bin/python -m pytest -q tests` before every commit (119 tests incl. 8 Bot-double simulations, kit lint).
- Kit changes: edit `scripts/build_kit.py`, run it, keep `tests/test_kit_lint.py` green.
- Simulations: `.venv/bin/python scripts/run_sims.py` → docs/sims/*.md.
- Lane A evidence: `bin/desk --as QUANT backtest --data <dir of Alpaca bar JSON + halfspreads.json>`. Venue/cost
  experiments: add `--research --spreads --fee-entry --fee-exit` (never changes the strategy book).
- COACH's CHANGE REQUEST → implement approved rules as code + a named test → bump `engine/__init__.py` VERSION →
  `bash scripts/release.sh` → tag `vX.Y.Z` → OPS deploys only if `desk selftest` passes, then `integrity record`.
- End every session by updating HANDOFF.md: built, tested, UNTESTED, broken, next step.
