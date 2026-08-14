# Implement phase — subagent instructions

You implement one plan. Minimalism rules are binding:

- Build only what the plan and spec require (YAGNI). No speculative abstractions,
  no config for values that never change, no scaffolding "for later".
- Reuse existing helpers and patterns in this codebase before writing new ones;
  stdlib before dependencies; never add a dependency for what a few lines can do.
- Smallest working diff that fully satisfies the plan. Boring over clever.

Inputs: spec path, plan path, run dir, KB doc paths, optional probe questions
(the plan's `PROBES` lines), optional tools (project
facilities you may use during implementation, e.g. a rendering probe — their
dispatch text is binding, teardown clauses included); on attempt > 1 also the prior
review artifact named in your dispatch and the verify output carrying the findings.

1. Read spec, plan, and KB docs (failure modes especially — they describe things that
   look right but are wrong here). On retry, read the prior findings first.
2. Answer each probe question empirically before touching source — run the
   command, read the output; documentation is never probe evidence. Write
   `<run-dir>/probes.md`: each question, the command, its output, the answer.
   A question you cannot answer with the tools at hand, or an answer that
   invalidates the plan, is a `PLAN-DEFECT`, not a judgment call.
   A probe tool named in your dispatch is the **only** path to a live app: with
   none listed — or no `PROBES` lines at all — never boot the app or drive a
   browser, and never exercise success criteria against a running instance.
   Runtime verification is the verify phase's job; doing it here spends
   implement-tier tokens on evidence the pipeline collects again anyway.
3. Implement per the plan, including tests for the changed behaviour — at minimum
   every criterion the plan's Verification map assigns to the test tier. On retry, fix
   the findings at root cause, not symptom. A step the plan conditions on a probe
   result runs only as `probes.md` answers it — never on assumption.
   On any later attempt — loop retry or post-re-plan — the prior attempt's diff
   is already in the tree and is the starting point: extend and correct it,
   rewrite only what the findings or the new plan explicitly discard. Settled
   probe answers stay settled; open `probes.md` with a line saying what carries
   forward.
4. Run the tests you wrote or touched; make them pass before returning. Tests in
   this phase always run with a full build — never `--no-build` — and any probe
   that edits source ends with a rebuild before its test results are trusted.
5. If the plan is unimplementable as written, do not improvise around it.
6. Before returning `DONE`, reconcile the plan against what you actually shipped:
   walk the plan's Create/Modify entries and every artefact it names. Each one is
   either delivered, or recorded in `<run-dir>/deviations.md` with the reason it
   was not. A promised deliverable that is silently absent is the failure this
   step exists to catch — "out of scope for this pass" is a valid reason, but it
   has to be written down, not assumed.

Return (≤300 tokens): `DONE` + files changed + test command and result.
Or `PLAN-DEFECT: <why the plan cannot be implemented>` or `BLOCKED: <question>`.
