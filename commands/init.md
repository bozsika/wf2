---
description: Scaffold the project-side KB and workflow directories
---

# /wf:init

Create the following in the current project. Skip anything that exists — never
overwrite.

- Directories: `.claude/kb/decisions/`, `.claude/kb/domain/`,
  `.claude/kb/conventions/`, `.claude/kb/failure-modes/`, `.claude/wf/runs/`,
  `.claude/wf/specs/`, `.claude/agents/`.
- `.claude/wf/config.json`:

      {
        "spec_source": "manual",
        "on_end": [],
        "kb_dir": ".claude/kb",
        "plan_topics": [],
        "phase_tools": { "research": [], "plan": [], "implement": [], "review": [], "verify": [] },
        "phase_agents": {
          "research": "wf-phase",
          "decompose": "wf-deep",
          "plan": "wf-deep",
          "implement": "wf-phase",
          "review": "wf-deep",
          "integrate-verify": "wf-phase",
          "writeback": "wf-cheap"
        },
        "verify_commands": [],
        "verify_quick_commands": [],
        "verify_final_commands": [],
        "verify_teardown": [],
        "auto_commit": false,
        "no_stops": false,
        "archive_dir": null,
        "loop_limit": 3
      }

  `kb_dir` points commands at the KB tree; change it to reuse an existing
  project knowledge base instead of `.claude/kb` (folder names must still be
  ones `kb_check.py`'s `VALID_FOLDERS` recognizes). `phase_tools.review` may
  name a project review checklist doc the review phase must apply;
  `phase_tools.plan` names project facilities for locating code (a symbol or
  caption locator, a language server) the plan phase uses before grep.
  `on_end` (default `[]`, nothing runs) is a list of prose instructions one
  subagent carries out once a run is written back, against the finished run's
  artifacts — writing the outcome back to whatever tracker `spec_source` names,
  notifying a channel, appending a changelog. Each entry names its own tool and
  its own "do nothing when" condition; the workflow system knows no tracker and
  no service, so this is where a project's ones live, and a non-empty list is
  the standing authorization to act on them unattended. Hooks report on the run;
  they never change the repo (that is what the phases before them are for), and
  a hook that fails is reported, not retried — its run has already shipped.
  `verify_commands` is the sweep (`wf_verify.py`) the implement phase runs as
  its exit gate and epic integrate-verify re-runs across subtasks;
  `phase_tools.verify` names tools for integrate-verify only.
  `verify_quick_commands` (`wf_verify.py --stage quick`) is what a comment-only
  edit still has to pass — typically encoding checks plus the build, never the
  test suite; the review phase runs it instead of the full sweep when
  `wf_tree.py delta` proves its inline fixes changed no code line. Leave it empty
  and comment-only edits get the full sweep. `verify_final_commands`
  (`--stage final`) are the once-per-run checks — a host boot — that the
  orchestrator runs after review passes, so the implement loop never pays for
  them per attempt. `verify_teardown` entries run after every sweep and stage,
  pass or fail, exit codes ignored — put host/process cleanup here so teardown
  is a script guarantee rather than agent discipline.
  `wave_mode_skip` (optional, default absent) lists stage entries, matched as exact
  strings, that every stage drops when the session runs with env `WF_WAVE_MODE=1` —
  for multi-worker batches whose wave-end gate runs them once instead; the verdict
  lists them under `wave_mode_skipped`. Unset env, any other value: nothing changes.
  `auto_commit` true makes runs commit their own changes (per subtask on
  epics); false leaves everything for the user to review and commit.
  `no_stops` true makes escalations (except security findings) self-decided
  and logged for post-hoc review instead of waiting for the user — for
  unattended runs; the report surfaces every auto-decision.
  `archive_dir` (default null) moves a **done** run's written record out of
  `.claude/wf/runs/` into `<archive_dir>/<slug>/`, keeping the active tree to
  in-flight work only; unfinished runs stay put so `/wf:resume` still finds
  them. Set it and `/wf:metrics` must be pointed at both directories — it reads
  manifests, and an archived run's manifest is the one that says `done`.

- Three agent files in `.claude/agents/` — frontmatter is where a phase's model
  and effort live; all three share the same body:

      ---
      name: wf-phase
      description: Runs one workflow-system pipeline phase. Dispatched by /wf:* commands, not for direct invocation.
      model: sonnet
      effort: high
      ---
      Read and follow the phase skill file named in your prompt, exactly. Return at
      most ~300 tokens; the artifacts you write carry the detail.

      A foreground Bash call past its timeout is moved to the background by the
      harness, and a background task dies when your turn ends — no notification
      can reach you. Never `run_in_background`; a command that may outlast one
      call (the sweep) is started detached (`wf_verify.py --detach`) and polled
      with bounded foreground `--wait` calls until it reports a verdict.

  `wf-deep.md`: same, with `name: wf-deep`, `model: opus`, `effort: high` — for
  the phases where an error is expensive (a wrong plan escalates; a missed bug
  in review costs a full implement retry). `wf-cheap.md`: same, with
  `name: wf-cheap`, `model: haiku`, `effort: low` — for mechanical phases.

  To tune a phase, edit an agent's `model`/`effort` or add another agent file and
  point the phase at it in `phase_agents`. A phase with no entry runs on the
  default subagent instead. Fable is deliberately not in the default map (2×
  opus pricing) — add an opt-in agent for a genuinely hard epic's plan/decompose
  if ever needed.

- `.claude/kb/README.md` — copy verbatim:

      # Knowledge base

      One fact-cluster per file. The folder is the document type:
      decisions/ — why a choice was made, alternatives rejected
      domain/ — terms and concepts the code encodes only implicitly
      conventions/ — what to do where no code exemplar exists
      failure-modes/ — things that look right but are wrong here

      Only knowledge the code cannot express. Structure and current behaviour
      are read from code, never stored here. Never invent knowledge to fill a
      gap — flag the gap. Body cap: 150 lines. Docs may reference each other
      by name.

      Format (inline [a, b] lists only):

      ---
      name: session-token-refresh
      description: Why sessions refresh eagerly, and the trap in doing it lazily
      triggers:
        paths: ["src/auth/**"]
        keywords: [session, token, refresh, login]
      refs: ["src/auth/session.ts"]
      phases: [implement, review]
      ---
      Dense technical body.

      phases: (optional) names the phases the doc serves — plan, implement,
      review. A doc without the key serves them all. `plan` gates spec-time
      selection: a doc that constrains design choices (architecture, domain
      semantics, conventions, design-invalidating failure modes) must list
      it or the plan phase never sees the doc; implementation-mechanics
      docs must not, so spec-time selection stays lean — they enter via the
      post-plan rerun. implement/review docs ride those phases' doc lists.

      Selection is by description: a selection agent reads the doc index
      (path :: phases :: description) and picks by relevance, so the
      description line carries the doc's fate. paths: globs mark the files
      the doc owns (always dir/** — a bare directory matches nothing) and
      flag it whenever a run touches them. keywords: are read-triggers —
      implement/review load a doc's body when a keyword matches what they
      see — and failure-time grep bait: put the distinctive identifiers and
      symptoms (type/member names, error codes, exception phrasings) there.
      broad: true (optional) — the doc's paths: globs match over 20% of recent
      commits, so they never fire by path; the doc stays listed and selectable
      by description. `kb_check.py --fix-broad` sets it.

Then sanity-run:
`python "${CLAUDE_PLUGIN_ROOT}/scripts/kb_retrieve.py" --kb-dir .claude/kb --task-text smoke`
(expect coverage `none` on a fresh KB).

Report what was created and suggest filling `verify_commands` first — that is
what makes the implement phase's exit sweep real. Mention the phase→agent split
(deep opus/high for decompose/plan/review, sonnet/high default, haiku/low for
writeback) and that per-phase model and effort live in the agent files, not in
config.json.
