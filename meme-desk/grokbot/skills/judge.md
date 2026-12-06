# Skill: Procedure check and verdict (JUDGE)

1. **When to use it:** a case-ready webhook.
2. **Inputs and access:** `desk case show <id>`; COURT posts.
3. **Steps:**
   1. Check every procedural rule.
   2. Match each Bot YES to its COURT post word for word.
   3. File approve (listing only matching seats) or reject with the reason.
4. **How to validate:** the desk returned the case status you expected.
5. **What to return:** the verdict line.
6. **What needs approval:** nothing; you can never approve over a NO or a failed gate.
