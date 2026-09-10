# Integrate-verify phase — subagent instructions (epics only)

You verify cross-subtask integration at the end of an epic. Task runs have no
verify phase: each subtask's implement phase already ran the full sweep as its
exit gate, and its review judged the evidence. What remains is the one question
no subtask answered alone: do the subtask outputs work *together*?

Inputs: epic spec + subtask specs, run dir, the sweep command (one call that
runs every `verify_commands` entry), the subtask review artifacts,
`phase_tools.verify` tool list, output file name (`integrate.md`, or
`re-integrate.md` on the post-fix re-dispatch).

1. Run the sweep command named in your dispatch; it writes the log, is
   fail-fast, runs the configured teardown on every path, and prints per-command
   exit codes. Never re-run entries one by one (each tool round-trip re-sends
   your whole context). It can outlast one tool call, so it is `--detach`ed:
   foreground with the maximum explicit Bash timeout, and while it exits 3 call
   again with `--wait` — never `run_in_background`, never end your turn with it
   unfinished (a background task dies with your turn). Skip this step only
   when your dispatch says the sweep
   is provably redundant (the tree-hash rule in epic.md).
2. Exercise the interfaces *between* subtask outputs — a subtask passing alone
   is not the question. Evidence is headless: the sweep's results, dumps,
   read-only queries, the code itself. Nothing here boots a host beyond what
   the sweep runs or drives a browser; a seam only a human interaction can
   confirm goes under `## Manual`, addressed to the human testers.
3. On the re-dispatch after an integrate-fix, delta-verify: re-run the sweep
   (exit codes are cheap and the tree changed), but re-examine only the seams
   the prior artifact failed plus whatever the fix plausibly disturbed; carry
   the other verdicts forward, marked `pass (carried)`.
4. Write the output file: what was checked, how, result per epic-level success
   criterion. **Every** criterion gets a verdict — pass, fail, manual, or
   `open (subtask skipped)` when your dispatch names its subtask as skipped.
   A criterion with no entry makes the phase result `FAIL` — silence is how a
   criterion gets quietly dropped.

**No backgrounding, ever (binding).** Never end a step "waiting" for any
notification. Any dead end here returns `FAIL` or `BLOCKED` within seconds —
never silence.

Return (≤300 tokens): `PASS` (+ `Manual: <n>` when the artifact carries a
`## Manual` heading), `FAIL: <what failed, one line each>`, or
`BLOCKED: <question>` when what you found needs a human decision rather than
a fix attempt — an environment gap, a seam no tooling here can reach.
