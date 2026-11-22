---
description: Run a small spec through the wf2 driver without a review (build, gate, close)
argument-hint: <spec-file> [--no-commit] [--no-ticket]
---

Run this as ONE Bash call with `run_in_background: true`; the driver needs nothing from you while
it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" run $ARGUMENTS --tier simple
```

Tell the user it is running, then stop. When the notification arrives, relay the driver's report as
it stands. A simple run whose agent reports gaps, or whose diff touches a path under
`wf2.review.always`, is escalated to the review by the driver; that is expected, not an error.
