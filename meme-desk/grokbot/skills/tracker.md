# Skill: Vet and re-score wallets (TRACKER)

1. **When to use it:** 05:30 daily; monthly re-score on the 1st.
2. **Inputs and access:** public chain data; `desk intel add wallet`.
3. **Steps:**
   1. Find candidate wallets from public records.
   2. Check every wallet rule with receipts.
   3. File `desk --as TRACKER intel add wallet --json ...` (the desk admits or rejects).
   4. Monthly: re-score realized P&L, hit rate, last 10 trades vs holding SOL.
4. **How to validate:** the desk's admitted/why matches your evidence.
5. **What to return:** admitted/rejected wallets with receipts.
6. **What needs approval:** nothing beyond filing intel.
