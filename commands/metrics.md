---
description: Report metrics over all workflow runs
---

# /wf:metrics

1. Run `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_metrics.py" --runs-dir .claude/wf/runs
   --token-budget 200000`. The 100k default was calibrated against the manifest's
   under-reporting figure; transcript-derived peaks run ~2x that, so the default
   flags the majority of phases and the violation list carries no signal.
   When config `archive_dir` is set, pass it as a second `--runs-dir` value
   (`--runs-dir .claude/wf/runs <archive_dir>`) — done runs live there, so omitting
   it reports only in-flight and failed work and every rate comes out wrong.
   Phase tokens are transcript-derived peak context wherever a transcript exists
   (the Task-tool figure the manifest records under-reports, ~2× on the deep tier);
   the report's `token_source` says how many phases fell back to the manifest number.
   `--since <YYYY-MM-DD>` keeps only the runs that started on or after that day; use it
   to read one batch, or the runs after a change to the workflow, without the history.
2. Run `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_cost.py"` — real API traffic per
   phase dispatch, read from the subagent transcripts (`--match <run-id…>` to scope;
   archive paths like `tasks/archive/HER-272-run2` resolve to their run id).
   Traffic is calls × context, and this is where cost actually lives — a
   modest-context phase making 250 calls outweighs a huge-context phase making 60.
3. Render both JSONs as short tables: rates; token spend (total, retry vs
   first-attempt, per phase, per workflow — epic subtask spend rolls up under
   epic — per agent (stamped phases only; name the unstamped count), by status,
   and escalated runs); KB pull volume; wall-clock per run and
   phase (active phase time; waiting_user gaps excluded); traffic per phase
   (api_calls, output, cache read/write) with the worst call-count offenders named;
   sessions per role (`sessions.per_role`: advisor calls per session and the share of
   sessions with an advisor call after the first edit, both over the `counted` sessions),
   builds (`sessions.build`: median calls, first edit's call and context) and the
   first-review pass rate (`sessions.first_review`). `sessions_backfilled` says how many
   older sessions got these figures from their transcripts.
4. Add the reading, one line each, only where the signal is nonzero:
   high `coverage_none` → this maps the KB's gaps; high `skipped` → loop_limit or
   spec quality is wrong; retry-heavy spend → work is being redone, not done;
   large KB pulls → retrieval matches too broadly; call-count outliers → that
   phase needs batching or a scripted harness, not a bigger context.
   Two readings hold only for a `--since` report over runs made with the current
   `agents.*.advisor` settings, never over the whole history: build
   `advisor_after_edit_share` over 0.2 → set `agents.build.advisor` to `false`;
   any advisor call in a role configured without it → the switch stopped working.

Every number comes from the script — no model math.
