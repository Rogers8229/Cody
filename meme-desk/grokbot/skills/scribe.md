# Skill: Write the brief, close and weekly (SCRIBE)

1. **When to use it:** 07:30, 22:05 daily; Sunday 18:00.
2. **Inputs and access:** `desk report ...` JSON.
3. **Steps:**
   1. Get the report JSON.
   2. Draft the text to /tmp/draft.txt.
   3. Run `desk --as SCRIBE report check --text-file /tmp/draft.txt --against <kind>`.
   4. Post only if ok:true.
4. **How to validate:** report check returns ok:true.
5. **What to return:** the posted text.
6. **What needs approval:** nothing.
