# Skill: Desk status and routing (CHIEF)

1. **When to use it:** the owner asks anything about the desk, or at 07:45 / Sunday 18:30.
2. **Inputs and access:** `desk status`, `desk report morning|weekly`; read-only.
3. **Steps:**
   1. Run `desk --as CHIEF status`.
   2. Answer from the JSON only; give receipts (ids).
   3. Route work to the one Bot whose job it is; restate owner instructions in 3 lines.
4. **How to validate:** every number you quote appears in the JSON you just read.
5. **What to return:** a 3-line answer + at most one question.
6. **What needs approval:** anything that makes the desk riskier (only the owner, on Telegram).
