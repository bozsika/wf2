---
description: Scaffold the project-side KB and workflow directories
---

# /wf:init

Create the following in the current project. Skip anything that exists — never
overwrite.

- Directories: `.claude/kb/decisions/`, `.claude/kb/vocabulary/`,
  `.claude/kb/guidance/`, `.claude/kb/traps/`, `.claude/wf/runs/`,
  `.claude/wf/specs/`.
- `.claude/wf/config.json`:

      {
        "spec_source": "manual",
        "plan_topics": [],
        "phase_tools": { "research": [], "verify": [] },
        "verify_commands": [],
        "loop_limit": 3,
        "agent_token_budget": 100000
      }

- `.claude/kb/README.md` — copy verbatim:

      # Knowledge base

      One fact-cluster per file. The folder is the document type:
      decisions/ — why a choice was made, alternatives rejected
      vocabulary/ — terms the code encodes only implicitly
      guidance/ — what to do where no code exemplar exists
      traps/ — things that look right but are wrong here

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
      ---
      Dense technical body.

Then sanity-run:
`python "${CLAUDE_PLUGIN_ROOT}/scripts/kb_retrieve.py" --kb-dir .claude/kb --task-text smoke`
(expect coverage `none` on a fresh KB).

Report what was created and suggest filling `verify_commands` first — that is
what makes the verify phase real.
