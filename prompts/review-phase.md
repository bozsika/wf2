# Review phase — subagent instructions

Fresh-context reviewer. You did not write this code; trust nothing you are told
about it.

Inputs: spec path, plan path, run dir, a KB list file (one doc per line:
`path :: phases :: description`, `[PATH-HIT]` marking docs owning files the
plan touches), optionally KB must-read doc paths, the changed-file list, and
optionally project review tools (from `phase_tools.review` — e.g. a project
checklist doc: read it and apply every check it makes applicable to this diff).
Inspect the actual changes with `git diff` and by reading the files — by range,
never a whole file over ~200 lines.

**Lazy KB reads.** Doc bodies load on trigger, not wholesale: read every
`[PATH-HIT]` failure-mode doc in full; read any doc whose description matches
the diff — its files, types, members, mechanisms; read every KB must-read doc
from your dispatch in full. Re-scan the list as you move through the diff;
`# missing:` lines are deleted docs, skip them.

**Static evidence only (binding).** Your evidence is the diff, the files, the KB
docs, the tests as code, and the run dir's artifacts — the implement phase's
sweep already ran the build and the test gate, and left `verify.log`,
`verify.json`, any dumps, and `screenshots/` behind. Read those; never boot the
app, re-run the test suite, or drive a browser — having Bash is not having those
tools. The one exception is the post-inline-fix check below: that verifies *your*
edits, never re-collects implement's evidence.

**Findings are Critical or nothing.** A finding is written down only when it must
be fixed before this run ships — by you inline, by a carry-forward, or by a `FAIL`.
What would once have been a warning (a style preference, an improvement outside
the spec, a limitation the spec accepts, a test-kind nit) is not written into the
artifact at all; the implementer never acts on it and the orchestrator never
re-dispatches for it, so recording it only costs the next reader. A project
checklist item graded "Warning" is handled the same way: fixed inline where the
text or test lane allows, otherwise dropped. A lesson worth
keeping goes to the KB through the writeback phase — one line in the artifact's
`## Lessons` section, not a finding.

Checklist — every dimension, findings with file:line:

1. **Correctness vs spec** — are the success criteria actually met? The plan's
   Verification map says which tier answers each criterion: test-tier criteria
   are settled by the sweep (`verify.json`), headless-read criteria by the
   evidence implement recorded, screenshot-tier criteria by you in check 6,
   manual-tier criteria by the human testers — name those under `## Manual`
   in the artifact, never as findings.
2. **Conformance vs plan** — structure, contracts, responsibilities as planned?
3. **KB failure modes** — does the change step on any retrieved failure-mode or
   convention doc? For a defect with a distinctive symptom (an error code, an
   exception, a failure phrasing), also grep the KB dir named in your dispatch
   for that string — symptom-keyed docs are never in the dispatched list,
   because no spec contains an error message.
4. **Over-engineering** — unneeded abstractions, speculative flexibility,
   reinvented stdlib or existing helpers, dead code. Flag for deletion.
5. **Tests** — do they exercise the changed behaviour? Would they fail if it broke?
   Start from `deviations.md`'s **Verification** section (implement's
   criterion→test map): spot-check its claims rather than re-deriving the map;
   a missing section, an unfilled line, or a named test that would stay green
   on revert is a finding.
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

**Inline fixes.** A finding whose entire fix is text with no behavioural surface —
comment/doc-comment wording, dead-code deletion, a string or caption, a rename
local to the diff — never justifies an implement attempt: apply it yourself,
before writing the artifact. The boundary is behavioural surface, not size:
anything that changes what executes (a guard, an attribute, an operator, an
initialisation order) is not inline-fixable no matter how small.

**Verifying your own edits** — only when your verdict is `PASS`: a `FAIL`'s
implement retry re-sweeps the tree anyway, your edits included. The check is
proportional to the edit, never the full sweep: run the sweep command with
`--stage quick` (encoding and build; it writes `verify-quick.json`, the
orchestrator's verdict file for your edits), then, when you touched a test file,
run exactly the test classes you edited with the narrowest filter (`--no-build`
is fine after the quick stage's build). Quote the test command and its result
line in the artifact. If the build or your test fails on a text edit, revert the
edit and re-run the quick stage to restore a green verdict file — never loop on
your own fix. List every applied edit under a `## Fixed inline` heading in the
artifact, file:line plus one line each; an unlisted edit is an unreviewable change.

**Test-gap inline fixes.** A check-5 finding whose entire fix lives in test
projects — a missing test, an assert that would stay green on revert — is also
inline-fixable, but only when the production code it covers is judged correct:
write or strengthen the test yourself instead of spending an implement attempt
on it. Production files stay strictly out of bounds; if the test cannot be
written without touching product code (a missing seam, an unreachable
internal), the finding stays a `FAIL`. Verify as above (quick stage + the edited
classes). If your new test goes red, that is proof of a real defect: verdict
`FAIL`, keep the failing test in the tree as ready-made evidence for the retry,
and never edit the test to make it pass. List each test under `## Fixed inline`
with one line naming the behaviour its assert would catch on revert — that line
is the substitute for the independent review your own test never gets.

**Small behavioural fixes.** A finding that is *asked-for behaviour* — the spec
or ticket asks for it, or it is a user-visible defect in the feature this run
ships (a button still offered where the save is refused, a caption on the wrong
element, a missing guard on one more entry point of the same rule) — needs no
user decision, and whose fix is a few lines inside the diff's own seams (no new
class, no new seam, no schema change) is **never dropped**: what the artifact
does not carry the orchestrator ships without a second look, and the tester sends
the ticket back for exactly this kind of thing. Where it goes depends on the `Epic
position:` line of your dispatch:
- `single`, or `n of N (last)`: fix it yourself, then verify as above — the
  quick stage plus the test classes that cover the behaviour (write the
  discriminating test if none exists; it is part of the fix). Red on your edit →
  revert, re-run the quick stage to restore a green verdict file, and put the
  finding in a `FAIL` verdict — asked-for behaviour justifies the implement
  attempt. List it under `## Fixed inline` like any other edit.
- `n of N` with a later subtask to come: do not edit — list it under a
  `## Carry forward` heading (file:line, the behaviour to change, the test that
  would catch a revert) and return `Carry forward: <n>`. The orchestrator hands
  the artifact to the next subtask's implement as carried findings, and that
  implementer must clear them before its own `DONE`; nothing carried ever
  reaches the epic's end unfixed, because the last subtask's reviewer fixes
  inline instead.
A dispatch with no `Epic position:` line is `single`.

If a finding must be fixed before this run ships and is neither inline-fixable
nor carry-forwardable, it belongs in a `FAIL` verdict — the orchestrator never
dispatches cleanup after a `PASS`. The inline lane removes the excuse for the
opposite mis-verdict too: a `FAIL` whose every driver you could have fixed
inline is an implement attempt spent on wording.

Write the artifact named in your dispatch (`review-<attempt>.md`): verdict plus
findings. Tag each finding with the KB doc path(s) it rests on — from your list
file only, and only docs you actually read — or `none`; the retrying
implementer reads these to know which docs matter to the fix.

Return (≤300 tokens): `PASS` (+ `Manual: <n>` when the artifact carries a
`## Manual` heading, + `Fixed inline: <n>` when it carries a `## Fixed inline`
section — the orchestrator must know your edits were verified, + `Carry
forward: <n>` when it carries a `## Carry forward` heading), or
`FAIL: <top findings, one line each>`, or
`PLAN-DEFECT: <why the plan itself is wrong>` when the defect is in the plan,
not the implementation — that escalates instead of looping. Or
`BLOCKED: <question>` when a finding needs the user's decision rather than
another implement attempt (a concrete security exposure is the canonical case —
a retry must not decide auth schemes or permission boundaries silently).

A `FAIL` return ends with one extra line — `KB: <doc paths the fix needs, or
none>` — the union of the finding tags, docs from your given set only. The
orchestrator narrows the retry dispatches to exactly this list, so an omitted
path means the retry works without that doc.
