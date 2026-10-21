---
description: Run one spec through the full task pipeline (plan → implement → review → writeback)
argument-hint: <spec-file> [--user-verify]
---

# /wf:task

Arguments: `$ARGUMENTS` — a spec file path, plus optional `--user-verify`.
You are the orchestrator. You coordinate; subagents do the work.

Shorthand below: `SCRIPTS` = `${CLAUDE_PLUGIN_ROOT}/scripts`, `PROMPTS` = `${CLAUDE_PLUGIN_ROOT}/prompts`, `MF` = `python "${CLAUDE_PLUGIN_ROOT}/scripts/wf_manifest.py"`.

## Orchestrator discipline (binding)

- Never read code, KB doc bodies, or diffs in this session. Pass file *paths* to subagents, never content.
- Every heavy phase (retrieve, research, plan, implement, review, writeback) runs in a **fresh subagent** (Task tool).
- Accept at most ~300 tokens back from any subagent; the artifact files carry the detail.
- If `phase_agents.<phase>` names an agent, dispatch that phase with it as the Task tool's `subagent_type` — the agent definition carries the model and effort. Phases with no entry use the default subagent. Applies to every dispatch below, including loop reattempts. Pass the agent name to `phase-start` as `--agent` — that stamp is what lets metrics segment cost and pass rates by model.
- Update the manifest via `MF` at **every** phase transition, and record each subagent's token usage from the Task tool result with `phase-end --agent-tokens`. When the tool result carries no usage figure, omit `--agent-tokens` entirely — metrics must never contain estimated numbers. **Never wait for the figure.** When a dispatch returns before its usage does (an async launch delivers the report first and the usage in a later completion notification), act on the report at once: run `phase-end` without `--agent-tokens` and continue the pipeline; when the notification arrives, backfill with `MF set-tokens --phase <p> --attempt <A> --agent-tokens <n>` (it fills the oldest ended record of that phase+attempt still lacking a figure; after archive, point `--run-dir` at the archived dir). A notification that arrives after the run is committed is not worth a manifest edit — drop it. (The figure is the subagent's peak context, not its traffic; `scripts/wf_cost.py` reads real traffic from transcripts.)

## Setup

1. Load `.claude/wf/config.json` if it exists. Defaults: `loop_limit` 3, `verify_commands` [], `verify_quick_commands` [], `verify_final_commands` [], `plan_topics` [], `phase_tools` {}, `phase_agents` {}, `kb_dir` `.claude/kb`, `auto_commit` false, `no_stops` false. Project values win. `KB` = the resolved `kb_dir`.
2. `MF setup --workflow task --spec <spec file> --loop-limit <loop_limit>` — add `--user-verify` if flagged. One call: derives the slug from the spec's `**Ticket:**` line (ids joined, e.g. `HER-262-263-265-266`; else `<YYYY-MM-DD>-<short-slug>` from the subject), creates the run dir under `.claude/wf/runs/`, copies the spec to `spec.md`, snapshots the tree baseline (`pre-run-tree.txt`), writes the manifest. `RUN` = the printed `run_dir`. Then the **dirty-tree preflight**: run `git status --porcelain`. Pre-dirty *non-source* paths (docs, run bookkeeping, unrelated config) are not a blocker — the stage step excludes them and the report names them. Pre-dirty **source paths that plausibly belong to this spec's area** are a blocker: they are an earlier, abandoned attempt at the same work, and every downstream phase that reads the tree (decompose, plan, implement, review) will treat that discarded design as the product's current state and defend it as a requirement. Escalate before phase 0: default (`no_stops` false) → `set-status waiting_user --kind escalation`, ask the user to commit, stash, or discard those paths, stop; `no_stops` true → decide-and-log per the loop-gate rule (`git stash push -- <those paths>` is the reversible default), record it in `escalation-answer.md`. Either way, once the paths are cleaned, re-snapshot the baseline (`python "$SCRIPTS/wf_tree.py" baseline --run-dir "$RUN"`) before phase 0 — the setup-time baseline still lists them as pre-dirty, and a stale baseline makes the stage step silently drop this run's later changes to those same files.

## Phase 0 — Retrieve (subagent)

Selection is judgment over the doc index, done in a disposable subagent — the
index and the task text never enter this session. Phase 0 sees the **plan-scoped**
index (`--phase plan`): conventions, decisions, domain docs, and the failure modes
tagged as design constraints. Implementation-time failure modes are invisible to a
spec by construction and enter via the post-plan and failure reruns instead.
`MF phase-start --phase retrieve`; dispatch (`phase_agents.retrieve`):

> Read and follow `$PROMPTS/retrieve-phase.md`. KB dir: `$KB`. Run dir: `$RUN`. Task file: `$RUN/spec.md`. Index script: `python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB" --task-file "$RUN/spec.md" --phase plan`.

The return is `Coverage:` plus the selected doc paths (its reasons live in
`$RUN/kb-selection.md` — never read that here). Then
`MF set-kb --run-dir "$RUN" --docs <returned paths…> --coverage <coverage>` (bytes are
summed from disk by the script) and
`MF phase-end --phase retrieve --status pass --agent-tokens <n>`.

## Phase 1 — Research (conditional)

Run only when coverage is `none` and the task is non-trivial, or the spec flags novel work. Otherwise skip silently.
`MF phase-start --phase research`; dispatch a subagent:

> Read and follow `$PROMPTS/research-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>. Research tools: <config `phase_tools.research`>.

`MF phase-end --phase research --status pass --agent-tokens <n> --artifact research.md`. `BLOCKED` → escalate (see loop gate).

## Phase 2 — Plan

`MF phase-start --phase plan`; dispatch — the plan gets a lazy *list file* like the
loop phases, not doc bodies (generate it first:
`python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB" --restrict-to <selected paths…> --phase plan --with-keywords > "$RUN/kb-plan.md"`):

> Read and follow `$PROMPTS/plan-phase.md`. Spec: `$RUN/spec.md`. Run dir: `$RUN`. KB list: `$RUN/kb-plan.md`. Research: `$RUN/research.md` if present. Plan topics: <config `plan_topics`>. Tools: <config `phase_tools.plan`>.

The return carries the plan's file list. `BLOCKED` → escalate. `MF phase-end --phase plan --status pass --agent-tokens <n> --artifact plan.md`.

**Retrieval rerun** (subagent, as phase 0 with `--attempt 2`): the plan is the richer
task text, and its file list fires path triggers the spec's own named files may have
missed. Dispatch `$PROMPTS/retrieve-phase.md` with Task file: `$RUN/plan.md`, the index
script invocation carrying `--paths <plan file list>`, `--exclude <the current selected
list>` (the agent picks only additions, so it never reads the selected docs' lines) and
**no `--phase`** — this rerun is where the implementation-time failure modes phase 0
never saw become selectable. Already selected: <the current selected list>. Append the returned docs
(`MF set-kb --append --docs <new paths>`) and drop any `Drop:` paths
(`MF set-kb --remove --docs <paths>`). The manifest records the **full selected** list.

**Per-phase doc lists (lazy).** The loop phases get a *list file*, not doc bodies: each
line is `path :: phases :: description :: keywords`, and the phase agent reads a doc's
body only when its own rules say to — most selected docs are never read by most phases,
which is the point. Generate both files now, and **regenerate them after any later
`set-kb` mutation** (the failure rerun below) — a stale list silently strips appended docs:
`python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB" --restrict-to <selected paths…> --phase implement --with-keywords --paths <plan file list> > "$RUN/kb-implement.md"`,
and again with `--phase review > "$RUN/kb-review.md"`. The `--phase` filter is the pure
frontmatter filter on each doc's `phases:` key (`commands/init.md`'s KB README template
defines it); `# missing:` lines mark docs deleted since selection — harmless, the agents
skip them.

## Phases 3–5 — the loop (attempt A = 1 … loop_limit)

The loop is 3→4→5 only. Research and planning never rerun inside it; retrieval reruns only as the loop gate's failure rerun below.

**3 Implement** — `MF phase-start --phase implement --attempt A`. On A > 1 or S > 1, delete `$RUN/verify.json` and `$RUN/verify-final.json` first (never the `.log` files — they are the retry's findings input): the downgrade rule below reads that file, and a green verdict left by a prior attempt or segment must not vouch for a tree the next dispatch is about to change. Dispatch:
> Read and follow `$PROMPTS/implement-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB list: `$RUN/kb-implement.md`; on A > 1 after a review `FAIL`, additionally KB must-read: <the narrowed implement list from the loop gate — those back the findings, read them in full>. KB dir: `$KB` (index: `python "$SCRIPTS/kb_retrieve.py" --index --kb-dir "$KB"`). Sweep: `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --detach` (foreground, 600000ms timeout; exit 0 = verdict in `verify.json`, exit 2 = sweep died and a red `verify.json` was written, exit 3 = still running → repeat the same call with `--wait` in place of `--detach` until it exits 0 or 2). Tools: <config `phase_tools.implement`>. Probes: <the plan's `PROBES` lines> (if any). Attempt: A. Segment: S of 3. Continuation (S > 1): `$RUN/handoff.md`. Prior findings (A > 1): whichever exist of `$RUN/review-<A-1>.md`, `$RUN/verify.log` and `$RUN/verify-final.log`. Carried findings: <the prior subtask's review artifact path when an epic handed one over (its `## Carry forward` section); omit otherwise>.

**Segments.** An implement dispatch is capped at ~100 tool calls (the prompt's context budget); a task that needs more hands itself over instead of running on at peak context. S starts at 1 per attempt. A `CONTINUE` return → `MF phase-end --phase implement --attempt A --status pass --agent-tokens <n> --artifact handoff.md`, then `MF phase-start --phase implement --attempt A` again and re-dispatch the same prompt with S+1 and the `Continuation:` line — same attempt, fresh subagent, no review in between (metrics already sum multiple dispatches of one phase attempt). `CONTINUE` with no `$RUN/handoff.md` on disk, or from S = 3, is a protocol slip: treat it as `SWEEP-FAIL` with findings "segment cap exhausted, last return: <text>" so the loop gate sees it — and on that path keep `handoff.md` and name it in the retry's Prior findings line, it is the best account of where the attempt stood (there may be no `verify.log` at all). On every other non-`CONTINUE` end of an attempt delete `$RUN/handoff.md` — a stale handoff must not steer the next attempt.

The sweep is implement's exit gate: it runs every `verify_commands` entry, writes `$RUN/verify.log` and `$RUN/verify.json`, and guarantees `verify_teardown` on every path. After the return, read `$RUN/verify.json` (run bookkeeping, not code): a `DONE` whose `verify.json` is missing or carries `pass: false` is downgraded to `SWEEP-FAIL` — the file is the verdict, the return is only the claim. A dispatch that ends with no usable return at all → run config `verify_teardown` yourself before anything else (a dying sweep can orphan a host that locks the binaries every later build needs). A return that says it is "waiting" on its sweep is a protocol slip, not a verdict: the detached sweep may still be running, so loop `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --wait` (foreground, 600000ms timeout) until it exits 0 or 2, then let `verify.json` decide exactly as above — never wait on the file any other way, and never count test processes as evidence the sweep is alive.
`MF phase-end` accordingly: `DONE` (with `verify.json` green) → `--status pass`; `CONTINUE` → the segment rule above; `SWEEP-FAIL` → `--status fail`, then the loop gate; `PLAN-DEFECT`/`BLOCKED` → `--status fail`, then escalate per the loop gate.

**4 Review** — fresh subagent, clean context. `MF phase-start --phase review --attempt A`; dispatch:
> Read and follow `$PROMPTS/review-phase.md`. Spec: `$RUN/spec.md`. Plan: `$RUN/plan.md`. Run dir: `$RUN`. KB list: `$RUN/kb-review.md`; on A > 1 after a review `FAIL`, additionally KB must-read: <the narrowed review list from the loop gate — read those in full>. KB dir: `$KB`. Review tools: <config `phase_tools.review`>. Sweep (after inline fixes only): `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --detach` (foreground, 600000ms timeout; exit 0 = verdict in `verify.json`, exit 2 = sweep died and a red `verify.json` was written, exit 3 = still running → repeat the same call with `--wait` in place of `--detach` until it exits 0 or 2). Attempt: A. Epic position: <`single` for a standalone task; `n of N` for an epic subtask, `n of N (last)` when no subtask follows — epic.md supplies it>. Write `$RUN/review-<A>.md`; on A > 1 the prior findings are `$RUN/review-<A-1>.md`.
`MF phase-end --phase review --attempt A --status <pass|fail> --agent-tokens <n> --artifact review-<A>.md` — `PLAN-DEFECT` also maps to `--status fail`, then escalate per the loop gate.

Each attempt writes its own file — attempt 1's findings are usually the run's most valuable output and must not be overwritten by a later pass that had less to say.

**5 Loop gate (you, the orchestrator)** —
- Implement `SWEEP-FAIL` (returned, or downgraded from `verify.json`) and A < loop_limit → back
  to 3 with A+1 **directly, skipping review** — reviewing a tree that fails its own sweep wastes
  the review; the findings are `$RUN/verify.log` and the return line, no retrieval rerun (that is
  keyed on review findings).
- Review `PASS` carrying `Carry forward: <n>` (epic subtasks only — a standalone task's reviewer fixes those inline, so this line on a `single` dispatch is a reviewer slip: treat it as a `FAIL` with the `## Carry forward` section as the findings and no retrieval rerun) → note `$RUN/review-<A>.md` as the carried-findings path for the next subtask's implement dispatch, then continue as a plain `PASS`.
- Review `PASS` → with `--user-verify`: `MF set-status --run-dir "$RUN" --status waiting_user
  --kind verification --question "<what the user should check>" --context "<run-id>"`, tell the
  user what to test and to answer via `/wf:resume <run-id>`, **stop** — the user's answer is the
  verdict. Otherwise: `MF set-verification --run-dir "$RUN" --source auto --tree-hash <the output
  of `python "$SCRIPTS/wf_tree.py" tree-hash`>` — with no `Fixed inline` in the return, review
  changed no files and the hash names implement's swept tree; a `PASS` carrying
  `Fixed inline: <n>` means the reviewer edited and re-swept, so first read `$RUN/verify.json`
  and downgrade a missing or red file to `SWEEP-FAIL` exactly as in phase 3 — the reviewer's
  edits are code changes and its sweep is what vouches for them; `Fixed inline: <n>
  (comment-only)` means the reviewer proved the delta had no code line and ran the quick
  stage, so the file to read is `$RUN/verify-quick.json` instead. Then, with config
  `verify_final_commands` non-empty, run the once-per-run stage yourself: `python
  "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --stage final --detach` — foreground, 600000ms
  timeout, repeated with `--wait` while it exits 3; it writes `$RUN/verify-final.json` and `.log`. A red or missing
  `verify-final.json` is a `SWEEP-FAIL` that goes back to phase 3 with A+1 (findings:
  `$RUN/verify-final.log`) — the loop's sweeps deliberately skip these checks per attempt.
  Only after it is green: `MF set-verification …`. Either way the hash computed
  now names a swept tree and lets an epic's integrate-verify skip a provably redundant
  re-sweep. → Phase 6. A `PASS` with warnings is a pass: warnings
  ride the writeback (pass them as `Lessons:`) or the next task — never spend an implement
  attempt on them. Any code-touching dispatch costs its full cold-start (context floor plus a
  mandatory build-and-test cycle) no matter how small the diff, so "it's only a one-line
  cleanup" never makes the pass cheap. A finding that genuinely must land this run is the
  reviewer's call to make via `FAIL` or its inline-fix lane, not yours to re-add after a
  `PASS`.
- Any phase returned `PLAN-DEFECT` or `BLOCKED` → **escalate**: `MF add-escalation --run-dir "$RUN" --phase <p> --reason "<…>"`. Then:
  - Default (`no_stops` false), or the blocker names a **security** exposure (always, `no_stops` notwithstanding): `MF set-status --status waiting_user --kind escalation --question "<the question for the user>"`, tell the user, **stop**. A wrong plan is never re-derived in the loop.
  - `no_stops` true (non-security): decide it yourself — the cleanest, best-engineered answer: the one a senior reviewer with no time or cost pressure would pick, placed at the seam every caller routes through. Diff size, run cost and reversibility are never tie-breakers toward less. An answer that leaves asked-for behaviour undone (scope out, defer, follow-up, accept a limitation) is never self-decided — stop as in the default branch. Write decision + reasoning + the rejected alternatives + what would reverse it to `$RUN/escalation-answer.md`, then continue exactly as `/wf:resume` would with that answer: re-run the escalating phase with the file as extra input. Every auto-decided escalation is surfaced prominently in the report — decide-and-log, never decide-and-bury.
- Otherwise (review `FAIL`) and A < loop_limit → back to 3 with A+1; findings travel only as file paths. A review `FAIL` additionally triggers, before the re-dispatch:
  - **Failure retrieval rerun** (subagent, as phase 0 with the next `--attempt`): actual
    changed files beat the plan's forecast, and findings text matches docs the spec never
    did. Dispatch `$PROMPTS/retrieve-phase.md` with Task file: `$RUN/review-<A>.md`, the
    index script invocation carrying `--paths <the `changed` list from `python
    "$SCRIPTS/wf_tree.py" changed --run-dir "$RUN"`>`, `--exclude <the current selected list>`
    and **no `--phase`** — the
    implement-time failure modes this rerun exists to find are hidden from the
    plan-scoped view — and Already selected: <the current selected list>. Append the returned docs (`MF set-kb --append`); drop any `Drop:`
    paths (`MF set-kb --remove`). The selected set changed: **regenerate
    `$RUN/kb-implement.md` and `$RUN/kb-review.md`** per the Per-phase doc lists step.
  - **Narrowed doc lists** (script): `python "$SCRIPTS/kb_retrieve.py" --kb-line "<the review return's `KB:` line content>" --appended <newly appended paths…>` — prints the implement and review retry must-read lists (the reviewer's explicit call rides as-is into both; appended docs filter per phase; missing files are dropped and reported). These ride the retry dispatches as `KB must-read:` alongside the list files. `KB: none` with nothing appended → the retry runs on the findings file and the list files alone. A `FAIL` return **missing** the `KB:` line is a reviewer slip — dispatch with the list files only rather than silently stripping all KB context. A `SWEEP-FAIL` re-dispatch changes nothing here: list files, no must-read.
- A == loop_limit → `MF set-status --run-dir "$RUN" --status skipped`; report what kept failing and that state is saved for `/wf:resume <run-id>`; **stop**.

## Phase 6 — Writeback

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

**Commit** (config `auto_commit` true only): `git add -- <the `archived` path printed above; or "$RUN" when archive did not run>`, then commit the staged set once — every commit this workflow makes runs as `WF_AUTO_COMMIT=1 git commit …`, which tells project hooks that the content was already reviewed and swept, so a hook that rewrites files skips itself instead of committing a tree nothing verified — subject derived from the spec title and prefixed with the spec's `**Ticket:**` ids when that line exists — one bracket per id, no separator: `[HER-272] <subject>`, `[HER-262][HER-263] <subject>`. Ticket ids live in the commit subject only, never in code comments. When the staged set mixes product code with workflow-tooling files (test harness, drive specs, scripts under a tools/ dir), split it: one ticket-prefixed product commit, one separate tooling commit with its own subject (`git commit -- <product paths>` first, then commit the rest) — a harness fix buried in a feature commit is unfindable from either history. Beyond that, follow the project's commit conventions. With `auto_commit` false (default), everything stays uncommitted for the user.

## Report

For a run that reached phase 6, a fixed template — these lines, in this order, and nothing else
(a run that stopped early reports per the rule that stopped it). The run's value is already in
the commit, the diff and the ticket; the report answers only *did it land, what did not, and was
the tracker told*. Never print the commit hash, a changed-file tour, or the review artifact's
`## Manual` items (those criteria came from the ticket — the testers already have them).

1. **Outcome** — done / not done, attempts used, run dir.
2. **Not delivered** — one line per thing the spec or ticket asked for that the shipped code does
   not do: a deviation that changes what the ticket gets, a descoped or deferred item, an accepted
   limitation, a blocker surfaced instead of implemented, an auto-decided escalation (surfaced
   here in full), a skipped subtask. Something the run merely could not *verify* — a skipped
   screenshot, a criterion moved to the manual tier, evidence a headless phase cannot produce —
   is **not** an undelivered item: the code does it, the human testers confirm it. Nothing
   undelivered → say so in those words.
3. **Tracker** — the on-end hook return lines as they came back, one each (state transition with
   its read-back value; comment posted or correctly not posted; any `FAILED:` line). When `on_end`
   is empty and `spec_source` names an issue tracker: a reminder to transition the ticket by hand.
4. **Housekeeping**, only when there is something to say: KB docs written/rejected (one line); the
   plugin version from `manifest.json`'s `wf` field when it ends `-dirty` or any phase record
   carries its own `wf` (the plugin was edited mid-run); `pre_dirty_skipped` paths from the stage
   step; and — unless auto-committed — the run dir and KB writeback land as uncommitted files,
   review with `git diff` and commit them.
