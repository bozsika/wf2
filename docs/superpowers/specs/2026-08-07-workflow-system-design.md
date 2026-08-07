# AI SDLC Knowledge Base + Workflow System — Design

Date: 2026-08-07
Status: approved design, pre-implementation
Sources: `knowledge-base-requirements.md`, `workflow-requirements.md`

## 1. Summary

A reusable Claude Code **plugin** (this repo) providing knowledge-base conventions and workflow
commands for AI-driven SDLC, generic across projects/languages. Project-specific knowledge and
configuration live in each project at conventional paths the plugin expects.

Core architectural decisions (settled during brainstorming):

- **Target**: Claude Code only. Distribution: Claude Code plugin.
- **Orchestration**: model-driven thin orchestrator. The main session dispatches subagents and makes
  loop/escalation decisions; it never reads code, KB bodies, or diffs. Every heavy phase runs in a
  fresh subagent. Artifacts pass **through files**, never through context; subagents return capped
  summaries (~300 tokens) to the orchestrator.
- **Context budget**: every session/agent stays under 100k tokens. Enforced by the dispatcher
  discipline above, bounded KB retrieval, and per-agent token recording in the run manifest
  (metrics flag violations).
- **Escalation** = save state, ask the user. In an epic, a blocked subtask is skipped (plus its
  dependents); the rest continues.
- **Workflow selection**: the user picks the command explicitly. No auto-classification.
- **Specs**: `/wf:task` and `/wf:epic` require a spec file. Spec *source* is project-specific
  (hand-written, `/wf:spec`, or e.g. a Jira/YouTrack MCP — declared in project config).
- **Writeback**: automatic at run end, mechanically gated, reviewed via git diff.
- **Simplification**: no standalone pass. Minimalism rules are baked into the implement-phase
  prompt; over-engineering is a standard dimension of the review-phase checklist.

## 2. Repository layout (the plugin)

```
workflow-system/
  .claude-plugin/plugin.json
  commands/
    wf-task.md  wf-epic.md  wf-simple.md  wf-spec.md
    wf-resume.md  wf-init.md  wf-kb.md  wf-metrics.md
  skills/            # shared phase prompts (plan / implement / review / verify / writeback
                     # subagent instructions), referenced by commands, not duplicated
  scripts/           # Python 3, stdlib only
    kb_retrieve.py   # trigger-match retrieval + coverage signal
    kb_check.py      # staleness, size caps, dedup scan, resident-budget report
    wf_manifest.py   # create/update/read run manifests
    wf_gate.py       # writeback quality gates
    wf_metrics.py    # report over all manifests
  docs/superpowers/specs/   # design docs (this file)
```

Each script has a `--selftest` mode (assert-based, no framework).

## 3. Project-side layout (conventional paths)

```
project/.claude/
  kb/
    decisions/       # why a choice was made, alternatives rejected
    vocabulary/      # terms the code encodes only implicitly
    guidance/        # what to do where no code exemplar exists
    traps/           # things that look right but are wrong here
  wf/
    config.json      # project extension points (section 7)
    runs/<run-id>/   # one dir per run, committed to git
      manifest.json  spec.md  research.md  plan.md  review.md  ...
```

`/wf:init` scaffolds this. The folder **is** the document type — no `type` frontmatter.

## 4. KB document format + retrieval

One fact-cluster per file, markdown with frontmatter:

```markdown
---
name: session-token-refresh
description: Why sessions refresh eagerly, and the trap in doing it lazily
triggers:
  paths: ["src/auth/**"]
  keywords: [session, token, refresh, login]
refs: ["src/auth/session.ts"]
---
Dense technical body. Size cap: 150 lines (enforced by kb_check.py).
May reference other docs by name. Never invented knowledge — gaps are flagged, not filled.
```

- **Retrieval** (`kb_retrieve.py`): input = task text + edited/target file paths. Matches
  `triggers.keywords` against the text and `triggers.paths` globs against the paths. Ranks by match
  count, returns top-N doc paths (default N=8) plus a coverage signal: `none` | `matched`.
  No model involved. Callable standalone or from any workflow.
- **Coverage `none`** on a non-trivial task triggers the Research phase and is recorded in the
  manifest (feeds the gap-mapping metric).
- **Staleness anchors**: `refs` lists paths (optionally `path#symbol`) the doc's claims depend on.
  `kb_check.py` flags docs whose refs no longer resolve. No date-based expiry.
- Nothing is auto-loaded. The resident-context budget report in `/wf:kb` covers non-KB
  always-loaded files (CLAUDE.md etc.), flagging oversize.

## 5. Workflows and phases

### `/wf:task <spec-file> [--user-verify]`

| # | Phase | Executor | Output |
|---|-------|----------|--------|
| 0 | Retrieve | script | KB doc paths + coverage → manifest |
| 1 | Research (conditional) | subagent | `research.md` — only on coverage `none` or spec-flagged novel work |
| 2 | Plan | subagent | `plan.md`: structure, file layout, contracts/interfaces, responsibilities, execution order, edge cases/error handling, + project `plan_topics` |
| 3 | Implement | subagent | code + tests per plan; minimalism rules in prompt |
| 4 | Review | subagent (clean context) | `review.md`: correctness vs plan/spec, KB traps, over-engineering |
| 5 | Verify | script first; subagent for project tooling | run `verify_commands` / project verify tools. With `--user-verify`: skip automation, set `waiting_user`, the user's answer is the verdict |
| 6 | Loop gate | orchestrator | criteria met → 7; not met → back to 3 with findings; loop count exhausted → save state, mark `skipped`, report |
| 7 | Writeback | subagent + `wf_gate.py` | gated KB updates, manifest close-out |

The retry loop is 3→4→5→6 only. Retrieval/research/planning do not rerun; if review finds the
*plan* is wrong, that escalates (save state, ask user) rather than loops.

### `/wf:epic <spec-file> [--user-verify]`

1. **Decompose** (subagent): subtask specs + dependency graph → epic run dir.
2. **Dispatch** (orchestrator): run each subtask through the task pipeline, **in parallel** where
   the graph allows (dispatch all subtasks whose dependencies are met as concurrent subagent runs).
   A blocked/failed/skipped subtask skips its dependents only; the rest continues.
3. **Integrate-verify** (subagent): cross-subtask verification.
4. **Writeback**.

Subtask runs nest under `runs/<epic-id>/subtasks/<n>/` with their own manifests; the epic manifest
holds the graph and per-subtask status.

### `/wf:simple <spec-file | free text> [--user-verify]`

Inline in the main session (small by definition): retrieve (script) → do → verify → writeback if
warranted. No plan phase, no subagents.

### `/wf:spec <free text>`

Free text → spec file: **the issue, the expected behaviour, the success criteria**. No "how".
Not a pipeline. Projects with an external spec source (e.g. Jira MCP) use that instead, per config.

### `/wf:resume <run-id>`

Reads the manifest, continues from the last incomplete phase. Serves crash recovery, `waiting_user`
continuation (the user's answer becomes the verification verdict / unblocks escalation), and
revisiting `skipped` runs.

## 6. Run manifest

`runs/<id>/manifest.json`, all writes through `wf_manifest.py` (append-style phase records; a crash
never loses history):

```json
{
  "id": "2026-08-07-auth-fix",
  "workflow": "task",
  "status": "running | done | skipped | waiting_user | escalated",
  "spec": "spec.md",
  "loop_limit": 3,
  "flags": { "user_verify": false },
  "kb": { "docs": ["kb/traps/..."], "coverage": "matched" },
  "phases": [
    { "phase": "implement", "attempt": 2, "status": "pass",
      "agent_tokens": 41200, "artifact": "…", "started": "…", "ended": "…" }
  ],
  "waiting": { "question": "…", "context": "…" },
  "escalations": [ { "phase": "…", "reason": "…" } ],
  "verification_source": "auto | user"
}
```

One artifact, four requirements: resumability, save-state-and-skip, user-verification wait, and
scripted metrics. Per-agent token counts come from Agent-tool results recorded by the orchestrator.

**Orchestrator discipline** (stated in every pipeline command): never read code or KB bodies;
dispatch subagents with file pointers; cap accepted returns (~300 tokens); write the manifest after
every phase transition.

## 7. Project extension points — `.claude/wf/config.json`

```json
{
  "spec_source": "manual | wf:spec | <description of MCP source>",
  "plan_topics": ["localization"],
  "phase_tools": { "research": ["framework-docs MCP"], "verify": ["unity MCP", "browser automation"] },
  "verify_commands": ["npm test"],
  "loop_limit": 3,
  "agent_token_budget": 100000
}
```

Precedence: project config wins over skeleton defaults. Not configurable (skeleton-level):
spec format, plan structure core, implement minimalism rules, review checklist core, manifest
format, KB frontmatter format, writeback gates.

## 8. Writeback

At run end the writeback subagent drafts KB additions/updates — only knowledge the code cannot
express, per the KB content rules. `wf_gate.py` mechanically rejects docs that: lack triggers or
refs, exceed the size cap, sit in an invalid folder, name-collide without updating the existing
doc, or exceed a keyword-overlap threshold with an existing doc (must merge instead). Passing docs
are written directly; the user reviews via git diff. Feasible from automated runs by construction.

## 9. Maintenance — `/wf:kb`

On demand (and schedulable): runs `kb_check.py` and applies fixes — staleness (dead refs), size-cap
violations, dedup candidates, resident-context budget report — and lists "often-used convention →
candidate script" opportunities for the user to approve. Autonomous edits are safe: the KB is
version-controlled.

## 10. Metrics — `/wf:metrics`

`wf_metrics.py` over all manifests; no model. Reports (per requirements): first-attempt pass rate,
loop-exhaustion (skip) rate, escalation rate, coverage-inadequate rate, research rate,
user-verification rate; tokens per run and per phase, retry spend vs first-attempt spend, cost of
completed vs skipped/escalated runs, cost per workflow kind, KB pull volume (doc count + size),
context-budget violations, wall-clock per run/phase.

Known limits (accepted): coverage is a heuristic signal (zero-match detection), not a judgment of
adequacy; token data depends on what Claude Code exposes to the orchestrator/transcripts.

## 11. Out of scope

- Programmatic (code-enforced) orchestration — the manifest format is orchestration-agnostic, so it
  can be layered on later if metrics show epics under-parallelizing.
- Semantic/embedding retrieval — trigger matching first; revisit only if metrics show mismatch.
- Standalone simplify pass, auto-classification of workflows, date-based staleness.
