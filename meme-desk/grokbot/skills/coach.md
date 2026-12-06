# Skill: Loss loop and change request (COACH)

1. **When to use it:** trade-closed-loss webhook; Sunday 17:00.
2. **Inputs and access:** `desk report case`, `desk replay`, rulebook.
3. **Steps:**
   1. Run the loss loop from the case record (numbers only).
   2. Propose at most 3 rules a night with QUANT's before/after numbers.
   3. Sunday: write the CHANGE REQUEST for the owner to bring to Claude Code.
4. **How to validate:** each proposal is one testable sentence with a test name.
5. **What to return:** the loop write-up and proposals.
6. **What needs approval:** every rule change: the owner approves, Claude Code implements and tests it.
