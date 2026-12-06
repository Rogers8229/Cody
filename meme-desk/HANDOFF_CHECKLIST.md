# HANDOFF CHECKLIST (phone)

## Have ready (10 minutes)
- [ ] Grok Bot app, signed in
- [ ] Telegram app
- [ ] Alpaca login (you'll make a NEW paper account, not your trend bot's)
- [ ] The release zip `meme-desk-v0.1.1.zip` saved on your phone
- [ ] Optional: Anthropic API key (turns on COUNSEL, capped at $3/day)

## First 10 minutes
- [ ] Grok Bot → Settings → Bot → Timezone → America/Chicago
- [ ] Remove any third-party Bots on the account
- [ ] New Bot named CHIEF → make it your primary Bot
- [ ] Attach the zip, paste `GROKBOT_START.md` into CHIEF
- [ ] Read CHIEF's reply: it adopted its job and listed its commands
- [ ] Telegram: @BotFather → /newbot → keep the token for the secret card
- [ ] Message your new Telegram bot once (so it can find your chat id)

## Then, as CHIEF asks
- [ ] Check each of the 14 Bots replied with its own name and job
- [ ] Check 5 group chats exist: HQ, HUNT, COURT, BOOK, REVIEW
- [ ] Approve OPS's install card (bootstrap.sh)
- [ ] selftest says ok: true
- [ ] Secret card: MEMEDESK_DUMMY = hello (test)
- [ ] Secret card: Telegram token + chat id
- [ ] Alpaca: new paper account → paper keys → secret card
- [ ] Optional keys only if you want them (Helius, Jupiter, Anthropic, xAI)
- [ ] Copy each of the 9 on-call webhook URLs + keys into OPS's secret card
- [ ] Open every Bot's Routines list: all present and Active
- [ ] Add the 3 Auto-review rules (SETUP.md steps 23–25)

## Drills (all six)
- [ ] Telegram `STATUS` → one-line status comes back
- [ ] selftest ok
- [ ] One PRACTICE case runs end to end in COURT
- [ ] Telegram `STOP` → desk OFF → `RESUME` → back on
- [ ] Paused PARANOID routine → its vote counts as NO + a "Bot offline" alert
- [ ] Changed file → hard kill + incident → restore → `RESUME`

## Every day after
- [ ] 07:30 Central: Telegram line arrives (no line = the desk is down)
- [ ] Sunday: read the weekly review; paste COACH's CHANGE REQUEST to Claude Code if you approve it
