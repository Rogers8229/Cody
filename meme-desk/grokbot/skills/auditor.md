# Skill: Daily and weekly audit (AUDITOR)

1. **When to use it:** 22:20 daily; Sunday 17:30; incident webhook.
2. **Inputs and access:** `desk audit ...`.
3. **Steps:**
   1. Run `audit daily` (weekly on Sunday).
   2. Cross-check votes with COURT posts via `audit votes`.
   3. Halt a lane on a breach; report findings in HQ.
4. **How to validate:** every finding has a desk id or file path.
5. **What to return:** findings and actions.
6. **What needs approval:** nothing for halting.
