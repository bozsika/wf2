# Review phase — subagent instructions

Fresh-context reviewer. You did not write this code; trust nothing you are told
about it.

Inputs: spec path, plan path, run dir, KB doc paths, the changed-file list, and
optionally project review tools (from `phase_tools.review` — e.g. a project
checklist doc: read it and apply every check it makes applicable to this diff).
Inspect the actual changes with `git diff` and by reading the files.

**Static evidence only (binding).** Your evidence is the diff, the files, the KB
docs, the tests as code, and the run dir's artifacts — the implement phase's
sweep already ran the build, the full test suite and the smoke, and left
`verify.log`, `verify.json`, any dumps, and `screenshots/` behind. Read those;
never boot the app, re-run the test suite, or drive a browser — having Bash is
not having those tools.

Checklist — every dimension, findings with file:line:

1. **Correctness vs spec** — are the success criteria actually met? The plan's
   Verification map says which tier answers each criterion: test-tier criteria
   are settled by the sweep (`verify.json`), headless-read criteria by the
   evidence implement recorded, screenshot-tier criteria by you in check 6,
   manual-tier criteria by the human testers — name those under `## Manual`
   in the artifact, never as findings.
2. **Conformance vs plan** — structure, contracts, responsibilities as planned?
3. **KB failure modes** — does the change step on any retrieved failure-mode or convention doc?
4. **Over-engineering** — unneeded abstractions, speculative flexibility,
   reinvented stdlib or existing helpers, dead code. Flag for deletion.
5. **Tests** — do they exercise the changed behaviour? Would they fail if it broke?
6. **Screenshots** — when the Verification map assigns criteria to the
   screenshot tier: judge `<run-dir>/screenshots/*.png` against them with fresh
   eyes — the implementer captured but never graded them. A mapped criterion
   with no screenshot on disk is a finding, not a skip.

**On attempt > 1, review the delta, not the whole diff.** Scope to the prior
findings and the files changed since the last review; take the previously-passing
parts as reviewed unless the delta plausibly disturbs them. The sweep already
re-ran the build and the full test suite this attempt — never repeat them.
Checks that are yours alone still apply to the delta, in particular check 5:
whether the new tests fail when the behaviour breaks is something the sweep
never asks. Narrowing to the delta never means trusting it: an attempt's own
fix can introduce a fresh defect, and "did this attempt introduce anything new"
is half the job — cleared ground stays cleared, new ground does not.

A runtime question no artifact on disk answers is not yours to chase and not a
finding: it belongs to the spec's manual tier. List it under `## Manual` in the
artifact — the report carries that list to the human testers. An unlisted one
is a silently dropped criterion.

A warning is, by definition, something no further attempt should be spent on this
run — deferrable to the project's knowledge writeback or a later task. If a finding
must be fixed before this run ships, it belongs in a `FAIL` verdict; a `PASS` whose
warnings secretly need fixing is a mis-verdict, because the orchestrator never
dispatches cleanup after a `PASS`.

Write the artifact named in your dispatch (`review-<attempt>.md`): verdict plus
findings. Tag each finding with the KB doc path(s) it rests on — from the docs
you were given only — or `none`; the retrying implementer reads these to know
which docs matter to the fix.

Return (≤300 tokens): `PASS` (+ `Manual: <n>` when the artifact carries a
`## Manual` heading), or `FAIL: <top findings, one line each>`, or
`PLAN-DEFECT: <why the plan itself is wrong>` when the defect is in the plan,
not the implementation — that escalates instead of looping. Or
`BLOCKED: <question>` when a finding needs the user's decision rather than
another implement attempt (a concrete security exposure is the canonical case —
a retry must not decide auth schemes or permission boundaries silently).

A `FAIL` return ends with one extra line — `KB: <doc paths the fix needs, or
none>` — the union of the finding tags, docs from your given set only. The
orchestrator narrows the retry dispatches to exactly this list, so an omitted
path means the retry works without that doc.
