# Webhooks: Engine event → owning routine

The Engine POSTs each event to its owners' on-call webhook routines with `Authorization: Bearer <key>` and a JSON body:
`{"event", "id", "lane", "deadline", "summary"}`. Never a key or a secret. A `200` means the run was accepted;
anything else means that Bot is offline: its vote counts as NO, the owner gets one Telegram alert, the Engine retries
once after 10 minutes, then stops calling that seat until OPS runs `desk --as OPS bot online <SEAT>`.
Every call counts against BOT_RUN_CAP (60 Engine-triggered runs a day); at the cap the desk soft-halts new entries.

| Engine event | Owning routine(s) | When the Engine sends it |
|---|---|---|
| `case-open` | HOUND on-call, PARANOID on-call, INSPECTOR on-call (Lane B only) | a candidate passed every code gate and scored >= 8 (or the daily PRACTICE case) |
| `case-ready` | JUDGE on-call | every required vote is in (or a PRACTICE case reached its deadline) |
| `position-event` | EXIT on-call | T1 hit; time stop within 2 h (Lane B on-chain red flags when wired) |
| `book-review` | EXIT on-call | once a day at 14:00 Central while positions are open |
| `limit-event` | RISK on-call | any halt is raised (daily/weekly loss, drawdown, stale data, budget cap, STOP) |
| `trade-closed-loss` | COACH on-call | a PAPER position closes below 0R |
| `incident` | OPS on-call, AUDITOR on-call | integrity failure, venue/ledger mismatch, rule breach, leaked key, impersonation, vote mismatch |

## How each URL and key reach the Engine (never through chat)

1. In each on-call Bot's chat: *"Create a routine named `<SEAT> on-call` with a webhook trigger. When it fires, read
   CONSTITUTION.md and do your job for the event in the JSON body, using only your desk commands."*
2. Open that routine. Its **Webhook** section shows the URL (desktop: **POST to**; phone: **URL**) and the key.
3. In OPS's chat, OPS asks for `WEBHOOK_<SEAT>_URL` and `WEBHOOK_<SEAT>_KEY` with the **secure secret card**.
   Copy the URL and key from the routine into the card. Nine seats: HOUND, PARANOID, INSPECTOR, JUDGE, EXIT, RISK,
   COACH, OPS, AUDITOR.
4. If `desk doctor` reports that programs can't read secret-card values (the `MEMEDESK_DUMMY` check), put the same
   lines in `/workspace/meme-desk/.env` yourself and have OPS run `chmod 600 /workspace/meme-desk/.env`.
5. The webhook host is allowed automatically because it is configured (https only). Every other host must be listed
   in `data/SOURCES.md`.
6. Test: OPS runs `desk --as OPS doctor`; then the PRACTICE drill in SETUP.md proves each on-call routine wakes.
