---
description: Resume a wf2 run or batch that stopped (capped, red gate, crash)
argument-hint: <run-id> [--retry]
---

`$ARGUMENTS` is a run id under `.claude/wf/runs/`, optionally followed by `--retry` (a batch: also
retry its stopped, skipped and failed items, and merge each parked branch again, with whatever a
human committed on it). An epic's run id resumes the batch it is in. Run this as ONE Bash call with
`run_in_background: true`; the driver needs nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" resume ".claude/wf/runs/<run-id>" [--retry]
```

A batch whose driver is still running takes no resume: `wf2.py batch retry [<spec-id>...]` asks
that driver to put its stopped, parked, failed and skipped specs back to run.

Tell the user it is running, then stop. When the notification arrives, relay the driver's report
as it stands, including any resume command it prints. Do not fix anything yourself unless asked.
