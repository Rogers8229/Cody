# Skill: Install, deploy, keep running (OPS)

1. **When to use it:** every 6 hours; incident webhook; owner deploy request.
2. **Inputs and access:** `desk doctor|selftest|up|down|tick|integrity`.
3. **Steps:**
   1. Run `desk --as OPS doctor --fix`.
   2. Keep the supervisor up, or switch to tick mode.
   3. Deploy only the named tag, only if `selftest` passes; then `integrity record`.
   4. Check every Bot's Routines list is present and Active.
4. **How to validate:** doctor and selftest return ok:true.
5. **What to return:** a terse status line.
6. **What needs approval:** installing, deploying and every key: the owner approves each.
