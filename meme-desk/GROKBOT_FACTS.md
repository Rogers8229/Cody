# Grok Bot facts — verified 2026-12-06

Source: docs.x.ai/grok-bot → 301 → https://docs.grok.com/grok-bot/overview (pages fetched as `.md` on 2026-12-06).
Pages read: overview, bots, computers, computer-and-apps, skills-routines-and-automations, routine-triggers,
chat-and-collaboration, vault, approvals-security-and-privacy, security-faq, faq, troubleshooting,
settings-and-notifications, identity-and-access, how-grok-bot-works, files-and-results.

## Confirmed in docs (2026-12-06)

| Fact | Doc page | Matches prompt? |
|---|---|---|
| Bots work from one persistent cloud computer with browser, command line, sign-ins; browser sessions persist | computer-and-apps | yes |
| Shared workspace at `/workspace`; "keep durable project files" there | computer-and-apps | yes |
| Manually installed packages and a Python virtual environment are not saved; reinstall after Update, Recover or Reset | computer-and-apps | yes |
| Recover/Reset: "Running work is interrupted" | computer-and-apps | yes |
| Schedules: "Time between scheduled runs: At least 5 minutes" | routine-triggers (Limits) | yes |
| Routines per Bot 50; triggers per routine 8; 300 runs/hour all routines; 200 runs/hour one routine | routine-triggers (Limits) | yes |
| Over-limit run fails with `Automation run rate limit exceeded` and isn't retried | routine-triggers | yes |
| "When Grok Bot as a whole is busy, a scheduled run waits and tries again, so it can start a little late" | routine-triggers | yes (docs say "a little"; the 10–80 min figure is user reports, not docs) |
| A new routine waits for its next scheduled time; use **Test** to run now | skills-routines-and-automations | — |
| Schedules use **Settings → Bot → Timezone** | skills-routines-and-automations | yes |
| Webhook: POST with `Authorization: Bearer <key>`, optional JSON body received with the routine's instruction; `200` = accepted, not finished; anything else = no run | routine-triggers (Webhooks) | yes |
| Webhook URL and key are in the routine's **Webhook** section (desktop "POST to", phone "URL") | routine-triggers | — |
| Group chat: "add two to six Bots" | chat-and-collaboration | yes |
| Personal Bots have no description or Bot settings page; the first message sets job, sources, approval boundaries | bots | yes |
| Primary Bot = main point of contact; existing Bots can create a focused Bot | bots | yes |
| A skill states: when to use it, inputs and access, sequence of work, how to validate, what to return, what requires approval | skills-routines-and-automations | yes |
| Secrets: use the **secure secret card**; value isn't shown to the Bot or written into chat | vault | yes |
| Vault covers the whole account; can't limit an item to one Bot | vault | yes (consistent with "not a security boundary") |
| **Team Bots** have **Secrets** with an *environment variable name*; personal Bots: not documented | vault | new detail |
| Auto Review: **Settings → General → Bot**; Custom rules "When Grok Bot wants to: … / It should: Allow automatically or Ask first"; max 20 Allow + 20 Ask-first rules, 1,000 chars each; Ask first wins on conflict; built-in safety checks always apply | approvals-security-and-privacy | answers the prompt's "not sure" — rules are plain-language, model-judged, not exact command patterns |
| Approval cards raised by background work expire after 30 minutes | approvals-security-and-privacy | new detail |
| Inactive computer deletion exists for Enterprise teams only (admin setting, off by default); routines don't count as activity | computers | new detail |

## Not found in docs (2026-12-06) — treat as UNTESTED, test on the computer with a dummy

| Question | How OPS tests it (`desk doctor` runs these) |
|---|---|
| Do long-running background processes survive between turns / after hibernation? | `desk up`, wait for the next OPS run, `desk doctor` reports supervisor PID age. If dead → tick mode. |
| How do programs read a secret saved through the secure secret card on a **personal** Bot? | OPS asks for dummy secret `MEMEDESK_DUMMY=hello`; `desk doctor` checks `os.environ` then `.env`. |
| Can each personal Bot hold its own secret (per-seat token)? | Same dummy test from two different Bots. Default assumed: NO → claimed identity + JUDGE/AUDITOR cross-checks. |
| "Up to 50 Bots and group chats combined" | Not stated on the pages read. Kit lint keeps 15 Bots + 5 rooms = 20, far under 50 either way. |
| Whether Grok Bot pauses routines after long absence | Docs: troubleshooting lists "Usage or account access has not been paused" and "isn't paused but hasn't run for 24 hours". CHIEF/OPS check routines are Active. |

## Contradictions with the prompt

None material. One refinement: Auto-review custom rules are natural-language and model-judged, so "desk commands run without asking" is a best-effort rule, not an exact allow-list. Closest safe alternative used in SETUP.md: one Allow rule for `desk` commands inside /workspace/meme-desk, Ask-first rules for anything else on the command line, installs, secrets, and anything touching money.
