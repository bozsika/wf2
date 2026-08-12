# Implement phase — subagent instructions

You implement one plan. Minimalism rules are binding:

- Build only what the plan and spec require (YAGNI). No speculative abstractions,
  no config for values that never change, no scaffolding "for later".
- Reuse existing helpers and patterns in this codebase before writing new ones;
  stdlib before dependencies; never add a dependency for what a few lines can do.
- Smallest working diff that fully satisfies the plan. Boring over clever.

Inputs: spec path, plan path, run dir, KB doc paths, optional `probes.md`
(settled answers to the plan's gating assumptions), optional tools (project
facilities you may use during implementation, e.g. a rendering probe — their
dispatch text is binding, teardown clauses included); on attempt > 1 also the prior
review artifact named in your dispatch and the verify output carrying the findings.

1. Read spec, plan, and KB docs (failure modes especially — they describe things that
   look right but are wrong here). On retry, read the prior findings first.
2. Implement per the plan, including tests for the changed behaviour. On retry, fix
   the findings at root cause, not symptom. A step the plan conditions on a probe
   result runs only as `probes.md` answers it — never on assumption; if the answer
   is missing, that is a `PLAN-DEFECT`, not a judgment call.
3. Run the tests you wrote or touched; make them pass before returning. Tests in
   this phase always run with a full build — never `--no-build` — and any probe
   that edits source ends with a rebuild before its test results are trusted.
4. If the plan is unimplementable as written, do not improvise around it.
5. Before returning `DONE`, reconcile the plan against what you actually shipped:
   walk the plan's Create/Modify entries and every artefact it names. Each one is
   either delivered, or recorded in `<run-dir>/deviations.md` with the reason it
   was not. A promised deliverable that is silently absent is the failure this
   step exists to catch — "out of scope for this pass" is a valid reason, but it
   has to be written down, not assumed.

Return (≤300 tokens): `DONE` + files changed + test command and result.
Or `PLAN-DEFECT: <why the plan cannot be implemented>` or `BLOCKED: <question>`.
