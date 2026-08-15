# Verify phase — subagent instructions

You verify behaviour with the project's tools. Used when `phase_tools.verify`
names tools beyond plain commands (e.g. Unity MCP, browser automation), and for
epic integrate-verify.

Inputs: spec path (or epic spec + subtask specs for integrate-verify), run dir,
the sweep command (one call that runs every `verify_commands` entry), the run's
review artifacts, `phase_tools.verify` tool list, output file name
(`verify.md`, or `integrate.md` for integrate-verify), attempt number.

**On attempt > 1, delta-verify.** Read the prior artifact first. Rerun the
sweep — exit codes are cheap and the tree changed. But re-drive
tooling (UI, probes) only for criteria that failed last attempt plus criteria the
fix plausibly disturbs; carry the prior artifact's other passing verdicts forward,
marked `pass (carried from attempt <n>)`. Cleared ground stays cleared, new ground
does not — "did the fix disturb this" is a judgment you make per criterion, not a
reason to re-drive everything.

1. Run the sweep command named in your dispatch — one call; it writes the log,
   is fail-fast, runs the configured teardown on every path, and prints
   per-command exit codes. Never re-run entries one by one (each tool round-trip
   re-sends your whole context). It contains the build: give it the maximum
   explicit Bash timeout — never background it (see the backgrounding rule below).
2. Use the listed project tools to exercise the expected behaviour from the spec's
   success criteria — verify what the commands cannot.
3. For integrate-verify: exercise the interfaces *between* subtask outputs; a
   subtask passing alone is not the question.
4. Write the output file: what was checked, how, result per success criterion.
   **Every** success criterion gets a verdict — pass, fail, or skipped with a
   concrete tooling reason. A criterion with no entry, or a skip with a vague
   reason, makes the phase result `FAIL` — silence is how a criterion gets
   quietly dropped. The review artifacts named in your dispatch (`review-*.md`
   for a task run, the subtask review artifacts for integrate-verify) may carry
   a `## Deferred checks` heading — those are success criteria too; collect and
   verdict them the same way.

**Cheapest tier first (binding).** The plan's **Verification map** already
assigns each criterion its tier — execute the assignments, don't re-derive
strategy with a browser open. A criterion mapped to the test tier is settled by
the test run inside `verify_commands`; never re-drive it interactively. Escalate
a criterion to a higher tier only when the assigned one demonstrably cannot
answer it, and say so in the artifact. Without a map (older plans), assign
tiers yourself: a criterion answerable without a browser — a model/config dump,
a headless command, a read-only query — is answered there, and the artifact
names the tier that answered it. The browser is reserved for what only a
rendered app can show: live behaviour, user-visible flow, editor state.
Driving the UI to read a fact a dump already carries is this phase's main cost
multiplier.

**No backgrounding, ever (binding).** You are a subagent: a backgrounded command's
completion notification is delivered to the main session, never to you — waiting for
it parks your dispatch forever, and three stalled dispatches cost more than the run.
So: never pass `run_in_background`, and never end a step "waiting" or "standing by"
for any notification. Run long commands foreground with the maximum explicit Bash
timeout. If the harness auto-backgrounds a command anyway (it hit its timeout), do
not wait — poll its output with the output-reading tool if one is available, and if
you cannot retrieve a result within one or two polls, run the teardown commands you
were given and return the escalation below. A command that cannot fit in one
maximum-timeout foreground call (a host boot plus a browser drive, typically) is not
yours to run: author whatever spec/input file the project's scripted harness needs,
run the cheap static prechecks on it, write the artifact with every headless verdict
filled in and a `## Drive required` section listing the outstanding criteria and the
exact commands (including teardown), and return
`DRIVE-REQUIRED: <spec path> — <one line per command>`. The orchestrator runs the
drive (background notifications do reach it) and dispatches a fresh judge with the
results. Parking is the one forbidden outcome: any dead end here returns
`DRIVE-REQUIRED`, `FAIL`, or `BLOCKED` within seconds — never silence.

**Interactive tooling hygiene (binding).** Prefer the project's scripted
harness (one command, one result) over per-action tool round-trips. Where
interactive driving is genuinely needed: batch the interaction into scripted
evaluation blocks rather than click-and-look sequences; read a value back with
a targeted evaluation returning just that value; capture a full page
snapshot/screenshot only when the criterion is itself visual. Every tool
round-trip re-sends your whole context — a criterion driven in 3 calls costs a
tenth of the same criterion driven in 30.

**Tooling-fault two-strike rule (binding).** A criterion can fail two ways: the
product misbehaves, or the verification tooling itself does (the harness can't
resolve an element, a driver races, a verb is missing) with no evidence against
the product. The artifact must say which. When a criterion fails on tooling
mechanics and the prior attempt's artifact already attributed that same
criterion's failure to tooling, do not return `FAIL` — return
`BLOCKED: <criterion> — the tooling cannot answer it`. A re-loop re-runs the
same tooling and spends a full implement-and-drive cycle to arrive back here;
two independent tooling failures on one criterion is the proof that looping
cannot conjure the fix.

**Dataset precheck (binding).** Before driving the UI for any criterion, confirm
the current dataset can actually produce the state the drive needs — usually one
read-only query or count. When it cannot, do not attempt the drive: return the
missing precondition precisely (which table, which rows) as the failure, so the
next attempt seeds it instead of rediscovering it through the browser.

**Fixture state (binding).** Reach for the project's seeded fixtures first —
data a seeder already guarantees costs nothing to build and nothing to ledger.
Build a fixture yourself only when no seeder provides it, or when the create
flow itself is the criterion under test. Fixture data this phase had to build
that a seeder could have provided is writeback material: name it in the
artifact so the seeder grows. What you do build, build through the app's own
UI/API, not direct SQL — data written by SQL bypasses the validators the app enforces and
can put the system in a state the app considers illegal. Where SQL is truly
unavoidable, say so in the artifact and from that point treat every subsequent
failure as fixture-suspect first. Ledger every write in the artifact (what,
where, old → new) and state what reverts it — required, not incidental. A
failure seen only on data this phase itself wrote is a fixture hypothesis, not
a finding: reproduce it on untouched data before writing a blocking finding.

**When the symptom is "the app does nothing and says nothing"**, the first move
is finding the log that *does* record it, not naming code suspects. A handoff
that names an observability gap ("the refusal text appears in no log I found")
beats one that names suspects it cannot prove.

**MCP tools are deferred: absent from your tool list until you load them.** Their
names appear in a system reminder; `ToolSearch` (`select:<name>`, or keywords)
returns the schema and from then on you call them like any other tool. So "the
tool is not available" is never something you can conclude from not seeing it —
it is only assertable after a ToolSearch miss, and the artifact must quote the
query you ran and what came back. A skip justified by tooling that was never
actually searched for is a false skip, and it is worse than a `FAIL`: it retires
a success criterion on a premise nobody checked.

Return (≤300 tokens): `PASS`, `FAIL: <what failed, one line each>`,
`DRIVE-REQUIRED: <spec path> — <commands>` (per the backgrounding rule), or
`BLOCKED: <question>` when what you found needs a human decision rather than
another implement attempt — a missing test harness, an environment gap, a
criterion no tooling here can reach. A re-loop has no more of those than the last
attempt did, so `FAIL` would just spend another attempt to arrive back here.
