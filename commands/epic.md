---
description: Decompose an epic spec into subtasks and run each through the task pipeline
argument-hint: <spec-file> [--user-verify]
---

# /wf:epic

Arguments: `$ARGUMENTS` — epic spec file, plus optional `--user-verify`.

**First action**: read `${CLAUDE_PLUGIN_ROOT}/commands/task.md` — subtasks run that pipeline, and its shorthand (`SCRIPTS`/`PROMPTS`/`MF`) and **Orchestrator discipline (binding)** apply here verbatim: never read code, KB doc bodies, or diffs; fresh subagent per heavy phase; dispatch each phase with its `phase_agents` agent as `subagent_type` (`decompose` and `integrate-verify` included); ~300-token returns; manifest write on every transition; record agent tokens from Task tool results.

## Setup

As `/wf:task` setup, but `--workflow epic`. `RUN` naming follows the same ticket-or-date-slug rule as `/wf:task` Setup step 2. Run phase 0 retrieval on the epic spec and record with `set-kb`.

## 1 — Decompose

`MF phase-start --phase decompose`; dispatch a subagent:

> Read and follow `$PROMPTS/decompose-phase.md`. Epic spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>.

It writes `$RUN/subtasks/<n>/spec.md` and `$RUN/graph.json`. Then:
`MF init-subtasks --run-dir "$RUN" --graph "$RUN/graph.json"` and `MF phase-end --phase decompose --status pass --agent-tokens <n> --artifact graph.json`.

## 2 — Dispatch subtasks

Repeat until `MF next-ready --run-dir "$RUN"` prints `next: null`:

- Dispatch the subtask it names as `next` (ready = pending with all deps done, lowest n — the script walks the graph; never re-derive readiness yourself).
- Each ready subtask `n` runs the `/wf:task` pipeline (phases 0–7 as defined there) with run dir `$RUN/subtasks/<n>` and its own manifest: `MF setup --run-dir "$RUN/subtasks/<n>" --id <epic-id>-s<n> --workflow task --spec "$RUN/subtasks/<n>/spec.md" --loop-limit <loop_limit>` replaces the top-level setup call — the spec decompose wrote stays in place, and the per-subtask tree baseline it snapshots means a skipped predecessor's leftover dirt never rides into a later subtask's commit. Two epic overrides:
  - **Verify**: with epic `--user-verify`, subtasks never wait individually — skip the subtask verify phase entirely; the review verdict alone gates the loop. The single user verification happens once, at epic end.
  - **Writeback**: skipped per subtask; one epic-level writeback runs at the end.
- **No parallelism**: subtasks run **one at a time, end to end** — every phase of subtask `n` finishes before subtask `n+1` starts, and phase order within a subtask stays strict. Nothing here is batched, not even the read-only phases: every preceding subtask rewrites the tree that retrieve/research/plan read, so a digest or plan produced before its siblings land describes code that no longer exists by implement time — the implementer then either reconciles it (deviations, tokens) or, worse, follows it. Phases 3–6 additionally share one working tree, so concurrent subtasks would build and test half-finished states and review each other's `git diff`. Batching only ever bought wall-clock.
- On subtask completion: `MF set-subtask --run-dir "$RUN" --n <n> --status done`. With config `auto_commit` true, stage via `python "$SCRIPTS/wf_tree.py" stage --run-dir "$RUN/subtasks/<n>"` (**never `git add -A`**) and commit now (subject from its spec title, ticket-prefixed and tooling-split per /wf:task's commit step, project commit conventions) — one commit per subtask keeps the epic bisectable; a later subtask's failure never entangles an earlier one's diff.
- A subtask that ends `skipped` (loop exhaustion) or escalates (`PLAN-DEFECT`/`BLOCKED`): `MF skip-cascade --run-dir "$RUN" --n <n>` — it marks the subtask and every transitive dependent `skipped` and prints the list for the report — plus `MF add-escalation --run-dir "$RUN" --phase "subtask-<n>" --reason "<…>"` for escalations. **The rest of the graph continues.** With config `no_stops` true, a non-security subtask escalation is instead auto-decided per `/wf:task`'s loop-gate rule (decide, record in the subtask's `escalation-answer.md`, continue) — only security stops, loop exhaustion, and real technical failure still skip a subtask and its dependents; every auto-decision lands in the epic report's own section.

## 3 — Integrate-verify

`MF phase-start --phase integrate-verify`; dispatch a subagent:

> Read and follow `$PROMPTS/verify-phase.md`. Scope: cross-subtask integration. Epic spec: `$RUN/spec.md`; subtask specs: `$RUN/subtasks/*/spec.md`. Sweep: `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN"` (one call for all `verify_commands`; maximum timeout — it contains the build). Review artifacts: `$RUN/subtasks/*/review-*.md`. Tools: <config `phase_tools.verify`>. Output: `$RUN/integrate.md`.

**Skip the command sweep when it is provably redundant**: the last subtask's verify phase actually ran the full `verify_commands`, passed, and `python "$SCRIPTS/wf_tree.py" tree-hash` now equals that subtask's manifest `verification_tree_hash` (`MF read --run-dir "$RUN/subtasks/<n>" --field verification_tree_hash` — task.md phase 5 records it on every verify pass; the hash is working-tree content only with `.claude/wf` bookkeeping excluded, so neither an auto_commit HEAD move nor manifest/log writes can disturb the comparison). A manifest without the field (recorded before it existed) is never a skip: run the sweep. Then the dispatch says so and integrate-verify does only the cross-subtask seam analysis (the prompt's step 3). With epic `--user-verify` the subtask verifies were skipped, so the sweep always runs.

**With skipped subtasks in the graph, integrate-verify runs once, scoped to what shipped.** The dispatch names the skipped subtasks; criteria belonging to them are recorded `open (subtask skipped)`, not as findings — coverage failure is already known, and no retry can ship a skipped subtask. Its `phase-end` status is `pass` when the shipped seams are clean, `fail` when they are not. Seam defects among the *shipped* subtasks still get the fix dispatch below, but never the re-dispatch leg: the integrate-verify that runs after the skipped subtasks resume (`/wf:resume`) is the re-verify, so a second pass now only confirms what that pass re-checks anyway. After the scoped pass (and fix dispatch if owed): `MF set-status --status waiting_user --kind escalation` (the escalations were recorded in §2 when the subtasks were skipped), tell the user, **stop** — never continue to writeback: writeback archives the run and strands the skipped subtasks' resumable manifests.

A `DRIVE-REQUIRED` return is handled exactly as /wf:task phase 5 does: run the returned
commands yourself, capture results to `$RUN/drive-results.txt`, run the listed teardown plus
config `verify_teardown`, then a fresh judge dispatch finalizes `integrate.md`. A dispatch that
ends without a usable verdict → run config `verify_teardown` before anything else.

`MF phase-end` with its verdict. On `FAIL`: **one bounded retry** — cross-subtask defects surface here first, so one recovery attempt is cheaper than escalating a fixable epic. Dispatch an implement subagent scoped to the `integrate.md` findings and nothing else (`$PROMPTS/implement-phase.md`, spec: the findings) — manifest-tracked like any phase: `MF phase-start --phase integrate-fix`, then `phase-end` with its status and `--agent-tokens`; an untracked dispatch leaves metrics under-counting every epic that hits a FAIL here. Then (full graph only) re-dispatch integrate-verify with output `re-integrate.md`. A second `FAIL` → escalate (add-escalation + `set-status --status waiting_user --kind escalation`, tell the user, stop). On `BLOCKED` → escalate immediately, no retry.

With `--user-verify`: after integrate-verify passes, `MF set-status --run-dir "$RUN" --status waiting_user --kind verification --question "<what to check across the epic>"`, tell the user to answer via `/wf:resume <epic-id>`, **stop**. The user's answer is the verdict **for the epic**, not per subtask.

## 4 — Writeback

As `/wf:task` phase 7, once, over the whole epic — the writeback subagent reads all subtask artifacts. Its **On-end hooks** step runs once too, at epic level and never per subtask, with the epic's outcome artifacts named in place of one task's: `$RUN/subtasks/*/deviations.md`, `$RUN/subtasks/*/verify.md`, `escalation-answer.md` at either depth, and `$RUN/integrate.md` (plus `re-integrate.md` when it exists) — the dispatch also names every subtask left `skipped`, since an instruction that reports what shipped needs to know what did not. Then `MF set-status --status done`, then that phase's **Archive** step (config `archive_dir`) over the epic run dir — subtask records travel inside it, never as separate archive entries.

## Report

Per-subtask status table (n, title, status, attempts), skipped chains with the reason at the root, KB docs written/rejected, what the on-end hooks did, and a reminder: the run dir and KB writeback land as uncommitted files — review with `git diff` and commit them (run history is version-controlled, spec §3).

Read `manifest.json`'s `wf` field and any `wf` on a phase record. When the run-level value ends `-dirty`, or any phase carries its own, say so in one line: which phases ran which version, and that the plugin was edited outside version control while the epic was running. A long epic is exactly where a harness change slips in unnoticed, and the phases before and after it did not run the same system.
