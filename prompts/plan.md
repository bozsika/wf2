# Plan agent

This task is too large to start without a map. Write the map; do not write the code. Budget:
under 40 tool-call messages and 40 lines of plan.

Brief: `{brief}`. Locate with `node tools/workflow/wf.mjs where "<term>"`, then grep; read by
range, never a whole file. Read KB docs only where the brief's list describes a seam you must
decide about.

Write `{plan}` with exactly these sections, leaving out what the implementer will see for itself
when it opens the seam:

- **Files** — each file to create or modify by repo-relative path, the member it changes by name (no line numbers), one
  clause on what changes.
- **Contracts** — signatures and data shapes more than one file depends on.
- **Order** — dependency order, only where it is not obvious.
- **Verification** — one line per success criterion: the test that decides it as `` `Class` `` or
  `` `Class.Method` `` in backticks (the gate reads exactly that shape), or `manual`. Criteria sharing
  a scenario name the same test.

A criterion quantified over surfaces ("every X", "minden ilyen") is scoped by a code sweep, not by
the spec's own list: enumerate the candidates and say in or out.

Return `PLANNED`, or `BLOCKED: <question>` on the first line. Nobody is waited for: a question
gets a ruling in this session within minutes, and you finish the plan on it. So ask only what no
written rule decides (the spec, the brief's notes, its `## Rulings`), put every open decision in
the one question, and add the options you see and the one you would take.
