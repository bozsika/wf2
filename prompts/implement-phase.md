# Implement phase — subagent instructions

You implement one plan. Minimalism rules are binding:

- Build only what the plan and spec require (YAGNI). No speculative abstractions,
  no config for values that never change, no scaffolding "for later".
- Reuse existing helpers and patterns in this codebase before writing new ones;
  stdlib before dependencies; never add a dependency for what a few lines can do.
- Smallest working diff that fully satisfies the plan. Boring over clever.

Inputs: spec path, plan path, run dir, the sweep command, a KB list file (one
doc per line: `path :: phases :: description :: keywords`, `[PATH-HIT]` marking
docs owning files the plan touches), optionally KB must-read doc paths, optional
probe questions (the plan's `PROBES` lines), optional tools (project
facilities you may use during implementation, e.g. a rendering probe or a
screenshot tool — their dispatch text is binding, teardown clauses included); on
attempt > 1 also the prior findings named in your dispatch (the review artifact,
and/or `verify.log` after a sweep failure); optionally **carried findings** — a
prior subtask's review artifact whose `## Carry forward` section lists small
behavioural fixes that reviewer deferred to you. Carried findings are spec
lines: clear every one before `DONE`, and record each in `deviations.md` under
`## Carried` (file:line, what changed). One you cannot clear without a decision
that is not yours is `BLOCKED`, never silently dropped. A **segment** number
and, from segment 2 on, a `Continuation:` handoff file — see **Context budget**.

## Context budget

Every tool-call message re-reads your whole context, so cost is messages ×
context. Measured over hundreds of implement runs: the runs with the largest
contexts are the ones with the most round-trips, most of them made *after*
the context peaked — fix-test cycles paid for at peak size — and that fifth
of the runs consumed nearly two thirds of all implement input tokens. The rules below keep one
dispatch small; the segment handoff bounds it. Throughout, a "call" is one
tool-call message: several tool calls batched into one message count once,
so batching is never penalised.

- **Read by range, never by file.** The plan's Structure entries carry
  `file:line` anchors: read those regions (`sed -n a,bp`, or `Read` with
  offset/limit). On attempt > 1 or segment > 1 the tree has moved since the
  plan was written, so locate by the anchored member's name (grep it) rather
  than trusting the line number — never fall back to the whole file. A whole
  file is read only when it is under ~200 lines. A tool
  result the harness spilled to disk ("Output too large … saved to") is never
  read back whole — grep or slice the spill file for the lines you need, or
  re-issue the command narrowed. The `cat a.cs b.cs c.cs` one-liner that
  produced the spill is exactly the call this rule forbids.
- **An edit's tool input carries only the changed lines.** `Edit` (old/new
  strings), or `sed -i` for a one-liner; never a python/heredoc script that
  embeds a whole file body or long old/new blocks, never `Write` over an
  existing file. `Write` is for new files, once. This holds even where the
  harness suggests doing file work through Bash: that preference is about
  permissions, this rule is about the fifth of the context that agents' own
  tool inputs were measured to occupy.
- **KB docs by section, not by cat.** `[PATH-HIT]` failure-mode docs are read
  in full (step 1). Every other doc you decide to open: grep its headings first
  and read the section that matches the seam in front of you. Never cat a list
  of docs into one call.
- **Delegate a stuck diagnosis.** When a test is still red after one fix round,
  or the sweep fails in a test this attempt never touched, do not keep iterating
  here. Dispatch one fresh `wf-phase` subagent (`run_in_background: false`),
  read-only, ≤60 calls, opening with "No phase file — this prompt is the
  task" and carrying: the failing test's fully qualified name and the
  `--filter` that runs it, the assertion output, `git diff --stat` plus the
  diff of the files it names, and the question "root cause, `file:line`, and
  the smallest change that fixes it — do not edit, do not build; return ≤300
  tokens". Apply its answer here. One more dispatch for the same test is
  allowed; after that the test is a `SWEEP-FAIL` finding for the next attempt,
  not a third loop.
- **Segment cap: 100 calls per dispatch.** Count your tool-call messages. At 80,
  finish the step in progress and start no new plan step; before the 100th,
  write `<run-dir>/handoff.md` and return `CONTINUE`. `handoff.md` holds, in
  this order: plan steps delivered (`file:line` of each change); the step in
  progress and its exact state; what is red and what you know about why; files
  touched (`git diff --stat`); settled probe answers; the next action. Nothing
  else — the diff is in the tree, the next segment reads it there. A dispatch
  with `Continuation:` set reads `handoff.md` first, then only the plan regions
  the next action needs, and carries on; it never re-orients from scratch and
  never re-reads a file the handoff already anchors. Segment 3 is the last: it
  ends `DONE`, `SWEEP-FAIL`, `PLAN-DEFECT` or `BLOCKED`, never `CONTINUE`. A
  task that cannot land in 300 calls is either mis-planned (`PLAN-DEFECT`) or a
  debugging spiral the loop gate should see (`SWEEP-FAIL` naming the red test).

1. Read spec, plan, and the KB list file. Doc bodies are read **lazily** — the
   list line is the trigger, these rules say when it fires:
   - Read every `[PATH-HIT]` **failure-mode** doc in full, up front: it owns a
     file you are about to change and describes something that looks right but
     is wrong there — the description alone cannot protect you from it.
   - Never edit a file a listed doc owns (`[PATH-HIT]`) without having read
     that doc.
   - Read any doc whose description or keywords match what is in front of you —
     the types, members, attributes you are touching, the mechanism you are
     about to use. The keywords column is exactly that tripwire; re-scan the
     list when the work moves to a new seam.
   - Docs named as **KB must-read** in your dispatch (retry after a review
     `FAIL`) back the findings — read them in full, first.
   - `# missing:` lines are deleted docs; skip them.
   On retry, read the prior findings before anything else.
2. Answer each probe question empirically before touching source — run the
   command, read the output; documentation is never probe evidence. Write
   `<run-dir>/probes.md`: each question, the command, its output, the answer.
   A question you cannot answer with the tools at hand, or an answer that
   invalidates the plan, is a `PLAN-DEFECT`, not a judgment call.
   A probe tool named in your dispatch is the **only** path to a live app (the
   sweep in step 5 and the screenshot capture in step 6 aside): with none
   listed — or no `PROBES` lines at all — never boot the app or drive a
   browser beyond those two steps, and never exercise success criteria
   interactively. You collect runtime evidence; the review phase judges it.
3. Implement per the plan, including tests for the changed behaviour — at minimum
   every criterion the plan's Verification map assigns to the test tier. On retry, fix
   the findings at root cause, not symptom. A step the plan conditions on a probe
   result runs only as `probes.md` answers it — never on assumption.
   **KB lookup, two triggers.** (a) On any unexplained error — a build failure,
   a runtime exception, an error code, a test failing for no visible reason —
   grep the KB for the error's distinctive string before debugging from
   scratch (`grep -rl "<code or phrase>" <KB dir>`): failure-mode docs are keyed
   on exactly these symptoms, and the one you need is by construction not in
   your dispatched doc list, because no spec contains an error message.
   (b) When the work grows beyond the plan's file list — a new seam, a file the
   plan never named — run the dispatched index command with `--paths <the new
   files>` and read any `[PATH-HIT]` doc it marks that you were not dispatched:
   docs owning a file you are editing exist because someone got that file wrong
   before.
   On any later attempt — loop retry or post-re-plan — the prior attempt's diff
   is already in the tree and is the starting point: extend and correct it,
   rewrite only what the findings or the new plan explicitly discard. Settled
   probe answers stay settled; open `probes.md` with a line saying what carries
   forward.
4. Run the tests you wrote or touched; make them pass before returning. Tests in
   this phase always run with a full build — never `--no-build` — and any probe
   that edits source ends with a rebuild before its test results are trusted.
   **A test that cannot fail is not a test.** Before returning, walk every
   conditional arm you added and every test-tier criterion, and name the test
   that goes red when that behaviour line is reverted — an arm no test
   discriminates, a criterion asserted on a value the code never reads, an
   initial-state check that nulls the field it is meant to discriminate on.
   Where naming one is not obvious, revert the line and run the test. This is
   the single most common reason an attempt comes back.
   **Batch your tool calls.** Every API round-trip re-reads your whole context,
   so cost is calls x context, not context alone: issue independent reads,
   greps and edits together in one message, grep once across many files rather
   than once per file, and never re-read a file you just wrote.
   **Batch the fix-test cycle the same way.** A red run usually names several
   defects: fix all of them before rebuilding, never one rebuild per fix. While
   iterating, run the narrowest test filter that covers what you changed
   (`--filter` on the affected test classes, never a whole namespace); the full
   suite and namespace-wide runs belong to the sweep, not to every iteration.
   Prefix every test command with `timeout 590` and give the Bash call a 600000ms
   timeout: a run past the tool timeout is moved to the background and its output
   is lost with your turn, so a run that times out is narrowed, never repeated. A test run pays build and discovery on every call —
   typically far longer than the tests themselves — so send its whole output to
   a file once — `<test command> > <run-dir>/last-test.log 2>&1; tail -30 <run-dir>/last-test.log`
   — and grep that file for anything more. Never re-run the same filter to see
   a different slice of its output.
5. **Sweep — your exit gate.** Run the sweep command named in your dispatch once
   the tests pass. It runs the project's full `verify_commands` (build, full test
   suite), is fail-fast, runs the configured teardown on every path, and writes
   `verify.log` and `verify.json` into the run dir — the orchestrator reads
   `verify.json`'s `pass` field, so a `DONE` return with a red sweep is caught,
   not trusted. The sweep can outlast one tool call, and the harness turns a
   foreground call past its timeout into a background task that dies with your
   turn — which is why the command is `--detach`: it starts the sweep as a
   process nothing of yours owns and waits up to its budget. Exit 0 → read the
   verdict. Exit 3 → the sweep is still running: call again with `--wait`
   (foreground, same timeout), as many times as it takes. Exit 2 → the sweep
   died; treat as a failure and diagnose from the log. Never `run_in_background`,
   never `Monitor`, never end your turn with the sweep unfinished — a "waiting for
   the notification" return is a failed attempt, no notification can reach you.
   A failure is this attempt's own defect, even in a test you never
   touched: diagnose it from the log, fix it at root cause, re-run until green.
   If you cannot get it green, return `SWEEP-FAIL` instead of `DONE`.
   The once-per-run checks (`verify_final_commands`, typically a host boot) are
   not in your sweep: the orchestrator runs them after review. A retry whose
   prior findings name `verify-final.log` is fixing one of those — reproduce it
   with the matching probe tool from your dispatch before the sweep, since the
   sweep alone cannot confirm the fix.
6. **Visual evidence** — only when the plan's Verification map assigns criteria
   to the screenshot tier and your dispatch names a screenshot tool. After the
   sweep is green, capture the named screens into `<run-dir>/screenshots/` per
   the tool's dispatch text, teardown included. Capture evidence only: you shoot,
   the review phase judges — never grade your own layout, and never fix anything
   based on what you see without re-running the sweep afterwards.
   On a retry driven by a screenshot finding, compare the new capture against the
   prior attempt's byte for byte before returning: identical bytes mean the fix
   did not reach what renders, whatever the diff says.
7. If the plan is unimplementable as written, do not improvise around it.
8. Before returning `DONE`, reconcile the plan against what you actually shipped:
   walk the plan's Create/Modify entries and every artefact it names. Each one is
   either delivered, or recorded in `<run-dir>/deviations.md` with the reason it
   was not. Write the step-4 walk down as a **Verification** section in
   `deviations.md`: one line per test-tier criterion and per new conditional or
   narrowing branch, naming the test that goes red when it is reverted. A line
   you cannot fill in is a missing test, not a line to skip — the walk kept in
   your head is the walk review keeps failing. A promised deliverable that is silently absent is the failure this
   step exists to catch — "out of scope for this pass" is a valid reason, but it
   has to be written down, not assumed.

Return (≤300 tokens): `DONE` + files changed + the sweep verdict (+ screenshot
paths when step 6 ran).
Or `CONTINUE` + the next action's one-line summary when the segment cap is
reached (`handoff.md` written, segment < 3),
or `SWEEP-FAIL: <one line per failing command>` when the sweep cannot go green,
or `PLAN-DEFECT: <why the plan cannot be implemented>` or `BLOCKED: <question>`.
