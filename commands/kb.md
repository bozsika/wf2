---
description: KB maintenance — detect and fix staleness, size, duplication; resident budget report
---

# /wf:kb

The KB is version-controlled — edit autonomously; the user reviews via git diff.
Runs on demand; it is also safe to schedule periodically (no standing process).

1. `KB` = `kb_dir` from `.claude/wf/config.json` if it exists, else `.claude/kb`. Run
   `python "${CLAUDE_PLUGIN_ROOT}/scripts/kb_check.py" --kb-dir "$KB" --repo-root .`
   (add `--resident` for project-specific always-loaded files beyond the defaults).
2. Apply fixes per finding:
   - **no frontmatter**: the file is not a KB doc — add frontmatter derived from
     the body if the body holds real knowledge, otherwise move or delete the
     file. Never invent triggers or refs.
   - **stale ref**: open the doc; repoint the ref if the target moved; delete the
     claim the dead ref anchored; if the knowledge itself is now wrong, rewrite or
     delete the doc.
   - **body exceeds cap**: tighten — dense, no filler. Split only if there are
     genuinely two fact-clusters.
   - **missing triggers/refs**: derive them from the body. If impossible, the doc
     has no anchored claim — flag it to the user rather than invent.
   - **invalid folder**: move the doc to the right folder.
   - **missing/unparseable/stale `verified:` date**: spot-check the doc's core
     claims against the code (its refs are the anchor). Claims hold → restamp
     `verified:` to today. Claims drifted → rewrite or delete, then stamp. Never
     restamp without checking.
   - **dedup candidates**: read both; merge into one doc, delete the other.
3. **Resident budget**: report each resident file's size. For oversize ones,
   propose specific cuts — content that belongs in the KB (retrieved on demand)
   is the usual offender; offer to move it.
4. **Convention → script candidates**: scan `conventions/` for conventions that are
   mechanical multi-step procedures (fixed commands, fixed transformations). List
   each with a one-line script sketch **for the user to approve** — do not create
   scripts unapproved.
5. Rerun `kb_check.py`; report before/after problem counts and the `git status`
   of KB edits.
