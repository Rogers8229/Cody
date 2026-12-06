# Simulation: downtime_settle

SIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED every setup).

```
[12-16 00:00] SIM: sandbox /tmp/sim-downtime-sgjdnr9z; clock 2026-12-16T00:00:00Z; venue virtual; policy {'PARANOID': 'YES', 'INSPECTOR': 'YES', 'JUDGE': 'approve', 'HOUND': 'pitch', 'EXIT': 'hold'}
[12-16 00:00] MARKET: DOGE breaks its 20-bar high 0.10030 on 5x volume (first pump: never bought)
[12-16 01:00] WEBHOOK: case-open -> HOUND (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> HOUND (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] ENGINE: Lane A scan: {'seen': 2, 'gated': 1, 'late': 0, 'watch': 1, 'cases': 1, 'triggers': 0, 'errors': []}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-16c987  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-16c987 --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-16c987  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (REAL DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-16c987 --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-7fbe60  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-7fbe60 --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-7fbe60  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (PRACTICE DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-7fbe60 --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-16c987  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-16c987 approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"case": "APPROVED", "counsel": "OFF", "ok": true, "ticket": "TKT-20261216010000-62b892"}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-7fbe60  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-7fbe60 approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"actor": "JUDGE", "command": "judge", "error": "PermissionDenied: JUDGE cannot approve over: QUANT: NO", "ok": false}
[12-16 02:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 02:00] MARKET: pullback to the level that holds (retest bar)
[12-16 03:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 1, 'errors': []}
[12-16 03:00] MARKET: a small dip lets the resting limit fill at a live quote (virtual venue: no chasing)
[12-16 04:00] ENGINE: Lane A scan: {'seen': 2, 'gated': 2, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 04:00] LEDGER: virtual position POS-20261216040000-c5a440 entry 0.10166 stop 0.09985
[12-16 04:00] SIM: computer goes down for 5 hours (no Engine, no kill switch)
[12-16 09:00] WEBHOOK: trade-closed-loss -> COACH (DOGE/USD breakout_retest closed -2.88R: run the loss loop before the next case)
[12-16 09:00] ENGINE: settle after downtime: {"seconds": 18000.0, "effects": {"POS-20261216040000-c5a440": ["2026-12-16T07:00:00Z stop @ 0.0968556"]}, "logged_as_downtime": true}
[12-16 09:00] LEDGER: closed=True pnl $-5.10 R=-2.88: filled at the gap open 0.09686, not at the stop 0.09985
```
