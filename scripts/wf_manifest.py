#!/usr/bin/env python3
"""Run manifest CRUD. All manifest writes go through this script: atomic replace,
append-style phase records -- a crash never loses history. JSON on stdout for `read`."""
import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

MANIFEST = "manifest.json"


def wf_version():
    """This checkout's short sha, suffixed `-dirty` when it carries uncommitted edits.

    A phase executes whatever the plugin's working tree holds at dispatch time, not what
    was committed, so a run that does not stamp its own version cannot afterwards be told
    from one that ran different prompts -- and a mid-run edit leaves no trace at all."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def git(*args):
        return subprocess.run(("git",) + args, cwd=root, capture_output=True,
                              text=True, encoding="utf-8", timeout=15)

    try:
        head = git("rev-parse", "--short", "HEAD")
        if head.returncode != 0:
            return "unknown"
        return head.stdout.strip() + ("-dirty" if git("status", "--porcelain").stdout.strip() else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def norm(p):
    """Normalize backslashes to forward slashes in paths."""
    return p.replace("\\", "/") if p else p


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(run_dir):
    with open(os.path.join(run_dir, MANIFEST), encoding="utf-8") as f:
        return json.load(f)


def save(run_dir, m):
    fd, tmp = tempfile.mkstemp(dir=run_dir, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2)
    # Windows refuses the replace while any reader has the manifest open.
    for attempt in range(50):
        try:
            os.replace(tmp, os.path.join(run_dir, MANIFEST))
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.1)


def create_manifest(run_dir, id_, workflow, spec, loop_limit, user_verify):
    """Returns True when it took over an outgrown simple run (see below)."""
    path = os.path.join(run_dir, MANIFEST)
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        # An outgrown simple run (`skipped`, left for /wf:task) is taken over:
        # its phase history stays for metrics, and its tree baseline stays --
        # the simple lane reverted nothing, so re-snapshotting now would mark
        # its edits pre-dirty and the stage step would drop them.
        outgrown = (old.get("workflow") == "simple" and old.get("status") == "skipped"
                    and workflow == "task")
        # A phase-less `running` manifest is an aborted setup: /wf:resume cannot
        # advance it either, so reclaim it. Anything else with history refuses.
        if not outgrown and (old.get("phases") or old.get("status") != "running"):
            raise SystemExit("run exists: %s -- use /wf:resume or a new slug" % run_dir)
        if not outgrown:
            old = None
    os.makedirs(run_dir, exist_ok=True)
    save(run_dir, {
        "id": id_, "workflow": workflow, "status": "running", "spec": norm(spec),
        "loop_limit": loop_limit, "flags": {"user_verify": user_verify},
        "wf": wf_version(),
        "kb": old["kb"] if old else {"docs": [], "coverage": None, "bytes": 0},
        "phases": old["phases"] if old else [], "waiting": None, "escalations": [],
        "verification_source": None,
        **({"outgrown_from": "simple"} if old else {}),
    })
    return old is not None


def cmd_create(a):
    create_manifest(a.run_dir, a.id, a.workflow, a.spec, a.loop_limit, a.user_verify)


def slug_from_spec(text, today=None):
    """The `**Ticket:**` line's ids joined (shared prefix collapsed after the
    first, e.g. HER-262-263-265); only that line counts -- a `Covers subtickets
    HER-349...` body line must not widen the slug. No ticket line: date plus a
    short slug of the subject line."""
    for line in text.splitlines():
        m = re.match(r"\*\*Ticket:\*\*\s*(.+)", line.strip())
        if not m:
            continue
        ids = re.findall(r"\b([A-Za-z][A-Za-z0-9]*)-(\d+)\b", m.group(1))
        if ids:
            prefix = ids[0][0]
            parts = ["%s-%s" % ids[0]]
            parts += [n if p == prefix else "%s-%s" % (p, n) for p, n in ids[1:]]
            return "-".join(parts)
    subject = next((ln.strip().lstrip("#").strip()
                    for ln in text.splitlines() if ln.strip()), "")
    words = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")
    short = words[:40].rstrip("-") or "task"
    return "%s-%s" % (today or datetime.now().strftime("%Y-%m-%d"), short)


def cmd_setup(a):
    """Setup steps the orchestrator prompt used to spell out one by one: slug,
    run dir, spec copy, tree baseline, manifest -- one call, one JSON result."""
    if bool(a.spec) == bool(a.spec_text):
        raise SystemExit("setup needs exactly one of --spec / --spec-text")
    if a.spec:
        with open(a.spec, encoding="utf-8") as f:
            text = f.read()
    else:
        text = a.spec_text
    slug = (os.path.basename(os.path.normpath(a.run_dir)) if a.run_dir
            else slug_from_spec(text))
    run_dir = a.run_dir or os.path.join(a.runs_dir, slug)
    took_over = create_manifest(run_dir, a.id or slug, a.workflow, "spec.md",
                                a.loop_limit, a.user_verify)
    dst = os.path.join(run_dir, "spec.md")
    # Epic subtasks pass a spec decompose already wrote at the destination.
    if a.spec and os.path.abspath(a.spec) != os.path.abspath(dst):
        shutil.copyfile(a.spec, dst)
    elif a.spec_text:
        with open(dst, "w", encoding="utf-8") as f:
            f.write(text)
    if not took_over:
        from wf_tree import write_baseline
        write_baseline(run_dir)
    print(json.dumps({"run_dir": norm(run_dir), "id": a.id or slug}))


def remove_tree(path, tries=5, pause=0.4):
    """Delete a directory a straggler process may still hold a file in. Retries, then deletes what it
    can; returns the files left behind, empty when the directory is gone."""
    for i in range(tries):
        try:
            shutil.rmtree(path)
            return []
        except OSError:
            if i < tries - 1:
                time.sleep(pause)
    shutil.rmtree(path, ignore_errors=True)
    if not os.path.exists(path):
        return []
    return [norm(os.path.join(r, n)) for r, _d, names in os.walk(path) for n in names] or [norm(path)]


def cmd_archive(a):
    """Move the run's written record (*.md, findings-*.json + manifest.json at every
    depth) to <archive-dir>/<slug>/, then delete the rest -- probe output and logs are
    regenerable, except the --keep paths (relative to the run dir) copied along. Only a done run: skipped and waiting_user must stay where
    /wf:resume looks for them."""
    m = load(a.run_dir)
    if m["status"] != "done":
        raise SystemExit("only a done run is archived; status is %s" % m["status"])
    slug = os.path.basename(os.path.normpath(a.run_dir))
    dest, n = os.path.join(a.archive_dir, slug), 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(a.archive_dir, "%s-run%d" % (slug, n))
    for root, _dirs, files in os.walk(a.run_dir):
        for name in files:
            if name.endswith(".md") or name == MANIFEST or re.fullmatch(r"findings-\d+\.json", name):
                src = os.path.join(root, name)
                out = os.path.join(dest, os.path.relpath(src, a.run_dir))
                os.makedirs(os.path.dirname(out), exist_ok=True)
                shutil.move(src, out)
    for rel in a.keep:
        src = os.path.join(a.run_dir, rel)
        out = os.path.join(dest, rel)
        if os.path.isdir(src):
            shutil.copytree(src, out, dirs_exist_ok=True)
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(src, out)
    left = remove_tree(a.run_dir)
    print(json.dumps({"archived": norm(dest), "left": left}))


def cmd_phase_start(a):
    m = load(a.run_dir)
    rec = {"phase": a.phase, "attempt": a.attempt, "status": "running",
           "agent_tokens": None, "artifact": None, "started": now(), "ended": None}
    # Which agent (model/effort) ran the phase: without it, metrics cannot say
    # whether an expensive agent buys first-attempt passes.
    if a.agent:
        rec["agent"] = a.agent
    # Only a deviation is worth recording: the run-level version already answers the common
    # case, and stamping every phase with the same string buries the one that differs.
    version = wf_version()
    if version != m.get("wf"):
        rec["wf"] = version
    m["phases"].append(rec)
    save(a.run_dir, m)


def cmd_phase_end(a):
    m = load(a.run_dir)
    recs = [p for p in m["phases"] if p["phase"] == a.phase and p["attempt"] == a.attempt]
    if not recs:
        raise SystemExit("no phase-start for %s attempt %d" % (a.phase, a.attempt))
    rec = recs[-1]
    rec["status"] = a.status
    rec["ended"] = now()
    if a.agent_tokens is not None:
        rec["agent_tokens"] = a.agent_tokens
    if a.artifact:
        rec["artifact"] = norm(a.artifact)
    save(a.run_dir, m)


def cmd_set_tokens(a):
    """Backfill a phase's token figure after `phase-end`: the usage figure can arrive
    after the subagent's report, and the run must not wait on it. Targets the oldest
    ended record of that phase+attempt still missing one, so the segments of one
    attempt each get their own figure in dispatch order."""
    m = load(a.run_dir)
    recs = [p for p in m["phases"] if p["phase"] == a.phase and p["attempt"] == a.attempt
            and p.get("ended") and p.get("agent_tokens") is None]
    if not recs:
        raise SystemExit("no ended %s attempt %d record without tokens" % (a.phase, a.attempt))
    recs[0]["agent_tokens"] = a.agent_tokens
    save(a.run_dir, m)


def _disk_bytes(docs):
    total = 0
    for d in docs:
        try:
            total += os.path.getsize(d)
        except OSError:
            pass
    return total


def cmd_set_kb(a):
    m = load(a.run_dir)
    normalized_docs = [norm(d) for d in a.docs]
    if a.remove:
        gone = [d for d in m["kb"]["docs"] if d in normalized_docs]
        m["kb"]["docs"] = [d for d in m["kb"]["docs"] if d not in normalized_docs]
        m["kb"]["bytes"] = max(0, m["kb"]["bytes"] - _disk_bytes(gone))
    elif a.append:
        new = [d for d in normalized_docs if d not in m["kb"]["docs"]]
        m["kb"]["docs"] += new
        # Bytes from disk count only the actually-added docs; a caller-supplied
        # figure for a doc that deduped away would over-count the pull metric.
        m["kb"]["bytes"] += a.bytes if a.bytes is not None else _disk_bytes(new)
    else:
        m["kb"] = {"docs": normalized_docs, "coverage": None,
                   "bytes": a.bytes if a.bytes is not None else _disk_bytes(normalized_docs)}
    if a.coverage:
        m["kb"]["coverage"] = a.coverage
    save(a.run_dir, m)


def cmd_set_status(a):
    m = load(a.run_dir)
    m["status"] = a.status
    if a.status == "waiting_user":
        # kind disambiguates the wait for resume: `escalations` is append-only, so
        # a past escalation must not make a later verification wait look like one
        if not a.kind:
            raise SystemExit("waiting_user requires --kind escalation|verification")
        m["waiting"] = {"kind": a.kind,
                        "question": a.question or "", "context": a.context or ""}
    else:
        m["waiting"] = None
    save(a.run_dir, m)


def cmd_add_escalation(a):
    m = load(a.run_dir)
    m["escalations"].append({"phase": a.phase, "reason": a.reason})
    save(a.run_dir, m)


def cmd_set_verification(a):
    m = load(a.run_dir)
    m["verification_source"] = a.source
    # Content hash of the working tree at verify-pass time (wf_tree.py tree-hash).
    # The epic integrate-verify skip rule compares against it; storing it here is
    # what lets the comparison survive a crash or resume.
    if a.tree_hash:
        m["verification_tree_hash"] = a.tree_hash
    save(a.run_dir, m)


def cmd_init_subtasks(a):
    m = load(a.run_dir)
    with open(a.graph, encoding="utf-8") as f:
        graph = json.load(f)
    m["subtasks"] = [{"n": s["n"], "spec": norm(s["spec"]), "deps": s.get("deps", []),
                      "tier": s.get("tier", "task"), "status": "pending"}
                     for s in graph["subtasks"]]
    save(a.run_dir, m)


def cmd_set_subtask(a):
    m = load(a.run_dir)
    for s in m.get("subtasks", []):
        if s["n"] == a.n:
            s["status"] = a.status
            break
    else:
        raise SystemExit("no subtask %d" % a.n)
    save(a.run_dir, m)


def cmd_next_ready(a):
    """The epic dispatch rule, scripted: ready = pending whose deps are all done;
    dispatch the lowest n. Graph walking was model-side set arithmetic."""
    subs = load(a.run_dir).get("subtasks") or []
    done = {s["n"] for s in subs if s["status"] == "done"}
    ready = sorted(s["n"] for s in subs
                   if s["status"] == "pending" and all(d in done for d in s["deps"]))
    tier = next((s.get("tier", "task") for s in subs if ready and s["n"] == ready[0]), None)
    print(json.dumps({"next": ready[0] if ready else None, "tier": tier, "ready": ready,
                      "pending": sorted(s["n"] for s in subs if s["status"] == "pending")}))


def cmd_skip_cascade(a):
    """Skip subtask n and every transitive dependent that has not already run.
    Done subtasks are never touched; the skipped list is printed for the report."""
    m = load(a.run_dir)
    subs = m.get("subtasks") or []
    if not any(s["n"] == a.n for s in subs):
        raise SystemExit("no subtask %d" % a.n)
    skipped, frontier = [], {a.n}
    while frontier:
        n = frontier.pop()
        for s in subs:
            if s["n"] == n and s["status"] != "done":
                if s["status"] != "skipped":
                    s["status"] = "skipped"
                    skipped.append(n)
                frontier.update(d["n"] for d in subs
                                if n in d["deps"] and d["status"] not in ("done", "skipped"))
    save(a.run_dir, m)
    print(json.dumps({"skipped": sorted(skipped)}))


def cmd_read(a):
    m = load(a.run_dir)
    if a.field:
        try:
            for part in a.field.split("."):
                m = m[part]
        except (KeyError, TypeError):
            raise SystemExit("no such field: %s" % a.field)
    print(json.dumps(m, indent=2))


def selftest():
    with tempfile.TemporaryDirectory() as td:
        run = os.path.join(td, "r1")
        main(["create", "--run-dir", run, "--id", "r1", "--workflow", "task", "--spec", "spec.md"])
        m = load(run)
        assert m["status"] == "running" and m["loop_limit"] == 3 and m["flags"]["user_verify"] is False
        assert m["wf"], "the run must stamp the plugin version it ran"
        main(["phase-start", "--run-dir", run, "--phase", "implement", "--attempt", "1"])
        main(["phase-end", "--run-dir", run, "--phase", "implement", "--attempt", "1",
              "--status", "pass", "--agent-tokens", "41200", "--artifact", "diff"])
        m = load(run)
        assert m["phases"][0]["status"] == "pass" and m["phases"][0]["agent_tokens"] == 41200
        assert m["phases"][0]["started"] and m["phases"][0]["ended"]
        assert "wf" not in m["phases"][0], "a phase matching the run's version adds no noise"

        # Late usage figure: two segments of one attempt end tokenless, a third is running;
        # backfills land on the ended segments in dispatch order, never on the running one.
        lt = os.path.join(td, "late")
        main(["create", "--run-dir", lt, "--id", "late", "--workflow", "task", "--spec", "s.md"])
        for _ in range(2):
            main(["phase-start", "--run-dir", lt, "--phase", "implement", "--attempt", "1"])
            main(["phase-end", "--run-dir", lt, "--phase", "implement", "--attempt", "1",
                  "--status", "pass"])
        main(["phase-start", "--run-dir", lt, "--phase", "implement", "--attempt", "1"])
        main(["set-tokens", "--run-dir", lt, "--phase", "implement", "--agent-tokens", "11"])
        main(["set-tokens", "--run-dir", lt, "--phase", "implement", "--agent-tokens", "22"])
        assert [p["agent_tokens"] for p in load(lt)["phases"]] == [11, 22, None]
        try:
            main(["set-tokens", "--run-dir", lt, "--phase", "implement", "--agent-tokens", "33"])
            raise AssertionError("a running record must not take a backfill")
        except SystemExit:
            pass

        # A plugin edited mid-run: the phase that ran the changed prompts is the one stamped.
        global wf_version
        original_wf_version = wf_version
        wf_version = lambda: "deadbee-dirty"  # noqa: E731
        try:
            main(["phase-start", "--run-dir", run, "--phase", "review", "--attempt", "1"])
        finally:
            wf_version = original_wf_version
        assert load(run)["phases"][1]["wf"] == "deadbee-dirty", \
            "a phase running a different plugin version must record it"
        main(["set-kb", "--run-dir", run, "--docs", "kb/failure-modes/a.md",
              "--coverage", "matched", "--bytes", "900"])
        main(["set-kb", "--run-dir", run, "--docs", "kb/failure-modes/a.md", "kb/conventions/b.md",
              "--bytes", "500", "--append"])
        m = load(run)
        assert m["kb"]["docs"] == ["kb/failure-modes/a.md", "kb/conventions/b.md"]
        assert m["kb"]["bytes"] == 1400 and m["kb"]["coverage"] == "matched"
        # remove drops from the set; a doc not in the set is a no-op; bytes floor at 0
        main(["set-kb", "--run-dir", run, "--docs", "kb/conventions/b.md",
              "kb/never/was.md", "--remove"])
        m = load(run)
        assert m["kb"]["docs"] == ["kb/failure-modes/a.md"], m["kb"]["docs"]
        assert m["kb"]["coverage"] == "matched", "remove must not reset coverage"
        try:
            main(["set-status", "--run-dir", run, "--status", "waiting_user", "--question", "ok?"])
            assert False, "waiting_user without --kind must fail loud"
        except SystemExit as e:
            assert "requires --kind" in str(e)
        main(["set-status", "--run-dir", run, "--status", "waiting_user",
              "--question", "ok?", "--kind", "verification"])
        assert load(run)["waiting"] == {"kind": "verification", "question": "ok?", "context": ""}
        main(["set-status", "--run-dir", run, "--status", "done"])
        assert load(run)["waiting"] is None
        main(["add-escalation", "--run-dir", run, "--phase", "review", "--reason", "plan wrong"])
        assert load(run)["escalations"][0]["phase"] == "review"
        main(["set-verification", "--run-dir", run, "--source", "user"])
        assert load(run)["verification_source"] == "user"
        main(["set-verification", "--run-dir", run, "--source", "auto", "--tree-hash", "cafe12"])
        assert load(run)["verification_tree_hash"] == "cafe12"

        # phase-start --agent stamps the record; omitted, the key is absent.
        main(["phase-start", "--run-dir", run, "--phase", "verify", "--attempt", "1",
              "--agent", "wf-cheap"])
        assert load(run)["phases"][-1]["agent"] == "wf-cheap"
        assert "agent" not in load(run)["phases"][0]

        graph = os.path.join(td, "graph.json")
        with open(graph, "w", encoding="utf-8") as f:
            json.dump({"subtasks": [{"n": 1, "spec": "subtasks/1/spec.md", "deps": []}]}, f)
        main(["init-subtasks", "--run-dir", run, "--graph", graph])
        main(["set-subtask", "--run-dir", run, "--n", "1", "--status", "done"])
        assert load(run)["subtasks"][0]["status"] == "done"

        # next-ready / skip-cascade: the epic graph walk, scripted.
        # 1 done; 2 depends on 1 (ready); 3 depends on 2; 4 independent; 5 depends on 3.
        graph2 = os.path.join(td, "graph2.json")
        with open(graph2, "w", encoding="utf-8") as f:
            json.dump({"subtasks": [
                {"n": 1, "spec": "subtasks/1/spec.md", "deps": []},
                {"n": 2, "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"},
                {"n": 3, "spec": "subtasks/3/spec.md", "deps": [2]},
                {"n": 4, "spec": "subtasks/4/spec.md", "deps": []},
                {"n": 5, "spec": "subtasks/5/spec.md", "deps": [3]}]}, f)
        main(["init-subtasks", "--run-dir", run, "--graph", graph2])
        main(["set-subtask", "--run-dir", run, "--n", "1", "--status", "done"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["next-ready", "--run-dir", run])
        nr = json.loads(buf.getvalue())
        assert nr["next"] == 2 and nr["ready"] == [2, 4] and nr["tier"] == "simple", nr
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["skip-cascade", "--run-dir", run, "--n", "2"])
        assert json.loads(buf.getvalue())["skipped"] == [2, 3, 5], "transitive dependents skip"
        statuses = {s["n"]: s["status"] for s in load(run)["subtasks"]}
        assert statuses == {1: "done", 2: "skipped", 3: "skipped", 4: "pending", 5: "skipped"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["next-ready", "--run-dir", run])
        nr = json.loads(buf.getvalue())
        assert nr["next"] == 4 and nr["tier"] == "task", "tier defaults to task"
        try:
            main(["skip-cascade", "--run-dir", run, "--n", "99"])
            assert False, "skip-cascade must refuse an unknown n"
        except SystemExit as e:
            assert "no subtask" in str(e)

        # Test read --field with dotted path
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["read", "--run-dir", run, "--field", "kb.coverage"])
        output = buf.getvalue().strip()
        assert output == '"matched"', f"Expected '\"matched\"', got {output}"

        # Test SystemExit: phase-end without phase-start
        try:
            main(["phase-end", "--run-dir", run, "--phase", "nonexistent", "--attempt", "1",
                  "--status", "pass"])
            assert False, "phase-end should raise SystemExit for missing phase-start"
        except SystemExit as e:
            assert "no phase-start" in str(e)

        # Test SystemExit: set-subtask with unknown n
        try:
            main(["set-subtask", "--run-dir", run, "--n", "999", "--status", "done"])
            assert False, "set-subtask should raise SystemExit for unknown n"
        except SystemExit as e:
            assert "no subtask" in str(e)

        # Test SystemExit: read --field with a bad path gives a clean error, not a traceback
        try:
            main(["read", "--run-dir", run, "--field", "kb.nope"])
            assert False, "read --field should raise SystemExit for missing key"
        except SystemExit as e:
            assert "no such field" in str(e)
        try:
            main(["read", "--run-dir", run, "--field", "phases.0.phase.extra"])
            assert False, "read --field should raise SystemExit when a segment isn't a dict"
        except SystemExit as e:
            assert "no such field" in str(e)

        # Test SystemExit: create over an existing manifest must not clobber it
        before = load(run)
        try:
            main(["create", "--run-dir", run, "--id", "r1", "--workflow", "task", "--spec", "spec.md"])
            assert False, "create should raise SystemExit when a manifest already exists"
        except SystemExit as e:
            assert "run exists" in str(e)
        assert load(run) == before, "create must not have modified the existing manifest"
        assert load(run)["phases"], "existing phase history must survive a repeat create"

        # A phase-less running stub (aborted setup) is reclaimed by a repeat create;
        # any non-running status keeps refusing even with no phases.
        stub = os.path.join(td, "stub")
        main(["create", "--run-dir", stub, "--id", "s1", "--workflow", "task", "--spec", "a.md"])
        main(["create", "--run-dir", stub, "--id", "s2", "--workflow", "task", "--spec", "b.md"])
        assert load(stub)["id"] == "s2" and load(stub)["spec"] == "b.md", \
            "a phase-less running stub must be reclaimed"
        main(["set-status", "--run-dir", stub, "--status", "skipped"])
        try:
            main(["create", "--run-dir", stub, "--id", "s3", "--workflow", "task", "--spec", "c.md"])
            assert False, "a skipped run must refuse even with no phases"
        except SystemExit as e:
            assert "run exists" in str(e)

        # Test path normalization
        run2 = os.path.join(td, "r2")
        main(["create", "--run-dir", run2, "--id", "r2", "--workflow", "task",
              "--spec", "path\\to\\spec.md"])
        m2 = load(run2)
        assert m2["spec"] == "path/to/spec.md", f"Expected normalized path, got {m2['spec']}"

        main(["phase-start", "--run-dir", run2, "--phase", "implement", "--attempt", "1"])
        main(["phase-end", "--run-dir", run2, "--phase", "implement", "--attempt", "1",
              "--status", "pass", "--artifact", "output\\result.txt"])
        m2 = load(run2)
        assert m2["phases"][0]["artifact"] == "output/result.txt", \
            f"Expected normalized artifact path, got {m2['phases'][0]['artifact']}"

        main(["set-kb", "--run-dir", run2, "--docs", "kb\\doc1.md", "kb\\doc2.md", "--bytes", "500"])
        m2 = load(run2)
        assert m2["kb"]["docs"] == ["kb/doc1.md", "kb/doc2.md"], \
            f"Expected normalized docs, got {m2['kb']['docs']}"

        # set-kb without --bytes sums on-disk sizes -- and on append, only the
        # actually-added docs' sizes (a re-sent doc must not double-count).
        d1 = os.path.join(td, "d1.md")
        d2 = os.path.join(td, "d2.md")
        with open(d1, "w", encoding="utf-8") as f:
            f.write("x" * 10)
        with open(d2, "w", encoding="utf-8") as f:
            f.write("x" * 7)
        run3 = os.path.join(td, "r3")
        main(["create", "--run-dir", run3, "--id", "r3", "--workflow", "task", "--spec", "s"])
        main(["set-kb", "--run-dir", run3, "--docs", d1])
        assert load(run3)["kb"]["bytes"] == 10
        main(["set-kb", "--run-dir", run3, "--docs", d1, d2, "--append"])
        assert load(run3)["kb"]["bytes"] == 17, "re-sent d1 must not double-count"

        # slug derivation
        assert slug_from_spec("# T\n\n**Ticket:** HER-262, HER-263, ABC-9\n") == \
            "HER-262-263-ABC-9"
        assert slug_from_spec("**Ticket:** HER-111\n\nCovers subtickets HER-349, HER-350.\n") == \
            "HER-111", "a body line must not widen the slug"
        s = slug_from_spec("# Fix the Warehouse: Sync!\nbody", today="2026-01-02")
        assert s == "2026-01-02-fix-the-warehouse-sync", s

        # setup: one call = slug + run dir + spec copy + baseline + manifest.
        # Baseline shells out to git status, so give it a repo to stand in.
        cwd = os.getcwd()
        try:
            os.chdir(td)
            subprocess.run(["git", "init", "-q"], check=True)
            spec = os.path.join(td, "myspec.md")
            with open(spec, "w", encoding="utf-8") as f:
                f.write("# T\n\n**Ticket:** HER-500\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["setup", "--workflow", "task", "--spec", spec,
                      "--runs-dir", os.path.join(td, "runs")])
            out = json.loads(buf.getvalue())
            assert out["id"] == "HER-500" and out["run_dir"].endswith("/HER-500")
            rd = os.path.join(td, "runs", "HER-500")
            assert open(os.path.join(rd, "spec.md"), encoding="utf-8").read().startswith("# T")
            assert os.path.exists(os.path.join(rd, "pre-run-tree.txt"))
            assert load(rd)["workflow"] == "task" and load(rd)["spec"] == "spec.md"

            # Epic-subtask shape: pre-decided run dir and id, spec already at
            # the destination -- the same-file copy must be a silent no-op.
            sub_dir = os.path.join(td, "runs", "EP-1", "subtasks", "1")
            os.makedirs(sub_dir)
            with open(os.path.join(sub_dir, "spec.md"), "w", encoding="utf-8") as f:
                f.write("sub spec")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["setup", "--workflow", "task", "--run-dir", sub_dir,
                      "--id", "EP-1-s1", "--spec", os.path.join(sub_dir, "spec.md")])
            assert load(sub_dir)["id"] == "EP-1-s1"
            assert open(os.path.join(sub_dir, "spec.md"), encoding="utf-8").read() == "sub spec"

            # --spec-text writes the spec itself.
            with contextlib.redirect_stdout(io.StringIO()):
                main(["setup", "--workflow", "simple", "--spec-text", "tiny fix",
                      "--runs-dir", os.path.join(td, "runs")])
            # A repeat setup reclaims the phase-less stub silently; once the run
            # has any phase history it fails loud.
            with contextlib.redirect_stdout(io.StringIO()):
                main(["setup", "--workflow", "task", "--spec", spec,
                      "--runs-dir", os.path.join(td, "runs")])
            main(["phase-start", "--run-dir", rd, "--phase", "plan", "--attempt", "1"])
            try:
                main(["setup", "--workflow", "task", "--spec", spec,
                      "--runs-dir", os.path.join(td, "runs")])
                assert False, "repeat setup over a run with history must fail"
            except SystemExit as e:
                assert "run exists" in str(e)
            try:
                main(["setup", "--workflow", "task"])
                assert False
            except SystemExit as e:
                assert "exactly one" in str(e)

            # An outgrown simple run is taken over by /wf:task: history and the
            # original tree baseline survive, the workflow flips.
            spec2 = os.path.join(td, "spec2.md")
            with open(spec2, "w", encoding="utf-8") as f:
                f.write("# T2\n\n**Ticket:** HER-501\n")
            rd2 = os.path.join(td, "runs", "HER-501")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["setup", "--workflow", "simple", "--spec", spec2,
                      "--runs-dir", os.path.join(td, "runs")])
            main(["phase-start", "--run-dir", rd2, "--phase", "do", "--attempt", "1"])
            main(["phase-end", "--run-dir", rd2, "--phase", "do", "--attempt", "1",
                  "--status", "fail"])
            main(["set-status", "--run-dir", rd2, "--status", "skipped"])
            with open(os.path.join(rd2, "pre-run-tree.txt"), "w", encoding="utf-8") as f:
                f.write("MARKER\n")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["setup", "--workflow", "task", "--spec", spec2,
                      "--runs-dir", os.path.join(td, "runs")])
            m2 = load(rd2)
            assert m2["workflow"] == "task" and m2["status"] == "running"
            assert m2["outgrown_from"] == "simple" and m2["phases"][0]["phase"] == "do"
            assert open(os.path.join(rd2, "pre-run-tree.txt"), encoding="utf-8").read() == "MARKER\n"

            # archive: record files move (nested included), the rest is deleted,
            # a second archive of the same slug suffixes, non-done refuses.
            arch = os.path.join(td, "arch")
            try:
                main(["archive", "--run-dir", rd, "--archive-dir", arch])
                assert False, "archiving a running run must refuse"
            except SystemExit as e:
                assert "only a done" in str(e)
            os.makedirs(os.path.join(rd, "sub"))
            with open(os.path.join(rd, "sub", "notes.md"), "w", encoding="utf-8") as f:
                f.write("n")
            with open(os.path.join(rd, "probe.log"), "w", encoding="utf-8") as f:
                f.write("junk")
            main(["set-status", "--run-dir", rd, "--status", "done"])
            with contextlib.redirect_stdout(io.StringIO()):
                main(["archive", "--run-dir", rd, "--archive-dir", arch])
            dest = os.path.join(arch, "HER-500")
            assert os.path.exists(os.path.join(dest, "manifest.json"))
            assert os.path.exists(os.path.join(dest, "sub", "notes.md"))
            assert not os.path.exists(os.path.join(dest, "probe.log"))
            assert not os.path.exists(rd), "the run dir is gone after archive"
            # rework of the same slug lands beside it, never over it
            os.makedirs(rd)
            with open(os.path.join(rd, "spec.md"), "w", encoding="utf-8") as f:
                f.write("s")
            main(["create", "--run-dir", rd, "--id", "HER-500", "--workflow", "task",
                  "--spec", "spec.md"])
            main(["set-status", "--run-dir", rd, "--status", "done"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["archive", "--run-dir", rd, "--archive-dir", arch])
            assert json.loads(buf.getvalue())["archived"].endswith("HER-500-run2")
            # --keep carries named files and dirs along
            os.makedirs(os.path.join(rd, "drive3"))
            with open(os.path.join(rd, "drive3", "a.png"), "w", encoding="utf-8") as f:
                f.write("p")
            main(["create", "--run-dir", rd, "--id", "HER-500", "--workflow", "task",
                  "--spec", "spec.md"])
            main(["set-status", "--run-dir", rd, "--status", "done"])
            with contextlib.redirect_stdout(io.StringIO()):
                main(["archive", "--run-dir", rd, "--archive-dir", arch, "--keep", "drive3", "gone"])
            assert os.path.exists(os.path.join(arch, "HER-500-run3", "drive3", "a.png"))
        finally:
            os.chdir(cwd)
    print("wf_manifest selftest OK")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--selftest"]:
        selftest()
        return
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, func, *specs):
        p = sub.add_parser(name)
        p.add_argument("--run-dir", required=True)
        for flag, kw in specs:
            p.add_argument(flag, **kw)
        p.set_defaults(func=func)

    add("create", cmd_create,
        ("--id", {"required": True}),
        ("--workflow", {"required": True, "choices": ["task", "epic", "simple"]}),
        ("--spec", {"required": True}),
        ("--loop-limit", {"type": int, "default": 3}),
        ("--user-verify", {"action": "store_true"}))
    add("phase-start", cmd_phase_start,
        ("--phase", {"required": True}), ("--attempt", {"type": int, "default": 1}),
        ("--agent", {"help": "the phase_agents agent this phase is dispatched with"}))
    add("phase-end", cmd_phase_end,
        ("--phase", {"required": True}), ("--attempt", {"type": int, "default": 1}),
        ("--status", {"required": True, "choices": ["pass", "fail"]}),
        ("--agent-tokens", {"type": int}), ("--artifact", {}))
    add("set-tokens", cmd_set_tokens,
        ("--phase", {"required": True}), ("--attempt", {"type": int, "default": 1}),
        ("--agent-tokens", {"type": int, "required": True}))
    add("set-kb", cmd_set_kb,
        ("--docs", {"nargs": "*", "default": []}),
        ("--coverage", {"choices": ["none", "matched"]}),
        ("--bytes", {"type": int, "help": "omit to sum the docs' on-disk sizes"}),
        ("--append", {"action": "store_true"}),
        ("--remove", {"action": "store_true",
                      "help": "drop the named docs from the selected set"}))
    p = sub.add_parser("setup")
    p.add_argument("--run-dir", help="override the derived .claude/wf/runs/<slug> (epic subtasks)")
    p.add_argument("--runs-dir", default=".claude/wf/runs")
    p.add_argument("--spec")
    p.add_argument("--spec-text")
    p.add_argument("--id", help="override the slug-derived run id (epic subtasks)")
    p.add_argument("--workflow", required=True, choices=["task", "epic", "simple"])
    p.add_argument("--loop-limit", type=int, default=3)
    p.add_argument("--user-verify", action="store_true")
    p.set_defaults(func=cmd_setup)
    add("archive", cmd_archive, ("--archive-dir", {"required": True}),
        ("--keep", {"nargs": "*", "default": [], "help": "run-dir-relative files or dirs to keep as well"}))
    add("set-status", cmd_set_status,
        ("--status", {"required": True, "choices": ["running", "done", "skipped", "waiting_user", "capped"]}),
        ("--question", {}), ("--context", {}),
        ("--kind", {"choices": ["escalation", "verification"]}))
    add("add-escalation", cmd_add_escalation,
        ("--phase", {"required": True}), ("--reason", {"required": True}))
    add("set-verification", cmd_set_verification,
        ("--source", {"required": True, "choices": ["auto", "user"]}),
        ("--tree-hash", {"help": "wf_tree.py tree-hash at verify-pass time (epic skip rule)"}))
    add("init-subtasks", cmd_init_subtasks, ("--graph", {"required": True}))
    add("set-subtask", cmd_set_subtask,
        ("--n", {"type": int, "required": True}),
        ("--status", {"required": True, "choices": ["pending", "running", "done", "skipped"]}))
    add("next-ready", cmd_next_ready)
    add("skip-cascade", cmd_skip_cascade, ("--n", {"type": int, "required": True}))
    add("read", cmd_read, ("--field", {}))

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
