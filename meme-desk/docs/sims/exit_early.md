# Simulation: exit_early

SIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED every setup).

```
[12-16 00:00] SIM: sandbox /tmp/sim-exit-early-i8i_tvb8; clock 2026-12-16T00:00:00Z; venue fake; policy {'PARANOID': 'YES', 'INSPECTOR': 'YES', 'JUDGE': 'approve', 'HOUND': 'pitch', 'EXIT': 'early'}
[12-16 00:00] MARKET: DOGE breaks its 20-bar high 0.10030 on 5x volume (first pump: never bought)
[12-16 01:00] WEBHOOK: case-open -> HOUND (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> HOUND (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] ENGINE: Lane A scan: {'seen': 2, 'gated': 1, 'late': 0, 'watch': 1, 'cases': 1, 'triggers': 0, 'errors': []}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-e00295  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-e00295 --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-e00295  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (REAL DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-e00295 --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-67ec29  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-67ec29 --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-67ec29  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (PRACTICE DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-67ec29 --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-e00295  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-e00295 approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"case": "APPROVED", "counsel": "OFF", "ok": true, "ticket": "TKT-20261216010000-35d6b5"}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-67ec29  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-67ec29 approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"actor": "JUDGE", "command": "judge", "error": "PermissionDenied: JUDGE cannot approve over: QUANT: NO", "ok": false}
[12-16 02:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 02:00] MARKET: pullback to the level that holds (retest bar)
[12-16 03:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 1, 'errors': []}
[12-16 04:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 04:00] MARKET: rally through T1 (EXIT is woken)
[12-16 05:00] WEBHOOK: position-event -> EXIT (DOGE/USD: T1 hit, half sold, stop at entry)
[12-16 05:00] ENGINE: manage POS-20261216030000-5a3f45: ['T1', 'trail']
[12-16 05:00] EXIT: $ desk position list  ->  [{"current_stop": 0.10293927222582153, "entry": 0.10180449091589774, "id": "POS-20261216030000-5a3f45", "lane": "A", "mark": 0.10586934262596506, "narratives": ["dog"], "pnl_usd": 3.6907274449707685, "qty": 491.1374685, "setup": "breakout_retest", "symbol": "D
[12-16 05:00] EXIT: $ desk tighten POS-20261216030000-5a3f45 --stop 0.0001 --reason try to widen --source test: widening must be refused  ->  {"actor": "EXIT", "command": "tighten", "error": "PermissionDenied: refused: stop POS-20261216030000-5a3f45 would make the desk riskier (0.10293927222582153 -> 0.0001); only the Engine pipeline or the owner on Telegram can do that", "ok": false}
[12-16 05:00] EXIT: $ desk exit POS-20261216030000-5a3f45 --reason thesis weakening: volume faded after T1 --source alpaca 1H bars, last 3 closes  ->  {"ok": true, "order_id": "MEME-POS-20261216030000-5a3f45-X2", "sold": 491.1374685}
[12-16 05:00] LEDGER: closed=True pnl $3.64 (PAPER)
```
