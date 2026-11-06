---
description: Decompose an epic spec into subtasks and run each through the task or simple pipeline
argument-hint: <spec-file> [--user-verify]
---

# /wf:epic

Arguments: `$ARGUMENTS` — epic spec file, plus optional `--user-verify`.

**First action**: read `${CLAUDE_PLUGIN_ROOT}/commands/task.md` — `task`-tier subtasks run that pipeline (`simple`-tier ones the simple lane in §2), and its shorthand (`SCRIPTS`/`PROMPTS`/`MF`) and **Orchestrator discipline (binding)** apply here verbatim: never read code, KB doc bodies, or diffs; fresh subagent per heavy phase; dispatch each phase with its `phase_agents` agent as `subagent_type` (`decompose` and `integrate-verify` included); ~300-token returns; manifest write on every transition; record agent tokens from Task tool results.

## Setup

As `/wf:task` setup, but `--workflow epic`; also write `git rev-parse HEAD` to `$RUN/start-commit.txt` — the final stage's change detection needs the epic's starting point once subtask commits have cleaned the tree. `RUN` naming follows the same ticket-or-date-slug rule as `/wf:task` Setup step 2. Run phase 0 retrieval on the epic spec and record with `set-kb`.

## 1 — Decompose

`MF phase-start --phase decompose`; dispatch a subagent:

> Read and follow `$PROMPTS/decompose-phase.md`. Epic spec: `$RUN/spec.md`. Run dir: `$RUN`. KB docs: <paths>.

It writes `$RUN/subtasks/<n>/spec.md` and `$RUN/graph.json`. Then:
`MF init-subtasks --run-dir "$RUN" --graph "$RUN/graph.json"` and `MF phase-end --phase decompose --status pass --agent-tokens <n> --artifact graph.json`.

## 2 — Dispatch subtasks

Repeat until `MF next-ready --run-dir "$RUN"` prints `next: null`:

- Dispatch the subtask it names as `next` (ready = pending with all deps done, lowest n — the script walks the graph; never re-derive readiness yourself). Its `tier` picks the pipeline: `simple` → the simple lane below, `task` → the rest of this list.
- **Simple lane** (`tier: simple`): `MF setup --run-dir "$RUN/subtasks/<n>" --id <epic-id>-s<n> --workflow simple --spec "$RUN/subtasks/<n>/spec.md"`, then `MF set-kb --run-dir "$RUN/subtasks/<n>" --docs <the epic's selected list> --coverage <the epic's coverage>`. Dispatch one subagent (`phase_agents.implement`):
  > Read and follow steps 2–4 of `${CLAUDE_PLUGIN_ROOT}/commands/simple.md` — you are its executor, not an orchestrator. `SCRIPTS` = `${CLAUDE_PLUGIN_ROOT}/scripts`, `MF` = `python "$SCRIPTS/wf_manifest.py"`, every `MF` call with `--run-dir "$RUN/subtasks/<n>"`. Run dir: `$RUN/subtasks/<n>`. KB dir: `$KB`. Step 2 is an addition pass: the epic already selected <that list> — add `--exclude <that list>` to the index call and record additions with `MF set-kb --append`. Carried findings: <the carried review path, when one is pending; omit otherwise> — fix those in step 3 as well. Step 4 without `--user-verify` and without the `--stage final` call; after the green sweep record `MF set-verification --source auto --tree-hash <python "$SCRIPTS/wf_tree.py" tree-hash>`. No writeback, on-end, archive or commit. The outgrown valve's "tell the user to re-run as `/wf:task`" is your `OUTGROWN` return. Return `DONE`, `OUTGROWN`, or `BLOCKED: <reason>`, one line of detail.

  `DONE` → read `$RUN/subtasks/<n>/verify.json` (the file is the verdict, the return only the claim): green → the subtask completion step below; missing or `pass: false` → the red-sweep branch next. `OUTGROWN`, or a red sweep (first `MF set-status --run-dir "$RUN/subtasks/<n>" --status skipped` if the executor left it `running`) → re-tier in place: `MF setup --run-dir "$RUN/subtasks/<n>" --id <epic-id>-s<n> --workflow task --spec "$RUN/subtasks/<n>/spec.md" --loop-limit <loop_limit>` takes over the run dir (history and tree baseline kept, the edits so far included), then run the task pipeline below from phase 0 for the same `n`. `BLOCKED` → the escalation rule below. A carried review is consumed by the simple subtask that received it.
- Each ready `task`-tier subtask `n` runs the `/wf:task` pipeline (phases 0–6 as defined there) with run dir `$RUN/subtasks/<n>` and its own manifest: `MF setup --run-dir "$RUN/subtasks/<n>" --id <epic-id>-s<n> --workflow task --spec "$RUN/subtasks/<n>/spec.md" --loop-limit <loop_limit>` replaces the top-level setup call — the spec decompose wrote stays in place, and the per-subtask tree baseline it snapshots means a skipped predecessor's leftover dirt never rides into a later subtask's commit. Epic overrides:
  - **User verification**: with epic `--user-verify`, subtasks never wait individually — the loop gate's `waiting_user` stop is skipped (each subtask's sweep and review still gate it as usual). The single user verification happens once, at epic end.
  - **Phase 0 retrieve** runs as an addition pass over the epic's selection: first
    `MF set-kb --run-dir "$RUN/subtasks/<n>" --docs <the epic's selected list> --coverage
    <the epic's coverage>`, then dispatch phase 0 as usual with Already selected: <that list>
    and `--exclude <that list>` on the index invocation — the agent reads only the docs the
    epic did not already pick, and subtasks routinely need several of those. Append the
    returned docs, drop any `Drop:` paths; the task pipeline's own KB path additions then apply.
  - **Final stage**: the loop gate's `--stage final` run (config `verify_final_commands`,
    typically a host boot) is skipped per subtask — `set-verification` is recorded in its
    place, after the loop gate's `verify.json` checks. It runs once per epic, at the start of §3. The per-subtask commits keep
    a failure there bisectable.
  - **Writeback**: skipped per subtask; one epic-level writeback runs at the end. No
    subtask ever dispatches `writeback-phase.md`.
  - **Carry forward**: every review dispatch carries `Epic position: n of N`, with `(last)` appended when no subtask will run after it. A subtask's review `PASS` that returns `Carry forward: <n>` names small behavioural fixes the reviewer deferred; pass that `review-<A>.md` path as `Carried findings:` on the **next** subtask's implement dispatch (attempt 1 and every retry), and name each carried item in the report's Not delivered line only if the last subtask's review still lists it. A subtask that turns out to be the last one to run (a later chain skipped) inherits `(last)` — the reviewer then fixes inline.
- **No parallelism**: subtasks run **one at a time, end to end** — every phase of subtask `n` finishes before subtask `n+1` starts, and phase order within a subtask stays strict. Nothing here is batched, not even the read-only phases: every preceding subtask rewrites the tree that retrieve/research/plan read, so a digest or plan produced before its siblings land describes code that no longer exists by implement time — the implementer then either reconciles it (deviations, tokens) or, worse, follows it. Phases 3–6 additionally share one working tree, so concurrent subtasks would build and test half-finished states and review each other's `git diff`. Batching only ever bought wall-clock.
- On subtask completion: `MF set-status --run-dir "$RUN/subtasks/<n>" --status done` — the subtask skips its own writeback, so nothing else ever closes its manifest, and a manifest left `running` corrupts every later metrics pass — then `MF set-subtask --run-dir "$RUN" --n <n> --status done`. With config `auto_commit` true, stage via `python "$SCRIPTS/wf_tree.py" stage --run-dir "$RUN/subtasks/<n>"` (**never `git add -A`**) and commit now (subject from its spec title, ticket-prefixed and tooling-split per /wf:task's commit step, project commit conventions) — one commit per subtask keeps the epic bisectable; a later subtask's failure never entangles an earlier one's diff.
- A subtask that ends `skipped` (loop exhaustion) or escalates (`PLAN-DEFECT`/`BLOCKED`): `MF skip-cascade --run-dir "$RUN" --n <n>` — it marks the subtask and every transitive dependent `skipped` and prints the list for the report — plus `MF add-escalation --run-dir "$RUN" --phase "subtask-<n>" --reason "<…>"` for escalations. **The rest of the graph continues.** With config `no_stops` true, a non-security subtask escalation is instead auto-decided per `/wf:task`'s loop-gate rule (decide, record in the subtask's `escalation-answer.md`, continue) — only security stops, loop exhaustion, and real technical failure still skip a subtask and its dependents; every auto-decision lands in the epic report's own section.

## 3 — Integrate-verify

First, with config `verify_final_commands` non-empty, run the epic's one final stage yourself:
`WF_SMOKE_SINCE=$(cat "$RUN/start-commit.txt") python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --stage final --detach` (the env var lets a change-gated boot see the subtasks' commits, not just the dirty tree) — foreground, 600000ms
timeout, repeated with `--wait` while it exits 3. A red or missing `$RUN/verify-final.json` is
integrate-verify's finding: name `$RUN/verify-final.log` in the dispatch below, so a `FAIL` takes
the integrate-fix path.

`MF phase-start --phase integrate-verify`; dispatch a subagent:

> Read and follow `$PROMPTS/verify-phase.md`. Scope: cross-subtask integration. Epic spec: `$RUN/spec.md`; subtask specs: `$RUN/subtasks/*/spec.md`. Sweep: `python "$SCRIPTS/wf_verify.py" --run-dir "$RUN" --detach` (foreground, 600000ms timeout; exit 0 = verdict in `verify.json`, exit 2 = sweep died and a red `verify.json` was written, exit 3 = still running → repeat the same call with `--wait` in place of `--detach` until it exits 0 or 2). Review artifacts: `$RUN/subtasks/*/review-*.md`. Tools: <config `phase_tools.verify`>. Output: `$RUN/integrate.md`.

**Skip the command sweep when it is provably redundant**: the last subtask's final sweep (implement's, or the reviewer's own re-sweep after inline fixes) ran the full `verify_commands`, the epic's final stage above was green (or `verify_final_commands` is empty), its review passed (a simple-lane subtask: its sweep passed), and `python "$SCRIPTS/wf_tree.py" tree-hash` now equals that subtask's manifest `verification_tree_hash` (`MF read --run-dir "$RUN/subtasks/<n>" --field verification_tree_hash` — task.md's loop gate records it on every review pass; the hash is working-tree content only with `.claude/wf` bookkeeping excluded, so neither an auto_commit HEAD move nor manifest/log writes can disturb the comparison). A manifest without the field (recorded before it existed) is never a skip: run the sweep. Then the dispatch says so and integrate-verify does only the cross-subtask seam analysis (the prompt's step 2).

**With skipped subtasks in the graph, integrate-verify runs once, scoped to what shipped.** The dispatch names the skipped subtasks; criteria belonging to them are recorded `open (subtask skipped)`, not as findings — coverage failure is already known, and no retry can ship a skipped subtask. Its `phase-end` status is `pass` when the shipped seams are clean, `fail` when they are not. Seam defects among the *shipped* subtasks still get the fix dispatch below, but never the re-dispatch leg: the integrate-verify that runs after the skipped subtasks resume (`/wf:resume`) is the re-verify, so a second pass now only confirms what that pass re-checks anyway. After the scoped pass (and fix dispatch if owed): `MF set-status --status waiting_user --kind escalation` (the escalations were recorded in §2 when the subtasks were skipped), tell the user, **stop** — never continue to writeback: writeback archives the run and strands the skipped subtasks' resumable manifests.

A dispatch that ends without a usable verdict → run config `verify_teardown` before anything else.

`MF phase-end` with its verdict. On `FAIL`: **one bounded retry** — cross-subtask defects surface here first, so one recovery attempt is cheaper than escalating a fixable epic. Dispatch an implement subagent scoped to the `integrate.md` findings and nothing else (`$PROMPTS/implement-phase.md`, spec: the findings) — manifest-tracked like any phase: `MF phase-start --phase integrate-fix`, then `phase-end` with its status and `--agent-tokens`; an untracked dispatch leaves metrics under-counting every epic that hits a FAIL here. The dispatch carries `Segment: 1 of 3` and a `CONTINUE` return is handled exactly as `/wf:task` phase 3's segment rule, under `--phase integrate-fix`. Then (full graph only) re-dispatch integrate-verify with output `re-integrate.md`. A second `FAIL` → escalate (add-escalation + `set-status --status waiting_user --kind escalation`, tell the user, stop). On `BLOCKED` → escalate immediately, no retry.

With `--user-verify`: after integrate-verify passes, `MF set-status --run-dir "$RUN" --status waiting_user --kind verification --question "<what to check across the epic>"`, tell the user to answer via `/wf:resume <epic-id>`, **stop**. The user's answer is the verdict **for the epic**, not per subtask.

## 4 — Writeback

As `/wf:task` phase 6, once, over the whole epic — the writeback subagent reads all subtask artifacts. Its **On-end hooks** step runs once too, at epic level and never per subtask, with the epic's outcome artifacts named in place of one task's: `$RUN/subtasks/*/deviations.md`, the final `$RUN/subtasks/*/review-*.md` (their `## Manual` headings carry the criteria left to the human testers), `escalation-answer.md` at either depth, and `$RUN/integrate.md` (plus `re-integrate.md` when it exists) — the dispatch also names every subtask left `skipped`, since an instruction that reports what shipped needs to know what did not. Then `MF set-status --status done`, then that phase's **Archive** step (config `archive_dir`) over the epic run dir — subtask records travel inside it, never as separate archive entries.

## Report

task.md's Report template, at epic level, with a per-subtask status table (n, title, status, attempts) added inside it between Outcome and Not delivered, and skipped chains named there with the reason at the root.
