---
description: Run one spec through the full task pipeline (plan → implement → review → verify → writeback)
argument-hint: <spec-file> [--user-verify]
---

# /wf:task

Arguments: `$ARGUMENTS` — a spec file path, plus optional `--user-verify`.
You are the orchestrator. You coordinate; subagents do the work.

Shorthand below: `SCRIPTS` = `${CLAUDE_PLUGIN_ROOT}/scripts`, `PROMPTS` = `${CLAUDE_PLUGIN_ROOT}/prompts`, `MF` = `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_manifest.py"`.

## Orchestrator discipline (binding)

- Never read code, KB doc bodies, or diffs in this session. Pass file *paths* to subagents, never content.
- Every heavy phase (research, plan, implement, review, tool-verify, writeback) runs in a **fresh subagent** (Task tool).
- Accept at most ~300 tokens back from any subagent; the artifact files carry the detail.
- If `phase_agents.<phase>` names an agent, dispatch that phase with it as the Task tool's `subagent_type` — the agent definition carries the model and effort. Phases with no entry use the default subagent. Applies to every dispatch below, including loop reattempts. Pass the agent name to `phase-start` as `--agent` — that stamp is what lets metrics segment cost and pass rates by model.
- Update the manifest via `MF` at **every** phase transition, and record each subagent's token usage from the Task tool result with `phase-end --agent-tokens`. When the tool result carries no usage figure, omit `--agent-tokens` entirely — metrics must never contain estimated numbers. (The figure is the subagent's peak context, not its traffic; `scripts/wf_cost.py` reads real traffic from transcripts.)

## Setup

1. Load `.claude/wf/config.json` if it exists. Defaults: `loop_limit` 3, `verify_commands` [], `plan_topics` [], `phase_tools` {}, `phase_agents` {}, `kb_dir` `.claude/kb`, `auto_commit` false, `no_stops` false. Project values win. `KB` = the resolved `kb_dir`.
2. `MF setup --workflow task --spec <spec file> --loop-limit <loop_limit>` — add `--user-verify` if flagged. One call: derives the slug from the spec's `**Ticket:**` line (ids joined, e.g. `HER-262-263-265-266`; else `<YYYY-MM-DD>-<short-slug>` from the subject), creates the run dir under `.claude/wf/runs/`, copies the spec to `spec.md`, snapshots the tree baseline (`pre-run-tree.txt`), writes the manifest. `RUN` = the printed `run_dir`. Then the **dirty-tree preflight**: run `git status --porcelain`. Pre-dirty *non-source* paths (docs, run bookkeeping, unrelated config) are not a blocker — the stage step excludes them and the report names them. Pre-dirty **source paths that plausibly belong to this spec's area** are a blocker: they are an earlier, abandoned attempt at the same work, and every downstream phase that reads the tree (decompose, plan, implement, review) will treat that discarded design as the product's current state and defend it as a requirement. Escalate before phase 0: default (`no_stops` false) → `set-status waiting_user --kind escalation`, ask the user to commit, stash, or discard those paths, stop; `no_stops` true → decide-and-log per the loop-gate rule (`git stash push -- <those paths>` is the reversible default), record it in `escalation-answer.md`. Either way, once the paths are cleaned, re-snapshot the baseline (`python "$SCRIPTS/wf_tree.py" baseline --run-dir "$RUN"`) before phase 0 — the setup-time baseline still lists them as pre-dirty, and a stale baseline makes the stage step silently drop this run's later changes to those same files.

## Phase 0 — Retrieve (script + your selection, no subagent)

`python "$SCRIPTS/kb_retrieve.py" --kb-dir "$KB" --task-file "$RUN/spec.md" --top-n 20 --select`
The script prints `default_selection` (path_hits protected, capped at 8) and
`dropped_path_hits`. Your part is judgment only, by each doc's `description` against the
spec (descriptions are routing metadata — reading them is not reading KB bodies): veto a
default doc clearly irrelevant to this spec, add a candidate the default missed; when
unsure, keep the default. Name every `dropped_path_hits` entry in the report — a silent
drop is how a failure-mode doc goes missing from the one run that needed it.
Then `MF set-kb --run-dir "$RUN" --docs <selected paths…> --coverage <coverage>` (bytes are summed from disk by the script).

## Phase 1 — Research (conditional)

Run only when coverage is `none` and the task is non-trivial, or the spec flags novel work. Otherwise skip silently.
`MF phase-start --phase research`; dispatch a subagent:

> Read and follow `$PROMPTS/research-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>. Research tools: <config `phase_tools.research`>.

`MF phase-end --phase research --status pass --agent-tokens <n> --artifact research.md`. `BLOCKED` → escalate (see loop gate).

## Phase 2 — Plan

`MF phase-start --phase plan`; dispatch:

> Read and follow `$PROMPTS/plan-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>. Research: `$RUN/research.md` if present. Plan topics: <config `plan_topics`>.

The return carries the plan's file list. `BLOCKED` → escalate. `MF phase-end --phase plan --status pass --agent-tokens <n> --artifact plan.md`.

**Retrieval rerun** (script): `python "$SCRIPTS/kb_retrieve.py" --kb-dir "$KB" --task-file "$RUN/plan.md" --paths <plan file list> --top-n 20 --select` — this is what fires path-keyed triggers (failure modes etc.); phase 0 had no paths, and the plan is the richer trigger text (the spec already fired its keywords in phase 0, and those selections persist). Veto/add from the default as in phase 0 (dropped path_hits named in the report); keep the whole selected set near ≤8 by vetoing the weakest non-path_hit docs. Append the newly selected: `MF set-kb --run-dir "$RUN" --append --docs <new paths>`. The manifest records the **full selected** list.

**Per-phase doc lists.** The loop phases get a filtered slice of the *selected* set, not the full list: `python "$SCRIPTS/kb_retrieve.py" --restrict-to <selected paths…> --phase implement`, and again with `--phase review` — a pure frontmatter filter, no re-scoring and no intersection on your side. A doc is dropped from a phase only when its frontmatter has a `phases:` key that omits that phase — untagged docs go to every phase, so an untagged KB behaves exactly as before. Docs reported `missing` were deleted since selection — drop them and say so in the report. This matters because the KB rides in context on *every* call of *every* loop attempt, not once per run.

## Phases 3–6 — the loop (attempt A = 1 … loop_limit)

The loop is 3→4→5→6 only. Research and planning never rerun inside it; retrieval reruns only as the loop gate's failure rerun below.

**3 Implement** — `MF phase-start --phase implement --attempt A`; dispatch:
> Read and follow `$PROMPTS/implement-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB docs: <implement-phase paths; on A > 1 after a review `FAIL`, the narrowed list from the loop gate>. Tools: <config `phase_tools.implement`>. Probes: <the plan's `PROBES` lines> (if any). Attempt: A. Prior findings (A > 1): `$RUN/review-<A-1>.md`, plus `$RUN/verify.log` or `$RUN/verify.md` (whichever exists).
`MF phase-end` with the returned status and tokens: `DONE` → `--status pass`; `PLAN-DEFECT`/`BLOCKED` → `--status fail`, then escalate per the loop gate.

**4 Review** — fresh subagent, clean context. `MF phase-start --phase review --attempt A`; dispatch:
> Read and follow `$PROMPTS/review-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB docs: <review-phase paths; on A > 1 after a review `FAIL`, the narrowed list from the loop gate>. Review tools: <config `phase_tools.review`>. Attempt: A. Write `$RUN/review-<A>.md`; on A > 1 the prior findings are `$RUN/review-<A-1>.md`.
`MF phase-end --phase review --attempt A --status <pass|fail> --agent-tokens <n> --artifact review-<A>.md` — `PLAN-DEFECT` also maps to `--status fail`, then escalate per the loop gate.

Each attempt writes its own file — attempt 1's findings are usually the run's most valuable output and must not be overwritten by a later pass that had less to say.

**5 Verify** —
- With `--user-verify`: skip all automation. `MF set-status --run-dir "$RUN" --status waiting_user --kind verification --question "<what the user should check>" --context "<run-id>"`. Tell the user what to test and to answer via `/wf:resume <run-id>`. **Stop here.** The user's answer is the verdict.
- Otherwise: `MF phase-start --phase verify --attempt A`. The command sweep is always one call, never per-entry Bash round-trips: `SWEEP` = `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN"` — truncates and writes `$RUN/verify.log`, fail-fast, runs config `verify_teardown` on every path, prints per-command exit codes; the `pass` field decides — do not read the log. It contains the build: when you run it yourself, give it the maximum Bash timeout or run it in background; a subagent runs it foreground with the maximum explicit timeout only (its prompt carries the backgrounding ban).
  - Run `SWEEP` yourself (no subagent) when `phase_tools.verify` is empty, **or** when — on attempt 1 only — the plan return carried `VERIFY: commands-only` and the review `PASS` return carried `Deferred: none`: every criterion is then settled by the sweep, and a subagent would only re-derive that. On A > 1 always dispatch — an earlier attempt's review artifact can carry `## Deferred checks` that only the verify subagent reads, and a later attempt's `Deferred: none` speaks for its own artifact alone. Either condition absent (or either line missing), dispatch.
  - Otherwise dispatch a subagent with `$PROMPTS/verify-phase.md` (it writes `$RUN/verify.md`): pass the `SWEEP` command, Attempt: A, the review artifacts `$RUN/review-*.md` (their `## Deferred checks` are success criteria too), and tools: <config `phase_tools.verify`>; the prior `$RUN/verify.md` is its delta baseline on A > 1.
  - A `DRIVE-REQUIRED` return means a criterion needs a live drive no subagent can run (a
    backgrounded command's result never reaches the subagent that launched it). Still inside this
    phase — no extra `phase-start`/`phase-end`: run the returned commands **yourself, in order**
    (background is fine here — completion notifications do reach you; this is scripted execution
    like SWEEP, not phase work), capture each `RESULT_JSON` line and screenshot paths into
    `$RUN/drive-results.txt`, run the teardown commands the return listed plus config
    `verify_teardown`, then dispatch a **fresh** verify subagent (same prompt, same Attempt A) with
    one addition: "Drive results: `$RUN/drive-results.txt` — judge them against the `## Drive
    required` criteria in `$RUN/verify.md` and finalize that artifact; do not re-run the sweep or
    the drive." Its `PASS`/`FAIL` is the phase verdict. A second `DRIVE-REQUIRED` from the judge is
    a `FAIL` — never loop the drive.
  - Whenever a verify dispatch ends without a usable verdict (no return, no artifact, or
    `BLOCKED`), run config `verify_teardown` yourself before anything else — a stalled subagent
    leaves its host running, and orphaned hosts lock the binaries every later build needs.

  `MF phase-end` accordingly; on pass, `MF set-verification --run-dir "$RUN" --source auto --tree-hash <the output of `python "$SCRIPTS/wf_tree.py" tree-hash`>` (the hash is what lets an epic's integrate-verify skip a provably redundant re-sweep). A `BLOCKED` return escalates per the loop gate — verify is where "no tooling here can answer this" surfaces, and re-looping cannot conjure the tooling.

**6 Loop gate (you, the orchestrator)** —
- Review `PASS` **and** verify pass → Phase 7. A `PASS` with warnings is a pass: warnings
  ride the writeback (pass them as `Lessons:`) or the next task — never spend an implement
  attempt on them. Any code-touching dispatch costs its full cold-start (context floor plus a
  mandatory build-and-test cycle) no matter how small the diff, so "it's only a one-line
  cleanup" never makes the pass cheap. A finding that genuinely must land this run is the
  reviewer's call to make via `FAIL`, not yours to re-add after a `PASS`.
- Any phase returned `PLAN-DEFECT` or `BLOCKED` → **escalate**: `MF add-escalation --run-dir "$RUN" --phase <p> --reason "<…>"`. Then:
  - Default (`no_stops` false), or the blocker names a **security** exposure (always, `no_stops` notwithstanding): `MF set-status --status waiting_user --kind escalation --question "<the question for the user>"`, tell the user, **stop**. A wrong plan is never re-derived in the loop.
  - `no_stops` true (non-security): decide it yourself — the most defensible, most *reversible* answer. Write decision + reasoning + what would reverse it to `$RUN/escalation-answer.md`, then continue exactly as `/wf:resume` would with that answer: re-run the escalating phase with the file as extra input. Every auto-decided escalation is surfaced prominently in the report — decide-and-log, never decide-and-bury.
- Otherwise (review `FAIL` or verify fail) and A < loop_limit → back to 3 with A+1; findings travel only as file paths. A review `FAIL` additionally triggers, before the re-dispatch:
  - **Failure retrieval rerun** (script): `python "$SCRIPTS/kb_retrieve.py" --kb-dir "$KB" --task-file "$RUN/review-<A>.md" --paths <the `changed` list from `python "$SCRIPTS/wf_tree.py" changed --run-dir "$RUN"`> --top-n 20 --select` — actual changed files beat the plan's forecast, and findings text fires triggers the spec never did. Veto/add from the default as in phase 0; append only docs not already selected (`MF set-kb --append`).
  - **Narrowed doc lists** (script): `python "$SCRIPTS/kb_retrieve.py" --kb-line "<the review return's `KB:` line content>" --appended <newly appended paths…>` — prints the implement and review retry lists (the reviewer's explicit call rides as-is into both; appended docs filter per phase; missing files are dropped and reported). `KB: none` with nothing appended → the retry runs on the findings file alone. A `FAIL` return **missing** the `KB:` line is a reviewer slip — fall back to the full per-phase slices rather than silently stripping all KB context. A verify-only fail (review passed) changes nothing: full slices as before.
- A == loop_limit → `MF set-status --run-dir "$RUN" --status skipped`; report what kept failing and that state is saved for `/wf:resume <run-id>`; **stop**.

## Phase 7 — Writeback

`MF phase-start --phase writeback`; dispatch:
> Read and follow `$PROMPTS/writeback-phase.md`. Run dir: `$RUN`. KB dir: `$KB`. Repo root: `.`. Gate script: `$SCRIPTS/wf_gate.py`. Lessons (omit when you observed none): <lessons the orchestrator observed this run that the artifacts may not carry — one line each>.
`MF phase-end --phase writeback --status pass --agent-tokens <n>`.

**On-end hooks** (config `on_end` non-empty only — default `[]`, nothing runs):
`MF phase-start --phase on-end`; dispatch one subagent (`phase_agents.writeback`) with every
instruction in one go — they share the run's outcome, and re-reading it per instruction is the
only cost of splitting them:
> Read and follow `$PROMPTS/on-end-phase.md`. Run dir: `$RUN`. Spec: `$RUN/spec.md`. Instructions: <config `on_end` entries verbatim, numbered>.

`MF phase-end --phase on-end` with its verdict — any `FAILED:` line is `--status fail`. These
hooks run downstream of already-shipped code: a rejected write is `--status fail` plus a report
line, never a failed run and never a retry loop. A non-empty `on_end` **is** the standing
authorization for those side effects.

Then `MF set-status --run-dir "$RUN" --status done`.

**Stage** (config `auto_commit` true only): `python "$SCRIPTS/wf_tree.py" stage --run-dir "$RUN" --extra <KB writeback paths>` — stages exactly the files changed since run start plus the extras; **never `git add -A`**. This must run **before** archive: archive deletes the tree baseline, and `stage` refuses a run dir without one. Name the printed `pre_dirty_skipped` paths in the report.

**Archive** (config `archive_dir` set only — default unset, runs stay in `.claude/wf/runs/`):
`MF archive --run-dir "$RUN" --archive-dir <archive_dir>` — moves the written record
(`*.md` and `manifest.json` at every depth, an epic's `subtasks/<n>/` travelling inside
the parent, never archived individually), suffixes `-run2`, `-run3`, … when the slug
already exists, deletes the regenerable rest (probe output, screenshots, host logs), and
refuses any run not `done` — `skipped` and `waiting_user` runs stay in `.claude/wf/runs/`
where `/wf:resume <run-id>` can still find them.

**Commit** (config `auto_commit` true only): `git add -- <the `archived` path printed above; or "$RUN" when archive did not run>`, then commit the staged set once, subject derived from the spec title and prefixed with the spec's `**Ticket:**` ids when that line exists — one bracket per id, no separator: `[HER-272] <subject>`, `[HER-262][HER-263] <subject>`. Ticket ids live in the commit subject only, never in code comments. When the staged set mixes product code with workflow-tooling files (test harness, drive specs, scripts under a tools/ dir), split it: one ticket-prefixed product commit, one separate tooling commit with its own subject (`git commit -- <product paths>` first, then commit the rest) — a harness fix buried in a feature commit is unfindable from either history. Beyond that, follow the project's commit conventions. With `auto_commit` false (default), everything stays uncommitted for the user.

## Report

Outcome, run dir, attempts used, KB docs written/rejected, the plugin version from `manifest.json`'s `wf` field when it ends `-dirty` or when any phase record carries its own `wf` (the plugin was edited mid-run, and the phases either side of it did not run the same system), and — unless auto-committed — a reminder: the run dir and KB writeback land as uncommitted files — review with `git diff` and commit them (run history is version-controlled, spec §3). What the on-end hooks did, one line each — or, when `on_end` is empty and `spec_source` names an issue tracker, a reminder to transition the source ticket by hand.
