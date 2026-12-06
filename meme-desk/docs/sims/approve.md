# Simulation: approve

SIMULATION on synthetic replayed bars. Bot doubles call the real `desk` CLI. Evidence for breakout_retest is FORCED to PASS here only to exercise the plumbing (the real exam REJECTED every setup).

```
[12-16 00:00] SIM: sandbox /tmp/sim-approve-4wuf4198; clock 2026-12-16T00:00:00Z; venue fake; policy {'PARANOID': 'YES', 'INSPECTOR': 'YES', 'JUDGE': 'approve', 'HOUND': 'pitch', 'EXIT': 'hold'}
[12-16 00:00] CATALYST: $ desk intel add catalyst --json {"event": "CPI", "at": "2026-12-10T13:30:00Z", "source": "bls.gov CPI schedule"}  ->  {"id": 1, "ok": true}
[12-16 00:00] PULSE: $ desk intel add note --json {"text": "dog narrative heat rising; no paid promo seen on DOGE", "source": "X search"}  ->  {"id": 2, "ok": true}
[12-16 00:00] TRACKER: $ desk intel add wallet --json {"address": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM", "label": "candidate trader", "months_history": 7, "close  ->  {"admitted": false, "id": 3, "ok": true, "why": "< 12 months history"}
[12-16 00:00] QUANT: $ desk evidence --setup breakout_retest  ->  {"ev_2x": 0.22, "label": "SIMULATION-FORCED (real exam: REJECT)", "mae_med": -0.6, "mc_worst5_dd": 0.08, "median_r": 0.4, "mfe_med": 1.4, "n": 60, "oos_pf": 1.5, "regime_rule": "none", "status": "PASS", "t1_rate": 0.45, "version": "1", "why": [], "worst_r": -1
[12-16 00:00] RISK: $ desk report risk  ->  {"generated_at": "2026-12-16T00:00:00Z", "kind": "risk_sheet", "label": "PAPER", "numbers": {"bot_runs_today": 0, "counsel_spent_today": 0.0, "desk_equity": 2000.0, "halts": [], "limits": {"A.agree_pct": 0.005, "A.fill_wait_bars": 2.0, "A.fresh_bars": 2.0, "A.
[12-16 00:00] CHIEF: $ desk status  ->  {"entries_allowed": {"A": [false, ["kill-switch heartbeat stale (never)", "warm-up: lane A feeds lack history for their gates"]], "B": [false, ["kill-switch heartbeat stale (never)", "warm-up: lane B feeds lack history for their gates"]]}, "equity": {"A": 1000
[12-16 00:00] SCRIBE: $ desk report morning  ->  {"court_24h": [], "generated_at": "2026-12-16T00:00:00Z", "halts": [], "kills_24h": [{"gate_failures_by_gate": {}}, {"court_rejections": []}], "kind": "morning", "label": "PAPER", "numbers": {"bot_runs_today": 0, "funnel_24h": {"courts": 0, "gated": 0, "late":
[12-16 00:00] SCRIBE: $ desk report check --text-file /tmp/sim-approve-4wuf4198/brief.txt --against morning  ->  {"ok": true, "unsupported_numbers": []}
[12-16 00:00] SCRIBE: $ desk report check --text-file /tmp/sim-approve-4wuf4198/brief.txt --against morning  ->  {"ok": true, "unsupported_numbers": []}
[12-16 00:00] AUDITOR: $ desk audit reconcile  ->  {"findings": [], "ok": true}
[12-16 00:00] OPS: $ desk integrity  ->  {"changed": [], "code_hash": "3e4880aa2f29", "ok": true, "recorded": true, "release": "v0.1.0"}
[12-16 00:00] MARKET: DOGE breaks its 20-bar high 0.10030 on 5x volume (first pump: never bought)
[12-16 01:00] WEBHOOK: case-open -> HOUND (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (REAL A DOGE/USD breakout_retest score 8/10)
[12-16 01:00] WEBHOOK: case-open -> HOUND (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] WEBHOOK: case-open -> PARANOID (PRACTICE A DOGE/USD momentum score 8/10)
[12-16 01:00] ENGINE: Lane A scan: {'seen': 2, 'gated': 1, 'late': 0, 'watch': 1, 'cases': 1, 'triggers': 0, 'errors': []}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-8d763c  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-8d763c --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-8d763c  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (REAL DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-8d763c --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] HOUND: $ desk case show CASE-20261216010000-a8d9fd  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] HOUND: $ desk pitch CASE-20261216010000-a8d9fd --narrative dog --stage rising --text DOGE reclaimed its 20-bar high on 5x volume; dog narrative is warm. T  ->  {"ok": true}
[12-16 01:00] PARANOID: $ desk case show CASE-20261216010000-a8d9fd  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] WEBHOOK: case-ready -> JUDGE (PRACTICE DOGE/USD: all votes in; check procedure)
[12-16 01:00] PARANOID: $ desk vote CASE-20261216010000-a8d9fd --vote YES --confidence 0.42 --reason gates clean, exit deep enough for our size, not late --risk crowded do  ->  {"case": "READY", "ok": true}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-8d763c  ->  {"breakout": 0.10029999105014557, "candidate_id": "CAND-A-f2edc9682d1a35", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10029999105014557, 0.10130299096064703], "evidence": {"ev_2x": 0.22, "label": "BACKTEST", "mae_med": -0.6, "mc_worst5_dd": 0.08, "me
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-8d763c approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"case": "APPROVED", "counsel": "OFF", "ok": true, "ticket": "TKT-20261216010000-227a36"}
[12-16 01:00] JUDGE: $ desk case show CASE-20261216010000-a8d9fd  ->  {"breakout": 0.10020036088700095, "candidate_id": "CAND-A-12d236c8a1188f", "deadline": "2026-12-16T02:00:00Z", "entry_zone": [0.10020036088700095, 0.10120236449587096], "evidence": {"ev_2x": 0, "label": "BACKTEST", "median_r": 0, "n": 0, "oos_pf": 0, "status":
[12-16 01:00] JUDGE: $ desk judge CASE-20261216010000-a8d9fd approve --reason all required votes present and on time; YES posts match COURT; finder did not vote --confi  ->  {"actor": "JUDGE", "command": "judge", "error": "PermissionDenied: JUDGE cannot approve over: QUANT: NO", "ok": false}
[12-16 02:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 02:00] MARKET: pullback to the level that holds (retest bar)
[12-16 03:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 1, 'errors': []}
[12-16 04:00] ENGINE: Lane A scan: {'seen': 3, 'gated': 3, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 04:00] LEDGER: position POS-20261216030000-d6eb62: qty 982.27 entry 0.10180 stop 0.09985 T1 0.10571 T2 0.10864
[12-16 04:00] MARKET: rally through T1
[12-16 05:00] WEBHOOK: position-event -> EXIT (DOGE/USD: T1 hit, half sold, stop at entry)
[12-16 05:00] ENGINE: manage POS-20261216030000-d6eb62: ['T1', 'trail']
[12-16 05:00] EXIT: $ desk position list  ->  [{"current_stop": 0.10293927222582153, "entry": 0.10180449091589774, "id": "POS-20261216030000-d6eb62", "lane": "A", "mark": 0.10586934262596506, "narratives": ["dog"], "pnl_usd": 3.790727444871486, "qty": 491.1374685, "setup": "breakout_retest", "symbol": "DO
[12-16 05:00] MARKET: rally through T2
[12-16 06:00] ENGINE: Lane A scan: {'seen': 1, 'gated': 1, 'late': 0, 'watch': 0, 'cases': 0, 'triggers': 0, 'errors': []}
[12-16 06:00] ENGINE: manage POS-20261216030000-d6eb62: ['T2']
[12-16 06:00] LEDGER: closed=True pnl $5.23 R=+2.73 (PAPER)
[12-16 06:00] SCRIBE: $ desk report close  ->  {"generated_at": "2026-12-16T06:00:00Z", "halts": [], "kills_24h": [{"gate_failures_by_gate": {"evidence": 7}}, {"court_rejections": []}], "kind": "close", "label": "PAPER", "numbers": {"closed_trades": 1, "equity_A": 1005.23, "equity_B": 1000.0, "funnel_24h":
[12-16 06:00] AUDITOR: $ desk audit reconcile  ->  {"findings": [], "ok": true}
```
