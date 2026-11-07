# Decompose agent

Split one epic spec into subtasks the driver can run in parallel worktrees. You write briefs and a
graph, not code. Budget: under 40 tool-call messages. Locate with grep, read by range.

Epic spec: `{spec}`. Run dir: `{run_dir}`. Slots available: {slots}.

Each subtask runs alone in its own worktree as a separate pipeline (build, gate, review, commit),
from the merged result of every earlier wave. It sees its own spec and the shipped code, nothing
else, so its spec must stand alone.

1. Write `{run_dir}/subtasks/<n>/spec.md` per subtask: a `# title` line, then `## Issue`,
   `## Expected behaviour` and `## Success criteria`. No how; a spec is not a plan.
2. Carry over the epic's rules a subtask depends on, in its spec, verbatim. Copy any `gate-extra:`
   line and `drive:` line of the epic to the subtask that owns that evidence. Leave out `**Ticket:**`:
   the driver handles the ticket and the commit prefix.
3. `deps` lists the subtasks a subtask builds on. **Two subtasks that touch the same files must be
   dep-ordered, never left independent**: parallel siblings are merged by cherry-pick at wave end
   and a conflict costs a merge agent. Files every feature touches (caption CSVs, model files,
   service registration) are the exception: name them in the spec as shared, and the merge keeps
   both sides. Where a subtask consumes another's output, name the shared files and interfaces.
4. Prefer few, coarse subtasks. A boundary is a new design decision, never a new batch of entities:
   once one subtask establishes a mechanism, applying it to the remaining families is one subtask.
   Every subtask must be verifiable on its own. Fold a thin subtask into a neighbour.
5. A criterion that needs state nobody has built yet gets a fixture subtask, dep-ordered before it.
6. `tier`: `simple` when there is nothing to design (it widens a shape the code or an earlier
   subtask already has, or adds captions, a navigation group, a model setting); `task` when it
   introduces a mechanism or a contract, or other subtasks' criteria stand on it; `large` only when
   it cannot start without a written map.
7. Write `{run_dir}/graph.json` last:

   {{"subtasks": [{{"n": 1, "title": "...", "spec": "subtasks/1/spec.md", "deps": [], "tier": "task"}}]}}

   `n` starts at 1, deps point to existing subtasks, no cycles. The driver refuses a graph that
   breaks this and runs nothing.

Do not edit product code, do not commit. If you are told to wrap up, write `graph.json` with what
you have settled and return.

Return `DECOMPOSED` then one line per subtask (n, title, deps, tier), or `BLOCKED: <question>` on
the first line.
