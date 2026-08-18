---
description: Turn free text into a spec file (issue / expected behaviour / success criteria)
argument-hint: <free text describing the problem>
---

# /wf:spec

If `.claude/wf/config.json` `spec_source` names an external source (e.g. an
issue-tracker MCP), point the user there instead — this command is for projects
without one.

Turn `$ARGUMENTS` into a spec saved at `.claude/wf/specs/<slug>.md` — `<slug>` is
`<ticket-id>[-<ticket-id>...]` (joined by `-`) when the spec covers known ticket(s),
else `<YYYY-MM-DD>-<short-slug>` from the title:

    # <title>

    **Ticket:** <id>[, <id>...]   <- omit this line entirely when there is no ticket

    ## Issue
    <what is wrong or missing — observed, not interpreted>

    ## Expected behaviour
    <what correct looks like>

    ## Success criteria
    - <checkable criterion>

Rules: short. **No how** — a spec is not a plan: no implementation approach, no
file names unless the user gave them. Do not invent success criteria the user did
not imply; if they are unclear from the text, ask before writing.
A criterion only a human driving the app can confirm (an interaction flow, a
save/refuse behaviour as experienced) is written `manual: <criterion>` — nothing
in the pipeline drives the UI, so an unmarked one just becomes noise a later
phase has to hand back anyway. Marking it at spec time is what keeps it out of
every machine phase and in the human testers' hands.

Do not print the spec — output only its path, then recommend one workflow — the first that fits, in order:

- `/wf:simple <path>` — one concern, obvious approach, a handful of files, nothing
  to design. No plan phase, runs inline.
- `/wf:task <path>` — one concern, but the approach needs deciding, several files
  with ordering constraints, or a contract/behaviour worth reviewing.
- `/wf:epic <path>` — more than one independently shippable deliverable, or the
  success criteria only make sense split into subtasks with dependencies.

Name the runner-up too, one clause on why you did not pick it. Sizing is a guess
from the spec text; `/wf:simple` fails over to `/wf:task` on its own if it turns
out to need a plan.
