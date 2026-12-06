# Simulation: tampered_file

SIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED every setup).

```
[12-16 00:00] SIM: sandbox /tmp/sim-tamper-ztsn38pt; clock 2026-12-16T00:00:00Z; venue fake; policy {'PARANOID': 'YES', 'INSPECTOR': 'YES', 'JUDGE': 'approve', 'HOUND': 'pitch', 'EXIT': 'hold'}
[12-16 00:00] OPS: $ desk integrity record  ->  {"code_hash": "3e4880aa2f29", "files": 80, "ok": true, "release": "v0.1.0", "source": "working tree (no RELEASE_MANIFEST.json: dev checkout)"}
[12-16 00:00] AUDITOR: $ desk integrity  ->  {"changed": [], "code_hash": "3e4880aa2f29", "ok": true, "recorded": true, "release": "v0.1.0"}
[12-16 00:00] SIM: a Bot 'helpfully' edits engine/risk.py on the shared computer
[12-16 00:00] WEBHOOK: incident -> OPS (integrity: files changed outside a deploy: ['engine/risk.py'])
[12-16 00:00] WEBHOOK: incident -> AUDITOR (integrity: files changed outside a deploy: ['engine/risk.py'])
[12-16 00:00] WEBHOOK: limit-event -> RISK (HARD halt DESK: integrity check failed: 1 file(s) changed)
[12-16 00:00] KILLSWITCH: actions: [{"halt": "HALT-20261216000000-e4b814", "orders_cancelled": 0, "positions_closed": []}]
[12-16 00:00] AUDITOR: $ desk integrity  ->  {"changed": ["engine/risk.py"], "code_hash": "3e4880aa2f29", "ok": false, "recorded": true, "release": "v0.1.0"}
[12-16 00:00] CHIEF: $ desk status  ->  {"entries_allowed": {"A": [false, ["desk OFF (hard kill): owner RESUME needed", "HARD DESK: integrity check failed: 1 file(s) changed", "integrity not verified (no deploy record, or files changed)", "warm-up: lane A feeds lack history for their gates"]], "B": 
```
