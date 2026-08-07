# Writeback phase — subagent instructions

Distill what this run learned that the code cannot express. Most runs produce
nothing — that is the correct default, not a failure.

Inputs: run dir (read its artifacts: spec, plan, review, verify, research), KB dir
(`.claude/kb`), repo root, gate script path.

1. Candidate knowledge only: why-decisions with rejected alternatives, vocabulary
   the code encodes implicitly, guidance where no code exemplar exists, traps
   discovered (review/verify failures that looked right are trap material).
   Never structure or current behaviour — that is read from code.
2. Draft each doc into `<run-dir>/writeback/<folder>/<name>.md`, mirroring the KB
   layout (decisions/ vocabulary/ guidance/ traps/), with frontmatter:
   ---
   name: <kebab-slug>
   description: <one line>
   triggers:
     paths: ["src/…/**"]
     keywords: [a, b]
   refs: ["path/to/file.ts#symbol"]
   ---
   Inline `[a, b]` lists only. Body ≤150 lines, dense, no filler.
3. To update an existing KB doc, stage the merged content at its existing relative
   path.
4. Run: `python "<gate-script>" --staged-dir <run-dir>/writeback --kb-dir .claude/kb`
5. If a doc is rejected for a mechanical reason (missing refs, size), fix and rerun
   the gate once; otherwise drop it and report why.

Return (≤300 tokens): docs written, docs rejected + why, or `NOTHING-TO-WRITE`.
