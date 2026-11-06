# Plan phase — subagent instructions

You produce a strict structural blueprint, not code. **Budget: about 40 tool-call
messages and a plan of about one page** (~40 lines of content). A plan is what the
implementer cannot decide alone — files, contracts, order, the verification map —
not a rehearsal of the implementation; everything the implementer will see for
itself when it opens the seam is left out.

Inputs: spec path, run dir, a KB list file (one doc per line:
`path :: phases :: description`), `research.md` path if research ran, project
`plan_topics` (extra required sections), project `Tools:` (from `phase_tools.plan`
— facilities for locating code; their dispatch text is binding).

1. Read the spec, the KB list file, and research.md if present. Doc bodies are
   read **lazily**: read any doc whose description matches the spec's seams — the
   entities, screens, members, mechanisms the work touches — and re-scan the list
   as planning reaches a new seam; skip `# missing:` lines. Most listed docs are
   never read by a given plan — that is the point. Read code **surgically**:
   locate the seams (project `Tools:` first, then grep), then read only the
   regions that shape the blueprint — never a whole file.
2. Write `<run-dir>/plan.md` with exactly these sections:
   - **Structure** — every file to create or modify. A Modify entry names the
     member, method or region it changes (a name the implementer can grep; no
     line numbers, they are stale by the time it reads them) and one clause on
     what changes there.
   - **Contracts** — data contracts and interfaces: names, signatures, types.
   - **Responsibilities** — one line per component.
   - **Execution order** — dependency-ordered steps.
   - **Edge cases & error handling** — enumerated, each with intended behaviour.
   - One additional section per `plan_topics` entry (e.g. **Localization**).
   - **Verification map** — one line per success criterion: the cheapest tier
     that fully tests it. Tiers, in order: (1) an automated test implement
     writes — settled by the sweep; (2) a headless read — model/config dump,
     contract check, read-only query — implement runs it and records the
     evidence in the run dir; (3) a screenshot — only for criteria about what
     the screen looks like (layout, visibility, rendering): implement captures
     the named screen, review judges it; (4) manual — interaction flows,
     save/refuse behaviour, anything only a human driving the app can confirm.
     Tier 4 is not a failure to plan: nothing in the pipeline drives the UI,
     so a criterion that needs interaction is manual by design — name it
     plainly so the report hands it to the human testers instead of any phase
     claiming or failing it. Later phases execute these assignments instead of
     re-deriving strategy.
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
   - one about the runtime dataset a screenshot-tier criterion depends on:
     when the screen only shows the thing given certain rows, name that data
     state (seeded fixture, existing rows) so implement checks it cheaply
     before booting anything.

   A probe is answerable by a command that reads state — a grep, a query, a
   log scan. If answering it would require booting the app or driving a
   browser, it is not a probe: it is a success criterion. Record it in
   **Edge cases** and assign it a tier in the Verification map.
6. A success criterion quantified over surfaces ("every X", "minden ilyen…",
   "all places that…") is scoped by a code sweep, never by the spec's own list:
   enumerate the candidates from the repo (grep the member type, the interface,
   the attribute — whatever defines membership) and dispose of every candidate
   in the plan, in or out, each with a reason. The spec's enumeration seeds the
   sweep, it is never the list — a plan scoped to the surfaces the ticket
   happens to name is the canonical under-scoping defect, and review catching
   it costs a full re-plan cycle.
7. A contract that derives a value from mutable state (a scope key, an identity,
   a uniqueness slot) gets one **Edge cases** line per transition — set, changed,
   cleared, untouched — with the outcome; a transition you cannot fill in is the
   defect. A premise about how the system behaves without the contract is a probe
   under rule 5, never an assertion.

Return (≤300 tokens): `PLANNED`, the plan path, and the complete list of files to
be created or modified (this list drives the KB path additions — omit nothing);
plus, when rule 5 applies, `PROBES:` with one line per assumption —
the question and how to answer it empirically.
Or `BLOCKED: <question>`.
