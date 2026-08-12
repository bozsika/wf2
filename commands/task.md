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
- If `phase_agents.<phase>` names an agent, dispatch that phase with it as the Task tool's `subagent_type` — the agent definition carries the model and effort. Phases with no entry use the default subagent. Applies to every dispatch below, including loop reattempts.
- Update the manifest via `MF` at **every** phase transition, and record each subagent's token usage from the Task tool result with `phase-end --agent-tokens`. When the tool result carries no usage figure, omit `--agent-tokens` entirely — metrics must never contain estimated numbers.

## Setup

1. Load `.claude/wf/config.json` if it exists. Defaults: `loop_limit` 3, `agent_token_budget` 100000, `verify_commands` [], `plan_topics` [], `phase_tools` {}, `phase_agents` {}, `kb_dir` `.claude/kb`, `auto_commit` false, `no_stops` false. Project values win. `KB` = the resolved `kb_dir`.
2. `RUN` = `.claude/wf/runs/<slug>` — `<slug>` is the spec's `**Ticket:**` line (ids
   joined by `-`, e.g. `HER-262-263-265-266`) when present, else `<YYYY-MM-DD>-<short-slug>`
   from the spec subject (today's date). Create it; copy the spec file to `$RUN/spec.md`.
3. Baseline the tree: `git status --porcelain > "$RUN/pre-run-tree.txt"`. A dirty tree is not a blocker, but paths already dirty here are not this run's work — the commit step excludes them and the report names them.
4. `MF create --run-dir "$RUN" --id <run-id> --workflow task --spec spec.md --loop-limit <loop_limit>` — add `--user-verify` if flagged.

## Phase 0 — Retrieve (script + your selection, no subagent)

`python "$SCRIPTS/kb_retrieve.py" --kb-dir "$KB" --task-file "$RUN/spec.md" --top-n 20`
The score ranks candidates; **you** pick which are relevant, by each doc's `description`
against the spec (descriptions are routing metadata — reading them is not reading KB bodies).
Selection rules: a `path_hit: true` doc is never dropped; when unsure, keep; target ≤8 docs.
Then `MF set-kb --run-dir "$RUN" --docs <selected paths…> --coverage <coverage> --bytes <sum of selected bytes>`.

## Phase 1 — Research (conditional)

Run only when coverage is `none` and the task is non-trivial, or the spec flags novel work. Otherwise skip silently.
`MF phase-start --phase research`; dispatch a subagent:

> Read and follow `$PROMPTS/research-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>. Research tools: <config `phase_tools.research`>.

`MF phase-end --phase research --status pass --agent-tokens <n> --artifact research.md`. `BLOCKED` → escalate (see loop gate).

## Phase 2 — Plan

`MF phase-start --phase plan`; dispatch:

> Read and follow `$PROMPTS/plan-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>. Research: `$RUN/research.md` if present. Plan topics: <config `plan_topics`>.

The return carries the plan's file list. `BLOCKED` → escalate. `MF phase-end --phase plan --status pass --agent-tokens <n> --artifact plan.md`.

**Retrieval rerun** (script): `python "$SCRIPTS/kb_retrieve.py" --kb-dir "$KB" --task-file "$RUN/spec.md" --paths <plan file list> --top-n 20` — this is what fires path-keyed triggers (failure modes etc.); phase 0 had no paths. Select from the new candidates by description under the same rules (`path_hit` never dropped, unsure = keep, whole set still targets ≤8). Append the newly selected: `MF set-kb --run-dir "$RUN" --append --docs <new paths> --bytes <new bytes>`. The manifest records the **full selected** list.

**Per-phase doc lists.** The loop phases get a filtered slice of the *selected* set, not the full list: rerun the script with `--phase implement` and again with `--phase review` (same `--top-n 20`), intersect each result with your selected set, and hand each phase its own slice. A doc is dropped from a phase only when its frontmatter has a `phases:` key that omits that phase — untagged docs go to every phase, so an untagged KB behaves exactly as before. This matters because the KB rides in context on *every* call of *every* loop attempt, not once per run.

## Phase 2.5 — Probe (only when the plan returned `PROBES`)

`MF phase-start --phase probe`; dispatch a subagent (`phase_agents.probe`, default `wf-cheap`):

> Answer these questions empirically — run commands, read output. No source edits, no data writes. Questions: <the `PROBES` lines>. Write `$RUN/probes.md`: each question, the evidence (command + output), the answer.

`MF phase-end --phase probe --status pass --agent-tokens <n> --artifact probes.md`. `BLOCKED` → escalate per the loop gate.

## Phases 3–6 — the loop (attempt A = 1 … loop_limit)

The loop is 3→4→5→6 only. Retrieval, research, and planning never rerun inside it.

**3 Implement** — `MF phase-start --phase implement --attempt A`; dispatch:
> Read and follow `$PROMPTS/implement-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB docs: <implement-phase paths>. Tools: <config `phase_tools.implement`>. Probes: `$RUN/probes.md` (if phase 2.5 ran). Attempt: A. Prior findings (A > 1): `$RUN/review-<A-1>.md`, plus `$RUN/verify.log` or `$RUN/verify.md` (whichever exists).
`MF phase-end` with the returned status and tokens: `DONE` → `--status pass`; `PLAN-DEFECT`/`BLOCKED` → `--status fail`, then escalate per the loop gate.

**4 Review** — fresh subagent, clean context. `MF phase-start --phase review --attempt A`; dispatch:
> Read and follow `$PROMPTS/review-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB docs: <review-phase paths>. Review tools: <config `phase_tools.review`>. Attempt: A. Write `$RUN/review-<A>.md`; on A > 1 the prior findings are `$RUN/review-<A-1>.md`.
`MF phase-end --phase review --attempt A --status <pass|fail> --agent-tokens <n> --artifact review-<A>.md` — `PLAN-DEFECT` also maps to `--status fail`, then escalate per the loop gate.

Each attempt writes its own file — attempt 1's findings are usually the run's most valuable output and must not be overwritten by a later pass that had less to say.

**5 Verify** —
- With `--user-verify`: skip all automation. `MF set-status --run-dir "$RUN" --status waiting_user --kind verification --question "<what the user should check>" --context "<run-id>"`. Tell the user what to test and to answer via `/wf:resume <run-id>`. **Stop here.** The user's answer is the verdict.
- Otherwise: `MF phase-start --phase verify --attempt A`. Truncate the log once (`: > "$RUN/verify.log"`), then run each `verify_commands` entry via Bash as `<cmd> >> "$RUN/verify.log" 2>&1`; the exit codes decide pass/fail — do not read the log. If `phase_tools.verify` is non-empty, dispatch a subagent with `$PROMPTS/verify-phase.md` (it writes `$RUN/verify.md`) instead of running commands yourself — pass Attempt: A; the prior `$RUN/verify.md` is its delta baseline on A > 1. `MF phase-end` accordingly; on pass, `MF set-verification --run-dir "$RUN" --source auto`. A `BLOCKED` return escalates per the loop gate — verify is where "no tooling here can answer this" surfaces, and re-looping cannot conjure the tooling.

**6 Loop gate (you, the orchestrator)** —
- Review `PASS` **and** verify pass → Phase 7.
- Any phase returned `PLAN-DEFECT` or `BLOCKED` → **escalate**: `MF add-escalation --run-dir "$RUN" --phase <p> --reason "<…>"`. Then:
  - Default (`no_stops` false), or the blocker names a **security** exposure (always, `no_stops` notwithstanding): `MF set-status --status waiting_user --kind escalation --question "<the question for the user>"`, tell the user, **stop**. A wrong plan is never re-derived in the loop.
  - `no_stops` true (non-security): decide it yourself — the most defensible, most *reversible* answer. Write decision + reasoning + what would reverse it to `$RUN/escalation-answer.md`, then continue exactly as `/wf:resume` would with that answer: re-run the escalating phase with the file as extra input. Every auto-decided escalation is surfaced prominently in the report — decide-and-log, never decide-and-bury.
- Otherwise (review `FAIL` or verify fail) and A < loop_limit → back to 3 with A+1; findings travel only as file paths.
- A == loop_limit → `MF set-status --run-dir "$RUN" --status skipped`; report what kept failing and that state is saved for `/wf:resume <run-id>`; **stop**.

## Phase 7 — Writeback

`MF phase-start --phase writeback`; dispatch:
> Read and follow `$PROMPTS/writeback-phase.md`. Run dir: `$RUN`. KB dir: `$KB`. Repo root: `.`. Gate script: `$SCRIPTS/wf_gate.py`. Lessons (omit when you observed none): <lessons the orchestrator observed this run that the artifacts may not carry — one line each>.
`MF phase-end --phase writeback --status pass --agent-tokens <n>`; then `MF set-status --run-dir "$RUN" --status done`.

**Archive** (config `archive_dir` set only — default unset, runs stay in `.claude/wf/runs/`):
move the run's **written record** to `<archive_dir>/<slug>/` and delete what is left of
`$RUN`. The record is `*.md` and `manifest.json` at every depth (an epic's `subtasks/<n>/`
included, moved inside the parent — never archived individually); everything else is probe
output, screenshots and host logs, regenerable and never part of the archive. If
`<archive_dir>/<slug>/` already exists — a rework of the same ticket — suffix `-run2`,
`-run3`, … and never overwrite. Then **rebind `$RUN` to the archived path** so the commit
below stages it there. Only a `done` run is archived: `skipped` and `waiting_user` runs
stay in `.claude/wf/runs/` where `/wf:resume <run-id>` can still find them.

**Commit** (config `auto_commit` true only): stage exactly the files changed since run start — `git status --porcelain` now, minus the paths recorded in `$RUN/pre-run-tree.txt` — plus `$RUN` and the KB writeback, and commit once, subject derived from the spec title — follow the project's commit conventions. **Never `git add -A`**; name any excluded pre-dirty path in the report. With `auto_commit` false (default), everything stays uncommitted for the user.

## Report

Outcome, run dir, attempts used, KB docs written/rejected, and — unless auto-committed — a reminder: the run dir and KB writeback land as uncommitted files — review with `git diff` and commit them (run history is version-controlled, spec §3). When config `spec_source` names an issue tracker, remind the user (or do it if they've standing-authorized it) to transition the source ticket.
