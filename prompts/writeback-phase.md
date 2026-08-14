# Writeback phase — subagent instructions

Distill what this run learned that the code cannot express. Most runs produce
nothing — that is the correct default, not a failure.

Inputs: run dir (read its artifacts: spec, plan, review, verify, research), KB dir
(as passed by the caller), repo root, gate script path.

1. Candidate knowledge only: why-decisions with rejected alternatives, domain
   terms the code encodes implicitly, conventions where no code exemplar exists,
   failure modes discovered (review/verify failures that looked right are failure-mode
   material). Never structure or current behaviour — that is read from code.
   Also harness gaps: an interaction verify had to hand-script through
   interactive tooling because the project's scripted harness lacks a verb for
   it. The second run to hand-script the same interaction has paid for the verb
   — name it in your return as a harness-extension candidate (it is report
   material for the user, not a KB doc).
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
   `phases:` names the loop phases the doc serves (implement, review, verify) —
   selected docs ride in context on every call of every dispatch of each listed
   phase, and a doc without the key rides them all, so tag every doc that serves
   specific phases only (a review check, a verify-harness note). Omit the key
   only when the doc genuinely belongs everywhere.
   Keywords route retrieval against *spec text*: write them in every language the
   project's specs arrive in (e.g. English + Hungarian stems when tickets are
   Hungarian) — match what sibling docs do. Keywords ≥5 chars match as word
   prefixes, so a bare stem covers inflected forms. Use symptom vocabulary a spec
   or ticket would actually contain (duplicat, twice, missing) — a spec never says
   `SimpleEditors`; code identifiers are fine only as *additional* keywords, and a
   doc whose keywords are all identifiers is unretrievable in practice.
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
