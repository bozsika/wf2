#!/usr/bin/env python3
"""Real token traffic per workflow phase, read from subagent transcripts.

The manifest's `agent_tokens` is the phase subagent's PEAK CONTEXT (the largest
single request) — it says nothing about traffic, which is calls x context. This
script reads the transcripts Claude Code keeps under ~/.claude/projects/ and
reports, per phase dispatch: API calls, output tokens, cache write/read volume,
and peak context. Cost lives almost entirely in cache reads, and those scale
with call count, so a 150k-context phase making 250 calls outweighs a
300k-context phase making 60. JSON on stdout."""
import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime

PHASE_RE = re.compile(r"prompts[/\\]([\w-]+)-phase\.md")
RUN_RE = re.compile(r"wf[/\\]+runs[/\\]+([\w.-]+(?:[/\\]+subtasks[/\\]+\d+)?)")
# An unbackticked run dir at the end of a sentence swallows the full stop, splitting
# one run's dispatches into a phantom `HER-377.` bucket that joins to no manifest.
RUN_TRAIL_RE = re.compile(r"[.,;:]+$")
ATTEMPT_RE = re.compile(r"Attempt:\s*(\d+)")

# A transcript gap longer than this is machine-off / session-suspend time, not
# work: the longest legal single event is a foreground command at the maximum
# Bash timeout (600s), so a longer gap cannot be work.
# ponytail: fixed cap; make it a flag if a longer legitimate event appears
IDLE_CAP_S = 600


def _ts(row):
    """The transcript row's timestamp as a datetime, or None."""
    t = row.get("timestamp")
    if not t:
        return None
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None


def first_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return ""


HEAD_SCAN_LINES = 10


CTX_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")
# A shell command that writes a file: an in-place sed, a heredoc (into an interpreter or a
# `cat >`), a PowerShell content cmdlet, an applied patch. A bare redirect is left out: it is
# far more often a log than an edit, and one false match dates the first edit at call 3.
SHELL_EDIT = re.compile(r"\bsed\s(?:[^|;&]*\s)?-[a-zA-Z]*i\b|<<-?\s*['\"]?\w|\b(?:Set|Add)-Content\b"
                        r"|\bOut-File\b|\bgit\s+apply\b")
SESSION_KEYS = ("first_edit_call", "first_edit_ctx", "advisor_calls", "advisor_after_edit", "read_ctx", "ref_read_ctx")
READ_TOOLS = ("Read", "Grep", "Glob")
# The driver's own test command: a shell call that is neither a read nor an edit.
SHELL_TEST = re.compile(r"wf2\.py[\"']?\s+test\b")
PATH_RE = re.compile(r"[\w.\-]*(?:[/\\][\w.\-]+)+\.\w{1,8}\b")
DOC_RE = re.compile(r"\.md$|wf/+runs/")


def request_ctx(u):
    """Context size of one API request. A server-tool (advisor) request sums its iterations;
    the context is the largest single one."""
    return max(sum(it.get(k, 0) for k in CTX_KEYS) for it in (u.get("iterations") or [u]))


def fold_usage(rec, reqs):
    """Sum one usage per API request into rec."""
    for u in reqs.values():
        rec["api_calls"] += 1
        rec["output"] += u.get("output_tokens", 0)
        rec["cache_write"] += u.get("cache_creation_input_tokens", 0)
        rec["cache_read"] += u.get("cache_read_input_tokens", 0)
        rec["peak_ctx"] = max(rec["peak_ctx"], request_ctx(u))


def is_edit(block):
    """Whether a tool_use block writes a file: an edit tool, or a shell command that does."""
    if block.get("name") in EDIT_TOOLS:
        return True
    cmd = (block.get("input") or {}).get("command")
    return block.get("name") in SHELL_TOOLS and isinstance(cmd, str) and bool(SHELL_EDIT.search(cmd))


def block_paths(block):
    """The file paths a tool_use block names, forward-slashed."""
    inp = block.get("input") or {}
    text = " ".join(str(inp.get(k) or "") for k in ("file_path", "path", "command"))
    found = [m.group(0).replace("\\", "/") for m in PATH_RE.finditer(text)]
    whole = str(inp.get("file_path") or "").replace("\\", "/")
    return set(found + ([whole] if whole else []))


def same_file(a, b):
    """Whether two spellings name one file: equal, or one the tail of the other at a path boundary."""
    a, b = a.lstrip("./"), b.lstrip("./")
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def read_split(order, ctx, blocks):
    """(read_ctx, ref_read_ctx): the context that calls which only read added, and the part of it
    spent on neither the run's documents (a `.md`, the run dir) nor a file the session edits:
    code read for reference, and searches. Each call's growth, to the next call's context, is
    shared evenly among the files it names. Approximate: a shell command is a read unless it
    edits or runs the tests, and its paths are whatever in it looks like one."""
    edited = set()
    for key in order:
        for b in blocks.get(key, []):
            if is_edit(b):
                edited |= block_paths(b)
    total = ref = 0.0
    for i, key in enumerate(order[:-1]):
        bs = blocks.get(key, [])
        if not bs or not all(b.get("name") in READ_TOOLS or (
                b.get("name") in SHELL_TOOLS and not is_edit(b)
                and not SHELL_TEST.search(str((b.get("input") or {}).get("command") or ""))) for b in bs):
            continue
        grow = max(0, ctx[i + 1] - ctx[i])
        paths = set().union(*(block_paths(b) for b in bs))
        mine = [p for p in paths if not DOC_RE.search(p) and not any(same_file(p, e) for e in edited)]
        total += grow
        ref += grow * len(mine) / len(paths) if paths else grow
    return round(total), round(ref)


def session_usage(path):
    """Usage of one session transcript, however it was launched. `first_edit_call` and
    `first_edit_ctx` are the 1-based index and the context size of the first API call that
    edits a file, None when none did. `advisor_calls` counts the advisor uses, each id once;
    `advisor_after_edit` those made in a later call than the first edit. `read_ctx` and
    `ref_read_ctx` are read_split's."""
    rec = {"api_calls": 0, "output": 0, "cache_write": 0, "cache_read": 0, "peak_ctx": 0}
    reqs, edit_key, advisor, blocks = {}, None, {}, {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") != "assistant":
                continue
            msg = row.get("message") or {}
            if not msg.get("usage"):
                continue
            key = row.get("requestId") or msg.get("id") or n
            reqs[key] = msg["usage"]
            content = msg.get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "server_tool_use" and b.get("name") == "advisor":
                    advisor.setdefault(b.get("id") or (key, len(advisor)), key)
                elif b.get("type") == "tool_use":
                    blocks.setdefault(key, []).append(b)
                    if edit_key is None and is_edit(b):
                        edit_key = key
    fold_usage(rec, reqs)
    call = {key: i for i, key in enumerate(reqs, 1)}
    rec["first_edit_call"] = call.get(edit_key)
    rec["first_edit_ctx"] = request_ctx(reqs[edit_key]) if edit_key in reqs else None
    rec["advisor_calls"] = len(advisor)
    rec["advisor_after_edit"] = sum(1 for key in advisor.values() if edit_key in call and call[key] > call[edit_key])
    rec["read_ctx"], rec["ref_read_ctx"] = read_split(list(reqs), [request_ctx(u) for u in reqs.values()], blocks)
    return rec


def scan_transcript(path):
    """One subagent transcript -> phase-dispatch record, or None if not a wf phase."""
    with open(path, encoding="utf-8") as f:
        # Metadata records (`session-owner` and the like) may precede the first prompt.
        head = None
        for _ in range(HEAD_SCAN_LINES):
            try:
                row = json.loads(f.readline())
            except (json.JSONDecodeError, ValueError):
                return None
            if isinstance(row, dict) and row.get("type") == "user":
                head = row
                break
        if head is None:
            return None
        prompt = first_text((head.get("message") or {}).get("content"))
        m_run = RUN_RE.search(prompt.replace("\\\\", "\\"))
        m_phase = PHASE_RE.search(prompt)
        if not (m_run and m_phase):
            return None
        rec = {"run": RUN_TRAIL_RE.sub("", m_run.group(1).replace("\\", "/")),
               "phase": m_phase.group(1),
               "attempt": int(m.group(1)) if (m := ATTEMPT_RE.search(prompt)) else 1,
               "api_calls": 0, "output": 0, "cache_write": 0, "cache_read": 0,
               "peak_ctx": 0, "active_s": 0}
        prev = _ts(head)
        # The harness writes one row per streamed content block, each repeating the
        # request's usage (output grows to its final value on the last row): count a
        # request once, from its last row.
        reqs = {}
        for n, line in enumerate(f):
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            # Active wall time: inter-event deltas with suspend gaps capped, so a
            # phase spanning a powered-off night reports its worked minutes, not
            # the manifest's started..ended span.
            t = _ts(row)
            if t is not None:
                if prev is not None:
                    rec["active_s"] += max(0, min((t - prev).total_seconds(), IDLE_CAP_S))
                prev = t
            msg = row.get("message") or {}
            u = msg.get("usage") if row.get("type") == "assistant" else None
            if u:
                reqs[row.get("requestId") or msg.get("id") or n] = u
    fold_usage(rec, reqs)
    rec["active_s"] = round(rec["active_s"])
    meta = path[:-len(".jsonl")] + ".meta.json"
    if os.path.exists(meta):
        try:
            with open(meta, encoding="utf-8") as f:
                rec["agent"] = json.load(f).get("agentType")
        except (json.JSONDecodeError, OSError):
            pass
    return rec


def project_dirs(root, cwd):
    """Project dirs for cwd, worktree variants included (slug prefix match)."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(cwd)).lower()
    return [d for d in glob.glob(os.path.join(root, "*"))
            if os.path.isdir(d) and os.path.basename(d).lower().startswith(slug)]


def norm_match(s):
    """Archive-style argument -> run id: `tasks/archive/HER-272-run2` matches run
    `HER-272`. Strips leading path and `-runN` suffixes; a `subtasks/<n>` tail is
    kept so archived epic subtasks stay addressable."""
    s = re.sub(r"-run\d+(?=/|$)", "", s.replace("\\", "/").rstrip("/"))
    m = re.search(r"([^/]+(?:/subtasks/\d+)?)$", s)
    return m.group(1) if m else s


def report(dirs, match):
    match = [norm_match(s) for s in match]
    rows = []
    for d in dirs:
        for f in glob.glob(os.path.join(d, "*", "subagents", "agent-*.jsonl")):
            rec = scan_transcript(f)
            if rec and (not match or any(s in rec["run"] for s in match)):
                rows.append(rec)
    rows.sort(key=lambda r: (r["run"], r["phase"], r["attempt"]))
    keys = ("api_calls", "output", "cache_write", "cache_read")
    by_phase = {}
    for r in rows:
        p = by_phase.setdefault(r["phase"], dict.fromkeys(keys, 0))
        for k in keys:
            p[k] += r[k]
    return {"phase_dispatches": rows,
            "by_phase": by_phase,
            "total": {k: sum(r[k] for r in rows) for k in keys}}


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        sub = os.path.join(td, "proj", "sess", "subagents")
        os.makedirs(sub)
        usage = {"input_tokens": 5, "cache_creation_input_tokens": 100,
                 "cache_read_input_tokens": 1000, "output_tokens": 20}
        lines = [
            {"type": "user", "timestamp": "2026-08-07T10:00:00Z", "message": {"role": "user",
                "content": "Read and follow `x/prompts/implement-phase.md`. Run dir: "
                "`.claude/wf/runs/HER-1/subtasks/2`. Attempt: 3."}},
            {"type": "assistant", "timestamp": "2026-08-07T10:00:30Z",
             "message": {"usage": usage}},
            # 20-min gap: machine-off/suspend time, capped at IDLE_CAP_S
            {"type": "assistant", "timestamp": "2026-08-07T10:20:30Z",
             "message": {"usage": usage}},
        ]
        with open(os.path.join(sub, "agent-a1.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in lines)
        with open(os.path.join(sub, "agent-a1.meta.json"), "w", encoding="utf-8") as f:
            json.dump({"agentType": "wf-phase"}, f)
        # streamed content blocks of one request repeat its usage: counted once,
        # output from the last block; an advisor request's peak is its largest iteration
        with open(os.path.join(sub, "agent-a4.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in [
                {"type": "user", "message": {"role": "user", "content":
                    "Read and follow `x/prompts/review-phase.md`. Run dir: "
                    "`.claude/wf/runs/HER-2`."}},
                {"type": "assistant", "requestId": "r1", "message": {"usage": dict(
                    usage, output_tokens=1)}},
                {"type": "assistant", "requestId": "r1", "message": {"usage": dict(
                    usage, output_tokens=20)}},
                {"type": "assistant", "requestId": "r2", "message": {"usage": dict(
                    usage, cache_read_input_tokens=2000, iterations=[usage, usage])}}])
        rv = report([os.path.join(td, "proj")], match=["HER-2"])["phase_dispatches"][0]
        assert rv["api_calls"] == 2 and rv["output"] == 40, rv
        # a leading metadata record does not hide the phase prompt
        owned = os.path.join(sub, "agent-owned.jsonl")
        with open(owned, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in [
                {"type": "session-owner", "sessionId": "s"},
                {"type": "user", "message": {"content":
                    "Read and follow `x/prompts/review-phase.md`. Run dir: "
                    "`.claude/wf/runs/HER-9`."}}])
        assert scan_transcript(owned)["run"].endswith("HER-9")
        os.remove(owned)
        assert rv["cache_read"] == 3000 and rv["peak_ctx"] == 1125, rv
        # non-wf transcript is ignored
        with open(os.path.join(sub, "agent-a2.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "explore stuff"}}) + "\n")
        # on-end is dispatched via prompts/on-end-phase.md like every other phase;
        # the hyphenated name must parse (it used to fall out of the report entirely)
        # The run dir here is deliberately unbackticked: the sentence's full stop must
        # not end up inside the run id.
        with open(os.path.join(sub, "agent-a3.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in [
                {"type": "user", "message": {"role": "user", "content":
                    "Read and follow `x/prompts/on-end-phase.md`. Run dir: "
                    ".claude/wf/runs/HER-1."}},
                {"type": "assistant", "message": {"usage": usage}}])

        r = report([os.path.join(td, "proj")], match=["HER-1"])
        assert len(r["phase_dispatches"]) == 2, r
        rows_by_phase = {x["phase"]: x for x in r["phase_dispatches"]}
        row = rows_by_phase["implement"]
        assert row["run"] == "HER-1/subtasks/2", row
        assert row["attempt"] == 3 and row["agent"] == "wf-phase", row
        assert row["api_calls"] == 2 and row["cache_read"] == 2000, row
        assert row["peak_ctx"] == 1125, row
        assert row["active_s"] == 30 + IDLE_CAP_S, "suspend gap must be capped: %s" % row
        assert rows_by_phase["on-end"]["active_s"] == 0, "no timestamps -> 0 active time"
        assert rows_by_phase["on-end"]["run"] == "HER-1", rows_by_phase
        assert r["total"]["output"] == 60, r
        assert report([os.path.join(td, "proj")], match=["HER-9"])["phase_dispatches"] == []

        # --match takes archive-style paths, not just bare run ids
        assert norm_match("tasks/archive/HER-272-run2") == "HER-272"
        assert norm_match("tasks\\archive\\HER-272-run2\\") == "HER-272"
        assert norm_match("HER-900-run2/subtasks/1") == "HER-900/subtasks/1"
        assert norm_match("HER-272") == "HER-272"
        m = report([os.path.join(td, "proj")], match=["tasks/archive/HER-1-run3"])
        assert len(m["phase_dispatches"]) == 2, m

        # A session: the first edit is the shell heredoc of call 3, whose request streams a
        # text block first; one advisor use before it and two after, and an id that two
        # streamed rows repeat counts once.
        def row(req, ctx, *blocks):
            return {"type": "assistant", "requestId": req, "message": {
                "usage": dict(usage, cache_read_input_tokens=ctx), "content": list(blocks)}}

        def tool(name, **inp):
            return {"type": "tool_use", "id": "t-%s" % name, "name": name, "input": inp}

        def advice(i):
            return {"type": "server_tool_use", "id": "srvtoolu_%d" % i, "name": "advisor", "input": {}}

        def write_session(rows):
            path = os.path.join(td, "session.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(l) + "\n" for l in rows)
            return path

        u = session_usage(write_session([
            {"type": "user", "message": {"content": "build it"}},
            row("r1", 1000, tool("Bash", command="sed -n 1,200p runs/d4-partneri/spec.md > /dev/null 2>&1")),
            row("r2", 2000, advice(1)),
            row("r3", 3000, {"type": "text", "text": "now the edit"}),
            row("r3", 3000, tool("Bash", command="python - <<'EOF'\nopen('a.cs', 'w').write('x')\nEOF")),
            row("r4", 4000, tool("Edit", file_path="a.cs")),
            row("r5", 5000, advice(2)),
            row("r5", 5000, advice(2)),
            row("r6", 6000, advice(3))]))
        assert u["api_calls"] == 6 and u["first_edit_call"] == 3 and u["first_edit_ctx"] == 3125, u
        assert u["advisor_calls"] == 3 and u["advisor_after_edit"] == 2, u
        # no edit: no advisor call is after it, and the two edit keys are None, not 0
        u = session_usage(write_session([row("r1", 1000, advice(1)), row("r2", 1000, tool("Read", file_path="a"))]))
        assert [u[k] for k in SESSION_KEYS] == [None, None, 1, 0, 0, 0], u

        # What reading added: the file the session edits later and the run's documents are not
        # reference reading, a search and another source file are; a test run is not a read.
        u = session_usage(write_session([
            row("r1", 1000, tool("Read", file_path="C:" + chr(92) + "repo" + chr(92) + "src" + chr(92) + "a.cs")),
            row("r2", 1600, tool("Bash", command="cat src/b.cs docs/k.md")),
            row("r3", 2000, tool("Grep", pattern="x")),
            row("r4", 2300, tool("Bash", command="python scripts/wf2.py test --class A")),
            row("r5", 2500, tool("Edit", file_path="src/a.cs")),
            row("r6", 2600, tool("Read", file_path=".claude/wf/runs/r1/spec.md"))]))
        assert (u["read_ctx"], u["ref_read_ctx"]) == (1300, 500), u
        assert is_edit(tool("PowerShell", command="Set-Content a.cs 'x'"))
        assert is_edit(tool("Bash", command="sed -E -i.bak s/a/b/ f"))
        assert not is_edit(tool("Bash", command="dotnet build 2>&1 | tail -5"))
        assert not is_edit(tool("Read", file_path="a"))
    print("wf_cost selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--match", nargs="*", default=[],
                    help="only runs whose dir contains one of these substrings")
    ap.add_argument("--projects-root",
                    default=os.path.join(os.path.expanduser("~"), ".claude", "projects"))
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    dirs = project_dirs(args.projects_root, os.getcwd())
    r = report(dirs, args.match)
    if args.match and not r["phase_dispatches"]:
        print("no dispatches matched %s -- a zeroed report follows" % args.match,
              file=sys.stderr)
    print(json.dumps(r, indent=2))


if __name__ == "__main__":
    main()
