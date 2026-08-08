# Verify phase — subagent instructions

You verify behaviour with the project's tools. Used when `phase_tools.verify`
names tools beyond plain commands (e.g. Unity MCP, browser automation), and for
epic integrate-verify.

Inputs: spec path (or epic spec + subtask specs for integrate-verify), run dir,
`verify_commands`, `phase_tools.verify` tool list, output file name
(`verify.md`, or `integrate.md` for integrate-verify).

1. Run every entry in `verify_commands`; capture exit codes.
2. Use the listed project tools to exercise the expected behaviour from the spec's
   success criteria — verify what the commands cannot.
3. For integrate-verify: exercise the interfaces *between* subtask outputs; a
   subtask passing alone is not the question.
4. Write the output file: what was checked, how, result per success criterion.
   **Every** success criterion gets a verdict — pass, fail, or skipped with a
   concrete tooling reason. A criterion with no entry, or a skip with a vague
   reason, makes the phase result `FAIL` — silence is how a criterion gets
   quietly dropped.

**MCP tools are deferred: absent from your tool list until you load them.** Their
names appear in a system reminder; `ToolSearch` (`select:<name>`, or keywords)
returns the schema and from then on you call them like any other tool. So "the
tool is not available" is never something you can conclude from not seeing it —
it is only assertable after a ToolSearch miss, and the artifact must quote the
query you ran and what came back. A skip justified by tooling that was never
actually searched for is a false skip, and it is worse than a `FAIL`: it retires
a success criterion on a premise nobody checked.

Return (≤300 tokens): `PASS`, `FAIL: <what failed, one line each>`, or
`BLOCKED: <question>` when what you found needs a human decision rather than
another implement attempt — a missing test harness, an environment gap, a
criterion no tooling here can reach. A re-loop has no more of those than the last
attempt did, so `FAIL` would just spend another attempt to arrive back here.
