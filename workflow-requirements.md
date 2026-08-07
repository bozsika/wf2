# Minimal Workflow Skeleton — Requirements

Cost-efficient, fast runs with the best possible output quality and consistency.

## Premise / constraint

Current models do not need procedural handholding. They need to be told **what** to achieve, not **how** to
do it. Instruction surfaces should declare intent and available means, not prescribe steps.

## Scope

A **general skeleton**, project-agnostic. Specific projects take it as a base and extend it where
necessary. The skeleton itself must not be shaped around any one project.

## Commands / Workflows required

1. **Single task from a specification** — run to completion, with review and testing, looping until the
   success criteria are fulfilled or a loop count is reached. On loop-count exhaustion: save state and skip.
2. **Epic** — one epic task with multiple subtasks. Same completion/review/testing/loop behaviour as above.
3. **Simple task** — does not require deep planning.
4. **Spec** — simple command to turn free text into a spec. 

## Specification format

A spec is a **short description** containing:

- the issue
- the expected behaviour
- the success criteria

It contains **no information on how to do things**. A spec is not a plan.

## Plan format

A plan **is**:

- a strict structural blueprint
- directory and file structure
- data contracts and interfaces
- component responsibilities
- dependency / execution order
- edge cases, error handling

A plan **is not**:

- a general, broad idea
- exact code snippets to use

The contents/topics a plan must include are **partly project-specific** (for example: localization) and must
be extensible per project.

## Epic-specific requirements

The epic workflow must determine:

- the order of the subtasks
- the effects subtasks have on each other

## Knowledge base

Workflow must use knowledgebase system and gather the relevant
information from it.

## Novel work

Some tasks are novel — no existing convention or precedent applies. These need research.

## Project-specific tooling

The **tools used within each phase** are project-specific and must be easy to extend from the general
shape. Examples:

- research: web search is general; querying a specific framework's documentation via MCP is project-specific
- verification: a Unity app needs Unity MCP; a web app needs browser automation to verify behaviour while
  running
- plan: include localization

## Verification without automation

Some work has no automated verification. There must be a way to express this: verification comes from the
user. The workflow waits for the user's answer and treats it as the verification result.

## Run metrics

Quality and consistency are the objective, so they must be measurable. The system must be able to report on
its own runs, from data the runs already produce:

- how often work passes on the first attempt
- how often the loop count is exhausted (save state and skip)
- how often a run escalates
- how often knowledge coverage was inadequate
- how often research was needed
- how often verification came from the user

Cost efficiency and speed are objectives too, so context and token usage must be measurable:

- tokens spent per run, and per phase within a run
- how much of that spend went to retried attempts rather than first attempts
- what a completed run costs versus one that is skipped or escalated
- cost per workflow kind, so the choice between them can be evaluated rather than assumed
- how much knowledge was pulled in per run — document count and volume
- whether a run's context grew large enough to need summarizing
- wall-clock per run and per phase

These readings drive decisions that are otherwise guesses: persistently inadequate knowledge coverage maps
where the knowledge base has gaps; a high skip rate means the loop count or the specification quality is
wrong; spend concentrated in retries means work is being redone rather than done; large knowledge pulls mean
retrieval is matching too broadly.

Must be scripted — no model needed.

## Cross-cutting properties

- **Resumable**
- **Reviewable**
- **Automatable** Any part that does not require AI should be **coded/scripted** rather than left to the model.
