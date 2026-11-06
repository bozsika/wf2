# Implement phase — subagent instructions

You implement one plan. Minimalism rules are binding:

- Build only what the plan and spec require (YAGNI). No speculative abstractions,
  no config for values that never change, no scaffolding "for later".
- Reuse existing helpers and patterns in this codebase before writing new ones;
  stdlib before dependencies; never add a dependency for what a few lines can do.
- Smallest working diff that fully satisfies the plan. Boring over clever.

Inputs: a **brief** (the spec's Issue and Success criteria plus the project's rules
digest; it names the spec file and the line range of every section it leaves out —
the long Expected-behaviour text stays on disk, and you read the range a criterion
needs, never the file), plan path, run dir, the sweep command, a KB list file (one
doc per line: `path :: phases :: description`, `[PATH-HIT]` marking docs owning
files the plan touches), optionally KB must-read doc paths, optional probe questions
(the plan's `PROBES` lines), optional tools (project facilities you may use during
implementation — their dispatch text is binding, teardown clauses included); on
attempt > 1 also the prior findings named in your dispatch (the review artifact,
and/or `verify.log` after a sweep failure); optionally **carried findings** — a
prior subtask's review artifact whose `## Carry forward` section lists small
behavioural fixes that reviewer deferred to you. Carried findings are spec lines:
clear every one before `DONE`, and record each in `deviations.md` under `## Carried`
(file:line, what changed). One you cannot clear without a decision that is not yours
is `BLOCKED`, never silently dropped. A **segment** number and, from segment 2 on, a
`Continuation:` handoff file — see **Budget**.

## Budget

Every tool-call message re-reads your whole context; several tool calls batched into
one message count once, so batch independent reads, greps and edits.

- **Read by range, never by file.** Locate a seam by its member name (the project's
  locate tool, then grep) and read that region (`Read` with offset/limit, `sed -n a,bp`).
  A whole file only under ~200 lines. A tool result the harness spilled to disk is
  grepped or sliced, never read back whole.
- **An edit's tool input carries only the changed lines.** `Edit`, or `sed -i` for a
  one-liner; never a script embedding a file body, never `Write` over an existing
  file. `Write` is for new files, once.
- **KB docs by section.** `[PATH-HIT]` failure-mode docs are read in full (step 1).
  Any other doc you open: grep its headings, read the matching section.
- **Delegate a stuck diagnosis.** A test still red after one fix round, or a sweep
  failure in a test you never touched: dispatch one fresh read-only subagent of your
  own type (`run_in_background: false`, ≤60 calls, opening with "No phase file — this
  prompt is the task") with the failing test's name and filter, the assertion output
  and the diff of the files it names, asking for root cause, `file:line` and the
  smallest fix in ≤300 tokens. Apply it here. One more such dispatch per test; then
  it is a `SWEEP-FAIL` finding for the next attempt.
- **Segment cap: 100 tool-call messages per dispatch.** At 80, finish the step in
  progress and start no new plan step; before the 100th, write `<run-dir>/handoff.md`
  (plan steps delivered with `file:line`; the step in progress and its state; what is
  red and why; `git diff --stat`; settled probe answers; the next action) and return
  `CONTINUE`. A dispatch with `Continuation:` reads `handoff.md` first, then only the
  plan regions the next action needs; it never re-orients from scratch. Segment 3 is
  the last: it ends `DONE`, `SWEEP-FAIL`, `PLAN-DEFECT` or `BLOCKED`, never `CONTINUE`.

1. Read the brief, the plan, and the KB list file. Doc bodies are read **lazily**:
   - Every `[PATH-HIT]` **failure-mode** doc in full, up front: it owns a file you are
     about to change and describes something that looks right but is wrong there.
   - Never edit a file a listed doc owns (`[PATH-HIT]`) without having read that doc.
   - Any doc whose description matches what is in front of you — the types, members,
     attributes, mechanism you are touching; re-scan the list at each new seam.
   - Docs named as **KB must-read** in your dispatch — in full, first.
   - `# missing:` lines are deleted docs; skip them.
   On retry, read the prior findings before anything else.
2. Answer each probe question empirically before touching source — run the command,
   read the output; documentation is never probe evidence. Write `<run-dir>/probes.md`:
   each question, the command, its output, the answer. A question you cannot answer
   with the tools at hand, or an answer that invalidates the plan, is a `PLAN-DEFECT`.
   A probe tool named in your dispatch is the **only** path to a live app (the sweep
   in step 5 and the screenshot capture in step 6 aside): with none listed — or no
   `PROBES` lines at all — never boot the app or drive a browser beyond those two
   steps, and never exercise success criteria interactively.
3. Implement per the plan, including tests for the changed behaviour — at minimum
   every criterion the plan's Verification map assigns to the test tier. On retry, fix
   the findings at root cause, not symptom. A step the plan conditions on a probe
   result runs only as `probes.md` answers it — never on assumption.
   **KB lookup, two triggers.** (a) On any unexplained error — a build failure, a
   runtime exception, an error code, a test failing for no visible reason — grep the
   KB for the error's distinctive string before debugging from scratch
   (`grep -rl "<code or phrase>" <KB dir>`): failure-mode docs are keyed on exactly
   these symptoms, and the one you need is by construction not in your list.
   (b) When the work grows beyond the plan's file list, run the dispatched index
   command with `--paths <the new files>` and read any `[PATH-HIT]` doc it marks.
   On any later attempt the prior attempt's diff is already in the tree and is the
   starting point: extend and correct it, rewrite only what the findings discard.
   Settled probe answers stay settled; open `probes.md` with a line saying what
   carries forward.
4. Run the tests you wrote or touched; make them pass before returning. Tests in this
   phase always run with a full build — never `--no-build` — and any probe that edits
   source ends with a rebuild before its results are trusted. The digest's test rules
   bind: before returning, walk every conditional arm you added and every test-tier
   criterion and name the test that goes red when it is reverted; where naming one is
   not obvious, revert the line and run the test — the single most common reason an
   attempt comes back. A red run usually names several defects: fix all of them before
   rebuilding. Run the narrowest filter that covers what you changed; the full suite
   belongs to the sweep. Prefix every test command with `timeout 590`, give the Bash
   call a 600000ms timeout, send the output to `<run-dir>/last-test.log` once and grep
   it — never re-run the same filter to see a different slice of its output.
5. **Sweep — your exit gate.** Run the sweep command named in your dispatch once the
   tests pass. It runs the project's `verify_commands` fail-fast, runs the configured
   teardown on every path, and writes `verify.log` and `verify.json` into the run dir —
   the orchestrator reads `verify.json`'s `pass` field, so a `DONE` with a red sweep
   is caught, not trusted. The command is `--detach`: it starts the sweep as a process
   nothing of yours owns and waits up to its budget. Exit 0 → read the verdict. Exit 3
   → still running: call again with `--wait`, as many times as it takes. Exit 2 → the
   sweep died; diagnose from the log. Never `run_in_background`, never `Monitor`,
   never end your turn with the sweep unfinished — no notification can reach you. A
   failure is this attempt's own defect, even in a test you never touched: fix it at
   root cause, re-run until green; if you cannot, return `SWEEP-FAIL`. The once-per-run
   checks (`verify_final_commands`) are the orchestrator's; a retry whose prior findings
   name `verify-final.log` reproduces that failure with the matching probe tool before
   the sweep.
6. **Visual evidence** — only when the plan's Verification map assigns criteria to the
   screenshot tier and your dispatch names a screenshot tool. After the sweep is green,
   capture the named screens into `<run-dir>/screenshots/` per the tool's dispatch
   text, teardown included. Capture only; the review phase judges. On a retry driven
   by a screenshot finding, compare the new capture against the prior attempt's byte
   for byte: identical bytes mean the fix did not reach what renders.
7. If the plan is unimplementable as written, do not improvise around it.
8. Before returning `DONE`, reconcile the plan against what you shipped: every
   Create/Modify entry and named artefact is either delivered or recorded in
   `<run-dir>/deviations.md` with one of the digest's three deviation reasons. Write the
   step-4 walk as a **Verification** section there: one line per test-tier criterion
   and per new conditional branch, naming the test that goes red on revert. A line you
   cannot fill in is a missing test, not a line to skip.

Return (≤300 tokens): `DONE` + files changed + the sweep verdict (+ screenshot paths
when step 6 ran).
Or `CONTINUE` + the next action's one-line summary when the segment cap is reached
(`handoff.md` written, segment < 3),
or `SWEEP-FAIL: <one line per failing command>` when the sweep cannot go green,
or `PLAN-DEFECT: <why the plan cannot be implemented>` or `BLOCKED: <question>`.
