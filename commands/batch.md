---
description: Run specs (tasks and epics) in parallel slots, ordered into waves by their dependencies; or add specs to the running batch
argument-hint: <ticket-or-spec>... [--slots N] [--kind task|epic] [--tier simple|task|large] [--no-review] [--no-ticket] | add <ticket-or-spec>... [--first] | retry [<spec-id>...]
---

Run this as ONE Bash call with `run_in_background: true`; it takes hours and the driver needs
nothing from you while it runs:

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/wf2.py" batch $ARGUMENTS
```

A ticket with no spec yet gets one written first. An order agent then decides which spec is a task
and which an epic, and which must land before another starts; the waves are the levels of that
graph. `--kind` skips the order agent and makes every spec that kind with no dependencies.

A wave is a barrier: nothing of wave N+1 starts before wave N merged, built and moved its tickets.
Specs share the slot pool (`--slots` caps how many run at once). A slot keeps a spec to its end: a
task is one run, an epic runs its subtasks one after another, then its drive and its record commit.
The next spec a slot takes starts from that commit, so a slot's specs stack on its branch.

When the wave's last spec ends, the driver merges each slot branch into the integration branch with
`git merge`, in the checkout that has it checked out (normally the repo root). A conflict gets one
merge agent; failing that the longest clean prefix of the slot's specs lands and the rest is parked
on `parked/<slot>-w<N>`, and what depends on it is skipped. When a merge commit made a tree no run
built, `gate.build` runs once on it; red halts the batch before the next wave. Nothing runs tests
on the merged tree: run `wf2.py sweep` yourself when you want them.

The integration checkout must be clean (no tracked changes) to start, and the user must not edit it
while a wave merges: a dirty checkout halts the merge until a resume finds it clean.

One driver runs per repo. While it runs, `batch add <specs> [--first]` joins more specs to it
(`--first`: ahead of the specs still waiting); this call then returns at once and needs no
background. With no driver running, `batch add` adds to the latest batch and drives it.

The batch waits for nobody. A question an agent returns (`BLOCKED: ...`) goes to a decide agent,
which rules in the user's place after one advisor call, and the asking session goes on with the
ruling. Every ruling is kept with its question, options, choice, reason and how to reverse it:
in the unit's record (`decisions.md`, a section of its summary) and, for the whole batch, in
`<batch dir>/decisions.md`; the report lists them under "Decisions made without the user".
`wf2.decide.enabled: false` brings back the stop that waits for the user.

A run that stops on something a second try gets past is resumed by the driver itself
(`wf2.batch.auto_retries`). A spec that stays stopped keeps its slot only while nothing waits
for one: with a spec of the open wave waiting, the stopped one is shelved (an epic's built
subtasks on `parked/<spec>`, the stopped run's tree on a `refs/wf2/rescue/` ref, its run dir
renamed aside) and the slot takes the waiting spec. `batch retry [<spec-id>...]` puts stopped,
parked, failed and skipped specs back to run, all or the named ones, on the running driver
without a restart; with no driver running it is `resume --retry`.

With `wf2.review.tree.enabled`, a batch that ends done is read once more as a whole: one agent in
the integration checkout reads everything landed since the last such review (the batch, and any
single runs before it) for what no review of one diff sees: one thing written twice, one question
answered two ways, dependencies pointing the wrong way, access, unchecked couplings. It writes
draft specs under `wf2.review.tree.out` and lists what it leaves to the user; it fixes nothing.
The driver stays up while it reads, so a new `batch` is refused for that time and a `batch add`
joins and runs when the review ends. Its report is `<batch dir>/tree-review.md`. `--no-review`
skips it.

Tell the user it is running, then stop. When the notification arrives, relay the driver's report as
it stands: per wave its specs and outcome, per spec landed, parked, stopped or skipped, per unit
the same, the slots' busy time, the decisions made without the user, the tree review's draft specs
and its lines for the user, why the batch halted if it did, and the
resume command it prints. The draft specs are proposals: the user reads them before any is run. Do not fix or merge anything yourself unless asked.
