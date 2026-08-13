#!/usr/bin/env python3
"""Run manifest CRUD. All manifest writes go through this script: atomic replace,
append-style phase records -- a crash never loses history. JSON on stdout for `read`."""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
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
                              text=True, timeout=15)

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
    os.replace(tmp, os.path.join(run_dir, MANIFEST))


def cmd_create(a):
    if os.path.exists(os.path.join(a.run_dir, MANIFEST)):
        raise SystemExit("run exists: %s -- use /wf:resume or a new slug" % a.run_dir)
    os.makedirs(a.run_dir, exist_ok=True)
    save(a.run_dir, {
        "id": a.id, "workflow": a.workflow, "status": "running", "spec": norm(a.spec),
        "loop_limit": a.loop_limit, "flags": {"user_verify": a.user_verify},
        "wf": wf_version(),
        "kb": {"docs": [], "coverage": None, "bytes": 0},
        "phases": [], "waiting": None, "escalations": [], "verification_source": None,
    })


def cmd_phase_start(a):
    m = load(a.run_dir)
    rec = {"phase": a.phase, "attempt": a.attempt, "status": "running",
           "agent_tokens": None, "artifact": None, "started": now(), "ended": None}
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


def cmd_set_kb(a):
    m = load(a.run_dir)
    normalized_docs = [norm(d) for d in a.docs]
    if a.append:
        m["kb"]["docs"] += [d for d in normalized_docs if d not in m["kb"]["docs"]]
        m["kb"]["bytes"] += a.bytes
    else:
        m["kb"] = {"docs": normalized_docs, "coverage": None, "bytes": a.bytes}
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
    save(a.run_dir, m)


def cmd_init_subtasks(a):
    m = load(a.run_dir)
    with open(a.graph, encoding="utf-8") as f:
        graph = json.load(f)
    m["subtasks"] = [{"n": s["n"], "spec": norm(s["spec"]), "deps": s.get("deps", []),
                      "status": "pending"} for s in graph["subtasks"]]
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
        graph = os.path.join(td, "graph.json")
        with open(graph, "w", encoding="utf-8") as f:
            json.dump({"subtasks": [{"n": 1, "spec": "subtasks/1/spec.md", "deps": []}]}, f)
        main(["init-subtasks", "--run-dir", run, "--graph", graph])
        main(["set-subtask", "--run-dir", run, "--n", "1", "--status", "done"])
        assert load(run)["subtasks"][0]["status"] == "done"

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
        ("--phase", {"required": True}), ("--attempt", {"type": int, "default": 1}))
    add("phase-end", cmd_phase_end,
        ("--phase", {"required": True}), ("--attempt", {"type": int, "default": 1}),
        ("--status", {"required": True, "choices": ["pass", "fail"]}),
        ("--agent-tokens", {"type": int}), ("--artifact", {}))
    add("set-kb", cmd_set_kb,
        ("--docs", {"nargs": "*", "default": []}),
        ("--coverage", {"choices": ["none", "matched"]}),
        ("--bytes", {"type": int, "default": 0}),
        ("--append", {"action": "store_true"}))
    add("set-status", cmd_set_status,
        ("--status", {"required": True, "choices": ["running", "done", "skipped", "waiting_user"]}),
        ("--question", {}), ("--context", {}),
        ("--kind", {"choices": ["escalation", "verification"]}))
    add("add-escalation", cmd_add_escalation,
        ("--phase", {"required": True}), ("--reason", {"required": True}))
    add("set-verification", cmd_set_verification,
        ("--source", {"required": True, "choices": ["auto", "user"]}))
    add("init-subtasks", cmd_init_subtasks, ("--graph", {"required": True}))
    add("set-subtask", cmd_set_subtask,
        ("--n", {"type": int, "required": True}),
        ("--status", {"required": True, "choices": ["pending", "running", "done", "skipped"]}))
    add("read", cmd_read, ("--field", {}))

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
