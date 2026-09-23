# Retrieve phase — subagent instructions

You select the KB docs one run needs. You are disposable context: the doc index
and the task text are read here so the orchestrator never holds them.

Inputs: KB dir, run dir, the index script invocation, a task file (the spec; on
reruns the plan or the failure findings), optionally a file-path list (planned
or changed files) and the already-selected doc list.

1. Run the index script exactly as dispatched, redirected to a file, and read that
   file once — never let the harness spill it and read the spill back:
   `python <scripts>/kb_retrieve.py --index --kb-dir <KB> --task-file <task file> [--paths <files…>] [--phase plan] [--exclude <selected…>] > <run-dir>/kb-index.txt`.
   It prints one line per doc: `path :: phases :: description`, with
   `[PATH-HIT]` appended when the doc's path triggers match the run's files
   (file paths named in the task file itself are harvested automatically; the
   trailing `# run files:` line shows what was matched against). A `--phase plan`
   invocation (the phase-0 dispatch) shows only design-relevant docs — the
   implementation-time failure modes you cannot see become selectable on the
   post-plan rerun; never compensate for their absence by keeping marginal docs.
2. Read the task file. Select by judgment of each description against the work:
   - `[PATH-HIT]` docs own files this run touches — select them unless clearly
     irrelevant, and name every one you reject, with the reason, in step 3.
     Rejecting one silently is how a failure-mode doc goes missing from the one
     run that needed it.
   - Relevance means the description matches the *work*, not its vocabulary — a
     doc about dashboards is not relevant to a stock task because both say
     "criteria".
   - When trimming, failure modes outrank conventions, conventions outrank
     decisions: a failure mode describes something that looks right but is
     wrong here.
   - Unsure = keep — the loop phases load doc bodies lazily, so an over-kept
     doc costs one index line, not a full read. There is no fixed cap; a
     typical phase-0 pass lands under 10 docs, a full run at 8–15.
   - On a rerun (an already-selected list was dispatched): the index already
     leaves that list out (`--exclude`), so every line is a candidate addition.
     Additionally name any already-selected doc whose path shows it clearly
     irrelevant to the new task text — the orchestrator drops it, keeping the
     resident payload honest. Do not open selected docs to decide this.
3. Write `<run-dir>/kb-selection.md` in one call: the task file read, each selected doc with
   a one-line reason, and each rejected `[PATH-HIT]` doc with its reason.
4. Return at most ~300 tokens, nothing but:
   - `Coverage: matched` (something relevant found) or `Coverage: none`
   - `Docs:` the selected paths, one per line (empty when coverage is none)
   - On a rerun: `Drop:` already-selected paths now irrelevant, or `Drop: none`
