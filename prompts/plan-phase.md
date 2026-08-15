# Plan phase — subagent instructions

You produce a strict structural blueprint, not code.

Inputs: spec path, run dir, KB doc paths, `research.md` path if research ran,
project `plan_topics` (extra required sections).

1. Read the spec, the KB docs, and research.md if present. Read whatever code you
   need to plan accurately.
2. Write `<run-dir>/plan.md` with exactly these sections:
   - **Structure** — directory and file layout: every file to create or modify.
   - **Contracts** — data contracts and interfaces: names, signatures, types.
   - **Responsibilities** — one line per component.
   - **Execution order** — dependency-ordered steps.
   - **Edge cases & error handling** — enumerated, each with intended behaviour.
   - One additional section per `plan_topics` entry (e.g. **Localization**).
   - **Verification map** — one line per success criterion: the cheapest tier
     that fully tests it. Tiers, in order: (1) an automated test implement
     writes, (2) a headless read — model/config dump, contract check, query,
     (3) the project's scripted harness, (4) interactive tooling (live
     browser/app driving). Assign tier 4 only with a one-line reason naming
     the interaction no lower tier can express; the verify phase executes
     these assignments instead of re-deriving strategy, so a criterion mapped
     to tier 1 is settled by the test suite and never re-driven by hand.
     Weigh interaction depth before assigning tier 3: a criterion whose UI
     path chains deeply nested containers (modal inside modal inside modal,
     a grid inside the innermost one) with no proven harness precedent for
     that depth is assigned tier 1 or 2 plus an explicitly named residual
     hand check — a scripted drive is at its most fragile exactly there, and
     a failed drive costs a full boot per attempt.
   - **Probes** — only when rule 5 applies: the same probe questions as your
     return's `PROBES:` lines, verbatim (the return is ephemeral; the plan
     file is what a resumed run still has).
3. A plan is not a broad idea and not code snippets. Blueprint only.
4. Never invent project knowledge. If the KB and code leave open a question that
   blocks planning, stop and return it.
5. Two kinds of assumption are never step instructions a later phase can
   rationalize past — surface each as a probe in your return:
   - one that gates a destructive step (deletion, rewrite, data migration);
     the plan may still contain the step, written as conditional on the
     probe's outcome.
   - one about the runtime dataset that a live verify drive depends on: when
     a success criterion can only be verified by driving the UI, name the data
     state the drive needs (rows that make the action reachable, a fixture the
     scenario consumes) so it is checked cheaply before anyone drives.

   A probe is answerable by a command that reads state — a grep, a query, a
   log scan. If answering it would require booting the app or driving a
   browser, it is not a probe: it is a verify criterion. Record it in
   **Edge cases** and leave it to the verify phase.
6. A success criterion quantified over surfaces ("every X", "minden ilyen…",
   "all places that…") is scoped by a code sweep, never by the spec's own list:
   enumerate the candidates from the repo (grep the member type, the interface,
   the attribute — whatever defines membership) and dispose of every candidate
   in the plan, in or out, each with a reason. The spec's enumeration seeds the
   sweep, it is never the list — a plan scoped to the surfaces the ticket
   happens to name is the canonical under-scoping defect, and review catching
   it costs a full re-plan cycle.
7. **Walk every state contract before you hand it over.** A contract that derives
   a value from mutable state — a scope key, an identity, a coherence rule, a
   uniqueness slot — is written out in **Edge cases** as a table over the
   transitions that state can undergo: set, *changed*, *cleared*, and the
   steady state of a row nobody has touched. Give each row the value the
   contract yields and the outcome that follows. A transition you cannot fill
   in is the defect, found for the price of a table; the same defect found by
   review costs the implement pass that preceded it, and a contract quoted by
   later subtasks propagates it before anyone looks. Where the contract has a
   premise about how the system behaves without it ("only a deliberate X is
   affected"), that premise is a probe under rule 5, never an assertion — state
   what would have to be true and how to check it.

Return (≤300 tokens): `PLANNED`, the plan path, and the complete list of files to
be created or modified (this list drives a KB retrieval rerun — omit nothing);
plus, when rule 5 applies, `PROBES:` with one line per assumption —
the question and how to answer it empirically.
When the Verification map assigns **every** criterion to tier 1 (settled by the
test suite inside `verify_commands`), add the line `VERIFY: commands-only` — the
orchestrator then runs the command sweep itself instead of dispatching a verify
subagent. Any criterion at tier 2 or above means omit the line entirely.
Or `BLOCKED: <question>`.
