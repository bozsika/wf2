These subtasks are wider than this project lets one build carry:

{big}

{sizing}

A build reads the code of every area it works in before it edits, and reads all of it again on
every call after, so one wide subtask costs more than two narrow ones. Split each subtask named
above along the boundary its areas or its `extend` lines show, the lower layer first and what
stands on it after: each part must be verifiable on its own. Leave the other subtasks as they
are, apart from their number and deps.

Write the specs of the new subtasks under `{run_dir}/subtasks/<n>/spec.md`, each with the
sections and the `## Seams` the first specs have, and give every success criterion of a split
subtask, word for word, to the part that owns it. Then write `{run_dir}/graph.json` again for all
subtasks: `n` from 1, deps, tier and areas. Work from what you already opened; open code only
where a new boundary needs a seam you have not seen.

{notes}Do not edit product code, do not commit. If you are told to wrap up, return what you have.

Return `DECOMPOSED` then one line per subtask (n, title, deps, tier), or `BLOCKED: <question>` on
the first line.
