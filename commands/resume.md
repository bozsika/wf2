---
description: Resume a run from its manifest (crash, waiting_user, or skipped)
argument-hint: <run-id>
---

# /wf:resume

**A wf2 run** (`.claude/wf/runs/$ARGUMENTS/state.json` exists): run this as one Bash call with
`run_in_background: true`, relay the driver's report when it ends, and ignore the rest of this file:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" resume ".claude/wf/runs/$ARGUMENTS"
```

Any other run:

**First action**: read `${CLAUDE_PLUGIN_ROOT}/commands/task.md` (and
`${CLAUDE_PLUGIN_ROOT}/commands/epic.md` for epic runs) — they define the
pipeline you are resuming, the `SCRIPTS`/`PROMPTS`/`MF` shorthand, and the
**Orchestrator discipline (binding)**, which applies here too — except for
`simple` runs, which stay inline.

`RUN` = `.claude/wf/runs/$ARGUMENTS`. Read state: `MF read --run-dir "$RUN"`.

Pipeline order (workflow `task`, and each epic subtask):
retrieve → research (conditional) → plan (+ KB path additions, script) →
[implement (sweep is its exit gate) → review → loop gate] × loop_limit → writeback →
on-end hooks (config `on_end`; nothing to resume when empty). An epic's hooks run
once at epic level, never inside a resumed subtask.
Phase prompts are in `$PROMPTS/*.md`, dispatched exactly as `/wf:task` describes;
epic phases (`decompose`, subtask dispatch, `integrate-verify`, writeback) exactly
as `/wf:epic` describes.

Workflow `simple`: pipeline is `do → verify → writeback`, all inline; a failed
verification wait means fix inline and re-verify, no attempt loop.

Branch on `status`:

- **running** (crash): find the last phase record. If its `status` is `"running"`,
  re-run that phase with the same attempt number; otherwise continue with the next
  phase in pipeline order. A crash between a passing review and writeback resumes
  at the **loop gate**, not at writeback — the gate's residue is what a crash there
  loses: the `--user-verify` stop (a run must not ship without the user's verdict)
  and the `set-verification` tree-hash stamp when `verification` is still unset.
  A `workflow: task` manifest carrying `outgrown_from: simple` whose last record is
  still a simple-lane phase (`do`, `verify`) crashed right after the takeover: resume
  it at phase 0 of `/wf:task`.
  Epic: also read `subtasks`; resume the in-flight subtask
  the same way, then continue dispatching via `MF next-ready` exactly as `/wf:epic`
  §2 describes — never hand-pick a pending subtask; readiness is the script's call.
- **waiting_user**: show `waiting.question` and ask the user now. Branch on
  `waiting.kind` (never on the `escalations` list — it is append-only history).
  - `waiting.kind` = **escalation**: save the answer to `$RUN/escalation-answer.md`,
    `MF set-status --status running`, and re-run the phase that escalated (the
    last `escalations` entry) with that file as an extra input.
  - `waiting.kind` = **verification**, answer = pass: record it (`MF phase-start
    --phase user-verify --attempt <A>` then `MF phase-end --phase user-verify --attempt <A>
    --status pass`), `MF set-verification --source user`, `MF set-status --status
    running`, continue with writeback. Epic: this is the epic verdict — continue
    at epic writeback.
  - `waiting.kind` = **verification**, answer = fail: save the user's notes to `$RUN/verify.log`;
    if attempts remain, continue the loop at implement (next attempt); else
    `MF set-status --status skipped` and report.
- **skipped**: summarize the recorded failures from the manifest, ask whether to
  retry. On yes: `MF set-status --status running` and continue the loop at
  implement — attempt numbers keep counting up (history appends; treat the fresh
  `loop_limit` as the new budget).
- An implement phase entry whose `artifact` is `handoff.md` is a finished
  *segment*, not a finished attempt: the next dispatch is the same attempt with
  `Segment: S+1` and `Continuation: $RUN/handoff.md` per `/wf:task` phase 3.
  A crashed run whose last implement entry is `running` and whose run dir holds
  `handoff.md` resumes the same way; without `handoff.md` it restarts the attempt.
- **done**: say so; nothing to resume.
