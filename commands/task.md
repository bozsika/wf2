---
description: Run one spec through the wf2 driver (build, gate, review, close)
argument-hint: <spec-file> [--tier simple|task|large] [--no-review] [--no-commit] [--no-ticket]
---

Run this as ONE Bash call with `run_in_background: true`; it takes tens of minutes and the driver
needs nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" run $ARGUMENTS
```

Tell the user it is running, then stop. When the notification arrives, relay the driver's report
as it stands: outcome, what was not delivered, tracker lines. A question the run's agents asked was ruled on by a decide agent, not left for the user: pass
on the "Decisions made without the user" line and its file. A run that ended `capped` or stopped
on a red gate says why and how to continue (`wf2.py resume <run>`); pass that on, and do not fix
anything yourself unless asked.
