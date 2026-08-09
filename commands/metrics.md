---
description: Report metrics over all workflow runs
---

# /wf:metrics

1. Run `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_metrics.py" --runs-dir .claude/wf/runs`
   — pass `--token-budget <agent_token_budget>` from `.claude/wf/config.json` if set.
   When config `archive_dir` is set, pass it as a second `--runs-dir` value
   (`--runs-dir .claude/wf/runs <archive_dir>`) — done runs live there, so omitting
   it reports only in-flight and failed work and every rate comes out wrong.
2. Render the JSON as short tables: rates; token spend (total, retry vs
   first-attempt, per phase, per workflow — epic subtask spend rolls up under
   epic — by status, and escalated runs); KB pull volume; budget violations;
   wall-clock per run and phase (active phase time; waiting_user gaps excluded).
3. Add the reading, one line each, only where the signal is nonzero:
   high `coverage_none` → this maps the KB's gaps; high `skipped` → loop_limit or
   spec quality is wrong; retry-heavy spend → work is being redone, not done;
   large KB pulls → retrieval matches too broadly.

Every number comes from the script — no model math.
