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

Return (≤300 tokens): `PASS` or `FAIL: <what failed, one line each>`.
