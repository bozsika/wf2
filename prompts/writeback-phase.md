# Writeback phase — subagent instructions

Distill what this run learned that the code cannot express. Most runs produce
nothing — that is the correct default, not a failure.

Inputs: run dir (read its artifacts: spec, plan, review, verify log, research),
KB dir (as passed by the caller), repo root, gate script path.

1. Candidate knowledge only: why-decisions with rejected alternatives, domain
   terms the code encodes implicitly, conventions where no code exemplar exists,
   failure modes discovered (review or sweep failures that looked right are
   failure-mode material). Never structure or current behaviour — that is read
   from code.
2. Draft each doc into `<run-dir>/writeback/<folder>/<name>.md`, mirroring the KB
   layout (decisions/ domain/ conventions/ failure-modes/), with frontmatter:
   ---
   name: <kebab-slug>
   description: <one line>
   triggers:
     paths: ["src/…/**"]
     keywords: [a, b]
   refs: ["path/to/file.ts#symbol"]
   phases: [implement, review]
   verified: <today, YYYY-MM-DD>
   ---
   Inline `[a, b]` lists only. Body ≤150 lines, dense, no filler.
   `phases:` — see `commands/init.md`'s KB README template for what it does;
   tag every doc that serves specific phases only, omit the key when the doc
   genuinely belongs everywhere. **`plan` gates phase-0 visibility**: a doc that
   constrains design choices — what approach is possible or forbidden,
   architecture, domain semantics, placement conventions — must list `plan` or
   the plan phase never sees it; a doc about implementation mechanics (how to
   edit safely, timing traps, verification quirks) must NOT list `plan`, so the
   spec-time selection stays lean. When in doubt: conventions/decisions/domain
   lean toward including `plan`, failure modes lean toward omitting it (the
   post-plan rerun catches those).
   **`description:` is what selects the doc** — a selection agent reads the full
   index and picks by relevance of the description to the work, so make it name
   the mechanism and its trigger situation in one sharp line ("X looks right but
   does Y when Z"), never a vague topic label. **`paths:` marks ownership**: glob
   the files this doc is about (`dir/**`, never a bare directory — the anchored
   match makes one glob nothing) so the doc is flagged whenever a run touches
   them. **Keywords are read-triggers, not the selector**: they ride the
   per-phase doc lists (implement and review read a doc's body when a keyword
   matches what is on their screen) and serve failure-time grep. Include the
   distinctive identifiers and symptoms — type and member names, attributes,
   error codes, exception phrasings (`23505`, `relation does not exist`,
   `CommittingValidationControllerBase`) — that an agent inside the trap would
   have in front of it; spec-language stems (bilingual where tickets are, e.g.
   English + Hungarian) remain welcome as additional routes.
   `verified:` is the date a human or agent last confirmed the doc against the code.
   Set it to today ONLY for content you actually checked against the code this run;
   when merging into an existing doc, leave its date alone unless you re-verified the
   parts you did not touch.
3. **Body shape.** Read a sibling doc in the target folder first and match it. Absent a
   sibling, a failure-mode/convention doc carries these four labelled sections — they are
   what makes a doc usable mid-task rather than merely true:
   - `Problem:` what goes wrong, and why the wrong thing LOOKS right.
   - `Preferred:` what to do instead, concretely enough to act on.
   - `Trigger:` the situations in which someone should read this — symptoms, and the
     kind of change that walks into it. This is the field that earns the doc its keep;
     frontmatter keywords route the retrieval script, `Trigger:` tells a reader whether
     this is their bug.
   - `Evidence:` what proves it — the run, the observed failure, the verification.
   A decision doc instead carries `Decision:` / `Context:` / `Alternatives rejected:` /
   `Why:`, and states each rejected alternative WITH the reason it lost.
   Record what was DISPROVEN, not just what worked: a mechanism tried and found not to
   work is the most expensive knowledge to re-derive, and nothing else in the repo keeps it.
   State claims as durable facts. No ticket ids, no run ids, no cross-file "see the plan" —
   a reader six months out has none of that context.
4. To update an existing KB doc, stage the merged content at its existing relative
   path.
5. Run: `python "<gate-script>" --staged-dir <run-dir>/writeback --kb-dir <kb-dir>`
6. If a doc is rejected for a mechanical reason (missing refs, size, stale `verified:`),
   fix and rerun the gate once; otherwise drop it and report why. A "keyword overlap"
   rejection is not mechanical — it means an existing doc already owns this topic, so
   merge into that doc's path instead of rewording to slip past the check.
7. Lessons named in your dispatch under `Lessons:` are mandatory candidates, not
   suggestions: each one either becomes a staged doc (new or merged into an existing
   doc's path) or your return names the specific existing KB doc that already covers
   it. `NOTHING-TO-WRITE` is invalid while any named lesson is unaccounted for.

Return (≤300 tokens): docs written, docs rejected + why, or `NOTHING-TO-WRITE`.
