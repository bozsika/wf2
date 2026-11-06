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


def fold_usage(rec, reqs):
    """Sum one usage per API request into rec."""
    ctx_keys = ("input_tokens", "cache_creation_input_tokens",
                "cache_read_input_tokens", "output_tokens")
    for u in reqs.values():
        rec["api_calls"] += 1
        rec["output"] += u.get("output_tokens", 0)
        rec["cache_write"] += u.get("cache_creation_input_tokens", 0)
        rec["cache_read"] += u.get("cache_read_input_tokens", 0)
        # A server-tool (advisor) request sums its iterations; the context is the
        # largest single one.
        rec["peak_ctx"] = max([rec["peak_ctx"]] + [
            sum(it.get(k, 0) for k in ctx_keys) for it in (u.get("iterations") or [u])])


def session_usage(path):
    """Usage of one session transcript, however it was launched."""
    rec = {"api_calls": 0, "output": 0, "cache_write": 0, "cache_read": 0, "peak_ctx": 0}
    reqs = {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") != "assistant":
                continue
            msg = row.get("message") or {}
            if msg.get("usage"):
                reqs[row.get("requestId") or msg.get("id") or n] = msg["usage"]
    fold_usage(rec, reqs)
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
