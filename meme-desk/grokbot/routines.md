# Routines

Every routine, in Grok Bot's six routine fields. Time zone for every schedule: **America/Chicago** (set once in Settings → Bot → Timezone). Ask each Bot to create its own routines, then open each Bot's Routines list and check every one is present and **Active**. Nothing here runs more often than every 5 minutes, and nothing time-critical waits on a routine.

Each webhook routine's instruction is: *"When this webhook fires, read CONSTITUTION.md, then do your job for the event in the JSON body (event, id, lane, deadline, summary). Use only your desk commands."*

## HOUND on-call

```routine
name: HOUND on-call
bot: HOUND
trigger: webhook: case-open
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body (case id, deadline)
result: a pitch filed and posted in COURT before the deadline
approval: none (desk commands only)
missing_source: say what is missing in COURT; no pitch = no case (safe)
```

## PARANOID on-call

```routine
name: PARANOID on-call
bot: PARANOID
trigger: webhook: case-open
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: a vote filed and the same text posted in COURT
approval: none
missing_source: vote NO and say what is missing
```

## INSPECTOR on-call

```routine
name: INSPECTOR on-call
bot: INSPECTOR
trigger: webhook: case-open (Lane B)
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: a vote filed and posted in COURT
approval: none
missing_source: vote NO and say what is missing
```

## JUDGE on-call

```routine
name: JUDGE on-call
bot: JUDGE
trigger: webhook: case-ready
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body + COURT posts
result: a verdict filed
approval: none
missing_source: reject on procedure and say what is missing
```

## EXIT on-call

```routine
name: EXIT on-call
bot: EXIT
trigger: webhook: position-event, book-review
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: positions re-tested; risk-reducing actions with receipts
approval: none
missing_source: do nothing; the Engine's stops stay live
```

## RISK on-call

```routine
name: RISK on-call
bot: RISK
trigger: webhook: limit-event
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: risk sheet update; shrink/block/halt if needed
approval: none
missing_source: halt the lane and say what is missing
```

## COACH on-call

```routine
name: COACH on-call
bot: COACH
trigger: webhook: trade-closed-loss
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: loss loop written before the next case
approval: none
missing_source: write what is missing in REVIEW
```

## OPS on-call

```routine
name: OPS on-call
bot: OPS
trigger: webhook: incident
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: doctor run; fix or escalate in HQ
approval: installs and deploys ask the owner first
missing_source: escalate to the owner in HQ
```

## AUDITOR on-call

```routine
name: AUDITOR on-call
bot: AUDITOR
trigger: webhook: incident
schedule: none (webhook only)
timezone: America/Chicago
input: the webhook body
result: audit run; findings in HQ
approval: none
missing_source: halt the affected lane and report
```

## CHIEF morning

```routine
name: CHIEF morning
bot: CHIEF
trigger: schedule
schedule: daily 07:45
timezone: America/Chicago
input: desk status + SCRIBE's brief
result: one HQ message with at most one question for the owner
approval: none
missing_source: tell the owner the desk may be down
```

## CHIEF weekly

```routine
name: CHIEF weekly
bot: CHIEF
trigger: schedule
schedule: Sunday 18:30
timezone: America/Chicago
input: SCRIBE's weekly + COACH's CHANGE REQUEST
result: the owner gets one decision to make
approval: none
missing_source: say which report is missing
```

## TRACKER daily

```routine
name: TRACKER daily
bot: TRACKER
trigger: schedule
schedule: daily 05:30
timezone: America/Chicago
input: public chain data
result: wallet intel filed
approval: none
missing_source: file nothing; say which source failed
```

## TRACKER monthly

```routine
name: TRACKER monthly
bot: TRACKER
trigger: schedule
schedule: monthly on the 1st 05:30
timezone: America/Chicago
input: desk numbers + chain data
result: monthly re-score posted in HUNT
approval: none
missing_source: postpone and say why
```

## PULSE morning

```routine
name: PULSE morning
bot: PULSE
trigger: schedule
schedule: daily 08:00
timezone: America/Chicago
input: X search
result: leads filed
approval: none
missing_source: say X search failed
```

## PULSE afternoon

```routine
name: PULSE afternoon
bot: PULSE
trigger: schedule
schedule: daily 16:00
timezone: America/Chicago
input: X search
result: leads filed
approval: none
missing_source: say X search failed
```

## CATALYST morning

```routine
name: CATALYST morning
bot: CATALYST
trigger: schedule
schedule: daily 06:00
timezone: America/Chicago
input: official calendars
result: calendar updated
approval: none
missing_source: say which official page failed; never guess a date
```

## CATALYST evening

```routine
name: CATALYST evening
bot: CATALYST
trigger: schedule
schedule: daily 18:00
timezone: America/Chicago
input: official calendars
result: calendar updated
approval: none
missing_source: say which official page failed
```

## QUANT daily

```routine
name: QUANT daily
bot: QUANT
trigger: schedule
schedule: daily 06:30
timezone: America/Chicago
input: desk evidence + shadow stats
result: strategy book note in HUNT
approval: none
missing_source: say which number is missing
```

## QUANT weekly

```routine
name: QUANT weekly
bot: QUANT
trigger: schedule
schedule: Sunday 16:30
timezone: America/Chicago
input: desk replay/evidence
result: weekly numbers for COACH
approval: none
missing_source: say what failed
```

## RISK sheet

```routine
name: RISK sheet
bot: RISK
trigger: schedule
schedule: daily 07:15
timezone: America/Chicago
input: desk report risk
result: risk sheet in HQ
approval: none
missing_source: halt new entries (desk halt) and say why
```

## SCRIBE brief

```routine
name: SCRIBE brief
bot: SCRIBE
trigger: schedule
schedule: daily 07:30
timezone: America/Chicago
input: desk report morning
result: morning brief in HQ
approval: none
missing_source: post the Telegram line only and say what is missing
```

## SCRIBE close

```routine
name: SCRIBE close
bot: SCRIBE
trigger: schedule
schedule: daily 22:05
timezone: America/Chicago
input: desk report close
result: daily close in HQ
approval: none
missing_source: say what is missing
```

## SCRIBE weekly

```routine
name: SCRIBE weekly
bot: SCRIBE
trigger: schedule
schedule: Sunday 18:00
timezone: America/Chicago
input: desk report weekly
result: weekly review in REVIEW
approval: none
missing_source: say what is missing
```

## AUDITOR daily

```routine
name: AUDITOR daily
bot: AUDITOR
trigger: schedule
schedule: daily 22:20
timezone: America/Chicago
input: desk audit daily
result: findings in HQ
approval: none
missing_source: report the failure as an incident
```

## AUDITOR weekly

```routine
name: AUDITOR weekly
bot: AUDITOR
trigger: schedule
schedule: Sunday 17:30
timezone: America/Chicago
input: desk audit weekly
result: weekly audit in REVIEW
approval: none
missing_source: report the failure
```

## COACH weekly

```routine
name: COACH weekly
bot: COACH
trigger: schedule
schedule: Sunday 17:00
timezone: America/Chicago
input: rulebook + replay
result: CHANGE REQUEST for the owner
approval: rule changes need the owner + a Claude Code release
missing_source: say what is missing
```

## OPS health

```routine
name: OPS health
bot: OPS
trigger: schedule
schedule: every 6 hours
timezone: America/Chicago
input: desk doctor --fix
result: terse status in HQ when not ok
approval: installs/deploys ask the owner
missing_source: escalate in HQ
```

## OPS tick (fallback only)

```routine
name: OPS tick (fallback only)
bot: OPS
trigger: schedule
schedule: every 5 minutes (create ONLY if doctor shows background processes die)
timezone: America/Chicago
input: desk tick
result: one Engine pass + kill-switch check
approval: none
missing_source: nothing time-critical waits on it; Lane B stays SHADOW in tick mode
```
