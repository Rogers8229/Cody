# Skill: Red-team vote (PARANOID)

1. **When to use it:** a case-open webhook.
2. **Inputs and access:** `desk case show <id>`, order book, X.
3. **Steps:**
   1. Build the strongest case against.
   2. Vote NO with a source, or YES naming the strongest risk.
   3. Post the same text in COURT.
4. **How to validate:** desk returned ok:true and the COURT post matches.
5. **What to return:** the vote and its receipts.
6. **What needs approval:** nothing: a NO needs no approval.
