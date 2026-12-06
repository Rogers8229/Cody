# Simulation: bot_offline

SIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED every setup).

```
[12-16 00:00] SIM: sandbox /tmp/sim-offline-wxl98anq; clock 2026-12-16T00:00:00Z; venue fake; policy {'PARANOID': 'YES', 'INSPECTOR': 'YES', 'JUDGE': 'approve', 'HOUND': 'pitch', 'EXIT': 'hold'}
[12-16 00:00] MARKET: DOGE breaks its 20-bar high 0.10030 on 5x volume (first pump: never bought)
[12-16 01:00] WEBHOOK: case-open -> HOUND (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID: HTTP 503 (Bot offline)
[12-16 01:00] WEBHOOK: case-open -> HOUND (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] ENGINE: Lane A scan: {'seen': 2, 'gated': 1, 'late': 0, 'watch': 1, 'cases': 1, 'triggers': 0, 'errors': []}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-365ee1  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-365ee1 --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-0d312c  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-0d312c --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:11] WEBHOOK: case-open -> PARANOID: HTTP 503 (Bot offline)
[12-16 01:11] WEBHOOK: limit-event -> RISK (SOFT halt B: stale:B | data source failed: launch feed: RuntimeError)
[12-16 01:11] RISK: $ desk report risk  ->  {"generated_at": "2026-12-16T01:11:00Z", "kind": "risk_sheet", "label": "PAPER", "numbers": {"bot_runs_today": 3, "counsel_spent_today": 0.0, "desk_equity": 2000.0, "halts": ["stale:B | data source failed: launch feed: RuntimeError"], "limits": {"A.agree_pct":
[12-16 02:06] WEBHOOK: case-ready -> JUDGE (PRACTICE case: deadline reached; rule on procedure)
[12-16 02:06] JUDGE: $ desk case show CASE-20261216010000-0d312c  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 02:06] JUDGE: $ desk judge CASE-20261216010000-0d312c approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"actor": "JUDGE", "command": "judge", "error": "PermissionDenied: JUDGE cannot approve over: PARANOID: NO; QUANT: NO", "ok": false}
[12-16 02:06] CHIEF: $ desk case list  ->  [{"deadline": "2026-12-16T02:00:00Z", "id": "CASE-20261216010000-365ee1", "kind": "REAL", "lane": "A", "opened_at": "2026-12-16T01:00:00Z", "status": "REJECTED"}, {"deadline": "2026-12-16T02:00:00Z", "id": "CASE-20261216010000-0d312c", "kind": "PRACTICE", "lan
[12-16 02:06] OPS: $ desk bot online PARANOID  ->  {"note": "seat marked online; webhooks resume", "ok": true, "seat": "PARANOID"}
```
