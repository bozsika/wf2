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

Return (≤300 tokens): `PLANNED`, the plan path, and the complete list of files to
be created or modified (this list drives a KB retrieval rerun — omit nothing);
plus, when rule 5 applies, `PROBES:` with one line per assumption —
the question and how to answer it empirically.
Or `BLOCKED: <question>`.
