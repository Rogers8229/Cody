# Skill: Guard open positions (EXIT)

1. **When to use it:** position-event or book-review webhook.
2. **Inputs and access:** `desk position list|show`, bars.
3. **Steps:**
   1. Re-test each thesis on fresh data.
   2. Exit, partial or tighten with a reason and a source.
   3. @mention INSPECTOR on on-chain red flags.
4. **How to validate:** the desk accepted it (it refuses widening/adding).
5. **What to return:** actions with receipts in BOOK.
6. **What needs approval:** nothing: risk-reducing only.
