---
description: Scaffold the project-side KB and workflow directories
---

# /wf:init

Create the following in the current project. Skip anything that exists — never
overwrite.

- Directories: `.claude/kb/decisions/`, `.claude/kb/domain/`,
  `.claude/kb/conventions/`, `.claude/kb/failure-modes/`, `.claude/wf/runs/`,
  `.claude/wf/specs/`.
- `.claude/wf/config.json`:

      {
        "spec_source": "manual",
        "kb_dir": ".claude/kb",
        "archive_dir": null,
        "wf2": {
          "gate": {
            "always": [],
            "build": null,
            "by_path": [],
            "tests": null,
            "teardown": [],
            "sweep": []
          },
          "test": { "build": null, "run": null }
        }
      }

  `spec_source` tells `/wf:spec` where its input comes from. `kb_dir` points the
  driver at the KB tree; change it to reuse an existing project knowledge base
  (folder names must still be ones `kb_check.py`'s `VALID_FOLDERS` recognizes).
  `archive_dir` (default null) moves a closed run's record out of
  `.claude/wf/runs/` into `<archive_dir>/<slug>/`; `/wf:metrics` must then be
  pointed at both directories.

  Everything the driver does in the project lives under `wf2`; `DEFAULTS` at the
  top of `scripts/wf2.py` lists every key with its default, and a project value
  wins key by key. The ones to fill first:
  - `gate.always` — cheap checks every gate runs first (lints, a database start).
  - `gate.build` — the build, run under the shared build lock.
  - `gate.by_path` — `{globs, commands}` rules that fire only when a changed path
    matches (a host boot for startup code).
  - `gate.tests` — the scoped test command; `{args}` receives `--changed <path>`
    for every changed file and `--class <C>` for the spec's `gate-extra:` classes.
    The runner decides what those select; the gate never runs the whole suite.
  - `gate.sweep` — the full regression sweep, run only by `wf2.py sweep`.
  - `test.build` / `test.run` — the build agent's inner loop (`wf2.py test`).
  - `agents` — model, effort and `advisor` per worker role. `"advisor": false` takes the
    advisor tool away from that role's sessions, and that is enforced; `true` leaves the
    user's setting in force, and how often such a role calls it is the model's choice. The
    defaults keep it for `plan`, `build`, `review` and `decompose` only. Flip rule for
    `build`: when `/wf:metrics --since <the batch's day>` shows more than one build session in
    five calling the advisor after its first edit, set `agents.build.advisor` to `false`. An advisor call
    in a role that has it off means the switch stopped working: check it against a live
    worker before trusting the setting again.
  - `epic.sizing` — `{areas, max_areas, max_seams}`: how wide one subtask of an epic may
    be. `areas` maps each kind of work the project tells apart to what it covers, e.g.
    `{"data": "entities and their mapping", "logic": "rules and services", "screen": "views
    and actions"}`. The decompose is told to keep a subtask within `max_areas` of them and
    `max_seams` `extend` lines in its `## Seams`, and names each subtask's areas in
    `graph.json`. A decompose that returns a wider subtask is asked once to split it; a
    split that does not finish, leaves a graph that cannot run or loses a criterion is
    undone. With no `areas` (the default) the seam count alone sizes a subtask. The areas
    are the decompose's own statement, so check them: `/wf:metrics` reports, per number of
    declared areas, the files the subtasks changed and the largest context of their builds.
  - `epic.spec_check` — `{min_epic_bytes, max_shared}`: an epic at least that large whose
    subtask specs carry, on average, more than `max_shared` of the epic on top of an even
    slice of it has its decompose asked to trim them. `<run>/decompose-check.json` holds
    what was measured (`shared_share`, and per subtask its bytes, areas and seams); set
    `max_shared` from what trimmed decomposes actually produce. A decompose gets one
    follow-up: when it needs a split, the trim rides in the same request.
  - `ticket` — tracker commands the driver runs at close.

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
      review. A doc without the key serves them all. A doc that constrains
      design choices (architecture, domain semantics, conventions,
      design-invalidating failure modes) must list plan; implementation-mechanics
      docs must not.

      Selection is by description: a selection agent reads the doc index
      (path :: phases :: description) and picks by relevance, so the
      description line carries the doc's fate. paths: globs mark the files
      the doc owns (always dir/** — a bare directory matches nothing) and
      flag it whenever a run touches them. keywords: are read-triggers and
      failure-time grep bait: put the distinctive identifiers and symptoms
      (type/member names, error codes, exception phrasings) there.
      broad: true (optional) — the doc's paths: globs match over 20% of recent
      commits, so they never fire by path; the doc stays listed and selectable
      by description. `kb_check.py --fix-broad` sets it.

Then sanity-run:
`python "${CLAUDE_PLUGIN_ROOT}/scripts/kb_retrieve.py" --kb-dir .claude/kb --task-text smoke`
(expect coverage `none` on a fresh KB).

Report what was created and suggest filling `wf2.gate.build` and `wf2.gate.tests`
first — without them the gate checks nothing.
