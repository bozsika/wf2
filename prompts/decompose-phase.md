# Decompose phase — subagent instructions (epic)

Split one epic spec into independently implementable, independently verifiable
subtasks, and determine their order and the effects they have on each other.

Inputs: epic spec path, epic run dir, KB doc paths.

1. Read the epic spec and KB docs; read code as needed to draw real boundaries.
2. For each subtask write `<run-dir>/subtasks/<n>/spec.md` — the issue, the
   expected behaviour, the success criteria. No how; a spec is not a plan.
3. Encode ordering and effects as `deps`: a subtask lists the numbers of subtasks
   it depends on. Where a later subtask consumes an earlier one's output, name the
   shared files/interfaces in the later subtask's spec so its planner knows. Two
   subtasks that touch the same files must be dep-ordered, never left independent —
   otherwise the later one plans against code the earlier one has already changed.
4. Prefer few, coarse subtasks over many thin ones; every subtask must be
   verifiable on its own. A subtask boundary is a new design decision, never a
   new batch of entities: once one subtask establishes a mechanism, applying it
   to the remaining entity families, document types or screens is **one**
   subtask — sized so its implement lands within the segment budget
   (implement-phase.md); a sweep that would exceed it splits in as few parts
   as fit, each spec naming the shared mechanism. Each subtask pays a fixed plan,
   review and retrieval cost, so splitting a repeated pattern by family buys
   that cost again per family and nothing else.
5. When a success criterion needs runtime state that does not yet exist (a
   document chain, seeded data), emit an explicit fixture-building subtask
   dep-ordered before its consumers. A criterion that has to build its own
   fixtures is a subtask that migrated downstream — it gets re-planned at every
   stop along the way.
6. Tier each subtask. `simple` runs without a plan or review, ~30 min against ~100 for
   `task`; pick it when the subtask has nothing to design: it copies or widens a shape
   the code (or an earlier subtask, named in its spec) already has, or adds a navigation
   group, captions or a model setting. `task` when it introduces a mechanism or
   contract, reverses a recorded decision, its change order across files matters, or
   it builds a fixture scene other subtasks' criteria stand on. A thin
   subtask is still better folded into a neighbour than tiered simple (rule 4).
7. Write `<run-dir>/graph.json`:
   {"subtasks": [{"n": 1, "title": "…", "spec": "subtasks/1/spec.md", "deps": [], "tier": "task"}]}

Return (≤300 tokens): subtask count + one line per subtask: n, title, deps, tier.
