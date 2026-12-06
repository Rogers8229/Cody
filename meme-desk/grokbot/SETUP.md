# SETUP: build the desk in Grok Bot (phone-friendly, one action per step)

Everything on Grok Bot is UNTESTED until OPS runs `desk selftest` there. Paper only: no key here can move real money.

## A. Account
1. Grok Bot → Settings → Bot → **Timezone** → America/Chicago.
2. Remove every third-party Bot on the account (they share the same computer, files and keys).
3. Remove any shared skill from a stranger (Connect apps → Private skills).

## B. CHIEF and the team
4. Create a new Bot named **CHIEF**. Make it your primary Bot.
5. Paste `GROKBOT_START.md` into CHIEF with the release zip attached. CHIEF takes it from here; steps 6–9 are what it
   does (do them yourself if CHIEF can't create Bots).
6. CHIEF creates the other 14 Bots, each named exactly as its file in `grokbot/bots/`.
7. CHIEF pastes each `grokbot/bots/<NAME>.md` founding message, word for word, as that Bot's first message.
8. Each Bot replies with its name, job and commands. Check every reply.
9. Create the 5 group chats from `grokbot/rooms/*.md` (members listed in each file), and paste each opening message.

## C. Install the Engine (OPS)
10. OPS unpacks the release zip to `/workspace/meme-desk` (or `git clone` if Grok Bot is connected to the repo).
11. OPS runs `bash /workspace/meme-desk/bootstrap.sh` (approve the install card).
12. OPS runs `/workspace/meme-desk/bin/desk --as OPS selftest` → must say `"ok": true`.
13. OPS runs `/workspace/meme-desk/bin/desk --as OPS integrity record` → you get a Telegram line with the code hash
    (once Telegram is set up in step 15).

## D. Keys (secure secret card only, never chat)
14. OPS asks for a dummy secret `MEMEDESK_DUMMY=hello` through the secure secret card. Then
    `desk --as OPS doctor` shows whether programs can read secret-card values. If not, use `.env` (step 18).
15. Telegram: in Telegram, message @BotFather → `/newbot` → copy the token. Message your new bot once, then open
    `https://api.telegram.org/bot<token>/getUpdates` in a browser to read your chat id. Give OPS
    `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` through the secure secret card.
16. Alpaca: log in, create a NEW paper account (never your trend bot's), generate paper keys, give OPS
    `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` through the card. `desk doctor` then reports whether crypto
    is enabled; if not, Lane A runs virtual paper at live quotes and CHIEF tells you.
17. Optional: `HELIUS_API_KEY` (free plan), `JUPITER_API_KEY` (free at developers.jup.ag), `ANTHROPIC_API_KEY`
    (turns COUNSEL on, $3/day cap), `XAI_API_KEY` (only if PULSE can't search X).
18. Fallback only: if step 14 showed programs can't read the card, type the same `NAME=value` lines into
    `/workspace/meme-desk/.env` yourself, then OPS runs `chmod 600 /workspace/meme-desk/.env`.

## E. Routines and webhooks
19. Each Bot creates its routines from `grokbot/routines.md` (ask each Bot: "create your routines from routines.md").
20. For the 9 on-call routines, copy each routine's webhook URL and key into OPS's secret card
    (`grokbot/webhooks.md`).
21. Open every Bot's **Routines** list. Every routine is present and **Active**.
22. OPS runs `desk --as OPS up`, then `desk --as OPS doctor` an hour later. If the supervisor died, OPS creates the
    "OPS tick (fallback only)" routine instead (tick mode; Lane B stays SHADOW).

## F. Auto-review (Settings → General → Bot → Auto-review → Custom rules)
23. Add an **Allow automatically** rule: "Run commands that start with `/workspace/meme-desk/bin/desk`."
24. Add an **Ask first** rule: "Install software, change or delete files in /workspace, run any other command-line
    program, or share any secret."
25. Add an **Ask first** rule: "Anything involving money, payments, cards or a crypto wallet."
    (Rules are plain language and judged by a model, not exact patterns: GROKBOT_FACTS.md.)

## G. Drills (do all six; CHIEF reports each result)
26. **Telegram test line:** send `STATUS` to your Telegram bot → you get the one-line status.
27. **Selftest:** OPS runs `desk --as OPS selftest` → ok true.
28. **PRACTICE case end to end:** OPS runs `desk --as OPS tick` (or wait for 10:00 Central): the Engine opens a
    PRACTICE case → HOUND pitches, PARANOID/INSPECTOR vote and post in COURT, JUDGE rules. Nothing arms.
29. **STOP then RESUME:** send `STOP` on Telegram → desk OFF, Telegram confirms. `desk --as CHIEF status` shows
    `desk OFF`. Send `RESUME` → lifted.
30. **Court fails closed:** pause the "PARANOID on-call" routine, trigger a PRACTICE case → PARANOID's vote is
    missing → silence = NO, and you get a "Bot offline" Telegram alert. Un-pause it; OPS runs
    `desk --as OPS bot online PARANOID`.
31. **Integrity hard-kills:** OPS adds a blank line to `/workspace/meme-desk/engine/risk.py` (ask-first card: approve
    it for the drill only) → within a minute: hard kill + incident + Telegram. OPS restores the file from the release
    zip, runs `desk --as OPS integrity`, then you send `RESUME`.
