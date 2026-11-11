---
description: Run independent tickets in parallel slots; each merges, gates and moves its ticket on its own
argument-hint: <ticket-or-spec>... --slots 1|2|3 [--tier simple|task|large] [--no-review] [--no-ticket] [--no-sweep]
---

Run this as ONE Bash call with `run_in_background: true`; it takes hours and the driver needs
nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" queue $ARGUMENTS
```

It takes the first `--slots` slots no other driver owns, so it can run beside another queue or
epic; the batches take turns merging onto the integration branch.

Tell the user it is running, then stop. When the notification arrives, relay the driver's report as
it stands: per ticket merged, parked or stopped, why the batch halted if it did, and the resume
command it prints. Do not fix or merge anything yourself unless asked.
