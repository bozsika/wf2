---
description: Decompose a spec and run its subtasks wave by wave in parallel slots through the wf2 driver
argument-hint: <spec-file> --slots 1|2|3 [--no-ticket]
---

Run this as ONE Bash call with `run_in_background: true`; it takes hours and the driver needs
nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" epic $ARGUMENTS
```

It takes the first `--slots` slots no other driver owns, so it can run beside another epic or
queue; the batches take turns merging onto the integration branch. With `wf2.epic.merge: "each"`
a subtask merges as soon as it is built and its dependents start then, instead of after the wave.

Tell the user it is running, then stop. When the notification arrives, relay the driver's report as
it stands: per subtask merged, parked, stopped or skipped, the final gate, the tracker lines, and
the resume command it prints. Do not fix or merge anything yourself unless asked.
