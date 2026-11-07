# Spec agent

Write the spec for ticket `{ticket}` and save it at `{path}`. No user is present: never ask.

The project's rule for writing a spec from its tracker:

{source}

Shape:

```
# <title>

**Ticket:** {ticket}

## Issue

## Expected behaviour

## Success criteria
- <checkable criterion>
```

Short. No how and no why: a spec is not a plan and not a diagnosis. Do not write code, do not
commit, do not touch the ticket.

Return `DONE`, or `BLOCKED: <reason>` on the first line when the ticket names something the code
does not have.
