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

Show the saved spec and mention `/wf:task <path>` and `/wf:epic <path>`.
