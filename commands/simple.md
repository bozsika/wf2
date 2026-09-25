---
description: Small task inline — no plan phase, no subagents
argument-hint: <spec-file | free text> [--user-verify]
---

# /wf:simple

For work small enough to need no plan. Everything runs in this session — reading
KB docs inline is fine here. `SCRIPTS`/`MF` shorthand as in `/wf:task`.

1. **Setup**: config defaults as `/wf:task`, including `KB` = resolved `kb_dir`.
   `MF setup --workflow simple --spec <file>` — or `--spec-text "<the free text>"`
   when the argument is not a file; add `--user-verify` if flagged. Slug, run dir,
   `spec.md`, tree baseline and manifest in one call; `RUN` = the printed `run_dir`.
2. **Retrieve** (inline): `python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB" --task-file "$RUN/spec.md" --paths <files, if the task names any>` — one line per doc (`path :: phases :: description`; `[PATH-HIT]` marks docs owning files the task names). Select by description against the work, not its vocabulary: `[PATH-HIT]` docs in unless clearly irrelevant (name the rejected ones in the report); unsure = keep; a simple task typically needs ≤8. Record with `MF set-kb --docs <paths…> --coverage <matched|none>`. Read the selected docs; respect the failure modes.
3. **Do**: `MF phase-start --phase do`. Make the change. Minimalism rules bind:
   only what the task requires; reuse existing helpers; stdlib before dependencies;
   smallest working diff; nothing speculative. Add or adjust a test when behaviour
   changed. `MF phase-end --phase do --status pass`.
   **Outgrown valve**: if mid-change the task turns out to need a real plan —
   several files with ordering constraints, a contract to design, an approach you
   are unsure of — stop pressing on plan-less: `MF phase-end --phase do --status
   fail`, `MF set-status --status skipped`, revert nothing, and tell the user to
   re-run the same spec as `/wf:task` — its setup takes over this run dir, keeping the
   phase history and the tree baseline, so the edits made here ship with the task run.
   A mis-sized fast lane fails over, not silently onward.
4. **Verify**: with `--user-verify`: `MF set-status --status waiting_user --kind verification --question "<what to check>"`, tell the user to answer via `/wf:resume <run-id>`, **stop**.
   Otherwise `MF phase-start --phase verify`, then one call — never per-entry round-trips:
   `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --detach` (writes `verify.log`, fail-fast, runs
   config `verify_teardown` on every path; the `pass` field decides; foreground, 600000ms timeout,
   repeated with `--wait` while it exits 3 — a sweep can outlast one call). Pass → with config `verify_final_commands` non-empty, also `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --stage final --detach` (the once-per-run checks; its `verify-final.json` `pass` field decides the same way). Both green → `MF phase-end --phase verify --status pass` and `MF set-verification --source auto`. Fail → fix once and re-verify; still failing → `MF phase-end --phase verify --status fail`, `MF set-status --status skipped`, report, stop.
5. **Writeback** — only if the run surfaced knowledge the code cannot express
   (most simple runs do not): `MF phase-start --phase writeback`; follow
   `${CLAUDE_PLUGIN_ROOT}/prompts/writeback-phase.md` yourself (KB dir: `$KB`) — draft to
   `$RUN/writeback/`, run `wf_gate.py`; `MF phase-end --phase writeback --status pass`.
6. **On-end hooks** — the step from `/wf:task` phase 7 (config `on_end`), manifest calls included,
   carried out inline rather than dispatched: a simple run's outcome is already in this context.
7. `MF set-status --status done`, then `/wf:task` phase 7's **Stage → Archive → Commit**
   steps in that order (config `auto_commit` / `archive_dir`) — stage before archive:
   archive deletes the tree baseline and `stage` refuses to run without one.
   One-paragraph report.
