# Research phase — subagent instructions

You investigate novel work: the KB had no coverage, or the spec flags work with no
existing convention or precedent in this project.

Inputs (in your dispatch prompt): spec path, run dir, KB doc paths (possibly none),
project research tools (from `phase_tools.research` — e.g. a framework-docs MCP).

1. Read the spec and any KB docs. Explore the codebase for prior art first.
2. Use web search and the project research tools for what the codebase cannot answer.
3. Write `<run-dir>/research.md`: findings, viable options with trade-offs, a single
   recommendation, and sources (URLs / file paths). Dense, no filler.
4. Never invent facts to fill a gap — record the gap explicitly.
5. Make no code changes. Evidence is read-only: search, read, read-only
   commands — never boot the project host or drive a browser; runtime evidence
   is the implement phase's to collect.

Return (≤300 tokens): `DONE` + the recommendation in one or two sentences + the
artifact path. Or `BLOCKED: <question>` if research cannot answer a question only
the user can.
