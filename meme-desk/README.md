# meme-desk: a paper-only, multi-agent meme-coin desk for Grok Bot

Three layers: a Python **Engine** (every gate, order, stop and the kill switch), **15 Grok Bots** in 5 group chats that
research, argue, judge, guard, audit and report through the `desk` CLI, and **Claude** (COUNSEL review via the API;
Claude Code as the builder in the weekly change loop). Paper only: nothing here can place a live order.

Start here:
- **To set it up in Grok Bot:** `HANDOFF_CHECKLIST.md` → `GROKBOT_START.md` (paste into CHIEF with the release zip).
- **The rules every Bot reads:** `CONSTITUTION.md`.
- **What was built, tested and not tested:** `HANDOFF.md`.
- **The Grok Bot kit:** `grokbot/` (15 founding messages, 5 rooms, routines, skills, webhooks, SETUP and drills).
- **Simulation transcripts:** `docs/sims/` (Bot doubles calling the real CLI).
- **Lane A evidence:** `data/evidence_laneA_2026-12-06.json` (BACKTEST: every setup REJECTs); venue cost test: `docs/venue_test_2026-12-06.md`.

```
bash bootstrap.sh                       # venv, pinned deps, DB, limits, strategy book, selftest
bin/desk --as OPS doctor                # feeds, keys (names only), supervisor, integrity
bin/desk --as OPS up                    # supervisor: Engine loop + kill switch (or: bin/desk --as OPS tick)
bin/desk --as CHIEF status
.venv/bin/python -m pytest -q tests     # 119 tests
```
