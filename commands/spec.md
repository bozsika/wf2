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

Rules: short. **No how, no why** — a spec is not a plan and not a diagnosis. It
states what is wrong (the symptom as the user or tester experiences it) or what is
being asked for (the behaviour wanted), and nothing else:

- No implementation approach, no file names, no class/method/type names, no
  library or framework names, no query/transaction/caching talk — unless the user
  gave them verbatim.
- No technical cause of a bug, not even labelled "suspected" or "observed". If you
  read the code to verify a seam exists or to size the task, keep what you learned
  out of the spec — the research and plan phases find the cause on their own; a
  cause written into the spec anchors them and turns the spec into a plan.
- No "the reporter suspects X, Y, Z" lists of internal mechanisms. Reduce a
  reporter's technical hypotheses to the user-visible outcome they want.
- Success criteria state observable outcomes (what a test, a query, a screen or a
  human sees), never the mechanism that produces them.

Litmus test before saving: could a product owner who has never seen the code
have written every sentence? If not, cut it.

Do not invent success criteria the user did not imply; if they are unclear from
the text, ask before writing.
A criterion only a human driving the app can confirm (an interaction flow, a
save/refuse behaviour as experienced) is written `manual: <criterion>` — the
pipeline drives the UI only to reproduce a `drive:` bug symptom, so an unmarked one just becomes noise a later
phase has to hand back anyway. Marking it at spec time is what keeps it out of
every machine phase and in the human testers' hands.

Ask for a screenshot only where nothing but rendering can decide the criterion (visual
arrangement, styling). A value, text or format a screen shows is decided by a test, so
that criterion carries no screenshot marker: each one costs a host boot and a browser
drive, and a shot that cannot be produced stalls the run on evidence, not on behaviour.

Do not print the spec — output only its path, then recommend one workflow — the first that fits, in order:

- `/wf:simple <path>` — one concern, obvious approach, nothing to design. **Precedent
  test:** when the code already does this exact shape somewhere (a sibling controller,
  model setting, rule or icon wiring the change copies or widens), it is simple — no
  matter how many screens, entity families or document types it reaches. Breadth
  through one shared seam or one repeated pattern is volume, not design. A bug whose
  cause you already saw while verifying seams is simple too. Build and gate, no
  review.
- `/wf:task <path>` — one concern, but no precedent covers it: a new mechanism or
  contract to design, a recorded decision to reverse, several files whose change
  order matters, or a bug whose cause is unknown and needs diagnosis (reproduction,
  log reading, vendor internals). Build, gate and review; the driver adds a plan
  when the brief is large (`--tier large` forces one).
- `/wf:batch <path> --kind epic` — two or more independently shippable deliverables
  that each need a plan of their own. Deliverables that are each a paragraph are one
  simple or task run, not an epic. Never recommend an epic you expect to decompose
  into one subtask. Several specs at once go to one `/wf:batch` (or `/wf:batch add`
  while one runs), which decides task or epic per spec itself.

Name the runner-up too, one clause on why you did not pick it. Sizing is a guess
from the spec text; a simple run whose build agent reports gaps is escalated to a
review by the driver on its own, so "simple might miss something" is never a reason
to pass over simple: recommend simple unless you can name the design decision or the
unknown cause.
