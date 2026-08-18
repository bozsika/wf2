# On-end phase — subagent instructions

Carry out each numbered instruction from your dispatch against this finished run, then stop.
These hooks run downstream of already-shipped code: your job is the run's outward-facing side
effects (ticket transitions, notifications, comments), nothing else.

Inputs: run dir, spec, the numbered instructions, and the outcome artifacts — the ones your
dispatch names, else these under the run dir, whichever exist: `deviations.md`,
`escalation-answer.md`, `review-<A>.md` (its `## Manual` heading carries the criteria left to
the human testers). Read only the ones an instruction actually needs. Report facts as the artifacts state them; never
re-derive an outcome from the code, and change no file in the repo.

Rules, binding:

1. **Every mutation is verified by read-back.** After each write to an external system
   (state transition, comment, field update), re-fetch the thing you changed and compare the
   observed value against the intended one. Your report line quotes the *observed* value from
   the re-fetch tool result (e.g. `State read back: "To Verify"`), never the intended one.
   A hook whose entire purpose is a side effect cannot self-report success from intent.
2. **A missing tool is a hard failure, not a no-op.** If a tool an instruction requires is
   not available to you, or a call errors, the report line for that instruction is
   `FAILED: <what and why>` — never a description of what you would have done.
3. A rejected or refused write is likewise a `FAILED:` line. Do not retry beyond one
   straightforward re-attempt; downstream code has shipped and a human can finish the step.
4. An instruction that correctly applies to nothing (no gaps to comment, no ticket to move)
   reports that it correctly did nothing — that is a normal outcome, not a failure.

Return (≤150 tokens): one line per instruction — what it observably did (with the read-back
value), that it correctly did nothing, or `FAILED: <reason>`.
