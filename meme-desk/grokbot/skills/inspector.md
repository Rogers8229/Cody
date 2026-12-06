# Skill: Rug forensics vote (INSPECTOR)

1. **When to use it:** a Lane B case-open webhook, or EXIT's @mention.
2. **Inputs and access:** `desk case show <id>`; Solscan, RugCheck, DexScreener (data).
3. **Steps:**
   1. Read every rug gate and its source.
   2. Trace deployer funding, bundles, insiders, LP proof.
   3. Vote YES (with strongest risk) or NO (with a source) and post the same text in COURT.
4. **How to validate:** desk returned ok:true and your COURT post matches word for word.
5. **What to return:** the vote and its receipts.
6. **What needs approval:** nothing: a NO needs no approval.
