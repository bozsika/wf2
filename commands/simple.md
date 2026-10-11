---
description: Small task inline — no plan phase, no subagents
argument-hint: <spec-file | free text> [--user-verify]
---

# /wf:simple

For work small enough to need no plan. Everything runs in this session — reading
KB docs inline is fine here. This file is self-contained: never open `/wf:task` or
dump `config.json` to run it.

Shorthand: `SCRIPTS` = `${CLAUDE_PLUGIN_ROOT}/scripts`, `MF` = `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_manifest.py"`;
every `MF` call takes `--run-dir "$RUN"` once `RUN` exists.

1. **Setup**: read only the config keys this lane uses, in one call:
   `python -c "import json,os;p='.claude/wf/config.json';c=json.load(open(p,encoding='utf-8')) if os.path.exists(p) else {};print(json.dumps({k:c.get(k,d) for k,d in [('kb_dir','.claude/kb'),('auto_commit',False),('archive_dir',None),('verify_final_commands',[]),('on_end',[])]},ensure_ascii=False))"`
   — `KB` = `kb_dir`. (`wf_verify.py` reads the verify command lists itself.)
   `MF setup --workflow simple --spec <file>` — or `--spec-text "<the free text>"`
   when the argument is not a file; add `--user-verify` if flagged. Slug, run dir,
   `spec.md`, tree baseline and manifest in one call; `RUN` = the printed `run_dir`.
2. **Retrieve** (inline): `python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB" --task-file "$RUN/spec.md" --paths <files, if the task names any>` — one line per doc (`path :: phases :: description`; `[PATH-HIT]` marks docs owning files the task names). The index can be large: redirect it to `$RUN/kb-index.txt` and grep that file for the task's terms rather than printing it. Select by description against the work, not its vocabulary: `[PATH-HIT]` docs in unless clearly irrelevant (name the rejected ones in the report); unsure = keep; a simple task typically needs ≤8. Record with `MF set-kb --docs <paths…> --coverage <matched|none>`. Read the selected docs; respect the failure modes.
3. **Do**: `MF phase-start --phase do`. Make the change. Minimalism rules bind:
   only what the task requires; reuse existing helpers; stdlib before dependencies;
   smallest working diff; nothing speculative. Add or adjust a test when behaviour
   changed. `MF phase-end --phase do --status pass`.
   **Search economy**: every code search excludes the config `archive_dir`,
   `.claude/wf/runs/` and build output — past runs' records match the task's own words
   and flood the result. Locate with a narrow pattern and a few lines of context, then
   read only the span you need; never grep a broad term across a large generated or
   model file, never read a whole file to find one member.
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
   `$RUN/writeback/`, run `$SCRIPTS/wf_gate.py`; `MF phase-end --phase writeback --status pass`.
6. **On-end hooks** (config `on_end` non-empty only): `MF phase-start --phase on-end`, carry out
   every `on_end` entry yourself — the run's outcome is already in this context — then
   `MF phase-end --phase on-end --status pass`, or `--status fail` when any write was rejected.
   These run downstream of shipped code: a rejected write is a report line, never a retry and
   never a failed run. A non-empty `on_end` is the standing authorization for its side effects.
7. **Finish**, in this order — stage before archive: archive deletes the tree baseline and
   `stage` refuses to run without one.
   - `MF set-status --status done`.
   - **Stage** (config `auto_commit` true only): `python "$SCRIPTS/wf_tree.py" stage --run-dir "$RUN" --extra <KB writeback paths>` — stages exactly the files changed since run start; **never `git add -A`**. Name the printed `pre_dirty_skipped` paths in the report.
   - **Archive** (config `archive_dir` set only): `MF archive --run-dir "$RUN" --archive-dir <archive_dir>` — prints the `archived` path.
   - **Commit** (config `auto_commit` true only): `git add -- <the archived path, or "$RUN" when archive did not run>`, then `WF_AUTO_COMMIT=1 git commit` once. Subject from the spec title, prefixed with the spec's `**Ticket:**` ids, one bracket per id, no separator (`[HER-272] <subject>`); ticket ids never go into code comments. Product code mixed with workflow-tooling files (test harness, drive specs, `tools/` scripts) → two commits: the ticket-prefixed product commit first (`git commit -- <product paths>`), then the tooling one. Otherwise follow the project's commit conventions.

   One-paragraph report: done or not, anything the spec asked for that did not ship, the
   on-end results, the `pre_dirty_skipped` paths.
