---
description: Resume a wf2 run, queue or epic that stopped (capped, red gate, crash)
argument-hint: <run-id> [--retry]
---

`$ARGUMENTS` is a run id under `.claude/wf/runs/`, optionally followed by `--retry` (a queue or
epic: also retry its stopped and parked items). Run this as ONE Bash call with
`run_in_background: true`; the driver needs nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" resume ".claude/wf/runs/<run-id>" [--retry]
```

Tell the user it is running, then stop. When the notification arrives, relay the driver's report
as it stands, including any resume command it prints. Do not fix anything yourself unless asked.
