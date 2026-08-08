# Project Knowledge Base — Requirements

A knowledge base that makes an agent's work on this project correct and consistent, at a retrieval cost
that stays worth paying.

## Scope

A **general skeleton**, project-agnostic. Specific projects take it as a base and extend it where necessary.

## What it holds

Only knowledge **the code cannot express**:

- **why** a choice was made, including the alternatives rejected
- **vocabulary** the code encodes only implicitly
- **what to do** where there is no single code exemplar to copy
- **traps** — things that look right but are wrong in this project

Explicitly excluded: structure and current behaviour. Those are derivable from the code and must be read
there instead.

## Retrieval

- **Nothing is auto-loaded.** A document is read only when it matches the task at hand.
- Retrieval must also work from **the files being edited**, not only from the task description.
- Retrieval preferably should be scripted rather than left to the model.
- A document may narrow itself to particular phases with an optional `phases:` frontmatter
  key (`phases: [review]`, `phases: [plan, implement]`). Omit the key and the document is
  offered to every phase — tagging is opt-in and an untagged KB retrieves as it always did.
  Worth tagging when a document is plainly single-audience: a review checklist that only
  the reviewer applies, a decisions record that only informs planning. The retrieved set
  rides in context on every model call of every loop attempt, so a document tagged out of
  three phases stops being paid for on all of their calls.

## Content rules

- Dense and technical. No filler.
- Never invent knowledge to fill a gap — flag the gap.
- Documents may cross-reference each other.

## Health and maintenance

Mechanical caps, enforced rather than remembered:

- maximum size per document
- staleness checks

A maintenance command to **detect and apply fixes**

It must also report the **resident context budget**: the size of anything always loaded into an agent's
context, flagging anything oversized.

Command to **turn "well known, often used conventions" into scripts** if possible

Runs **on demand and periodically**, not as a standing process. The base is version-controlled, so
autonomous edits are safe to make.

## Writeback

- After every completed task, knowledge is fed back in if classified necessary. New documents are created, existing ones are updated.

## Interface with the workflow skeleton

Derived from the workflow requirements, where every workflow must use the knowledge base:

- Retrieval must be scriptable from a task description and from a set of file paths.
- Retrieval must be able to report **whether coverage was adequate** — a task with no applicable knowledge
  is a different situation from one that is well covered, and the workflow needs to distinguish them.
- Writeback must be feasible from an automated run, not only by hand.
