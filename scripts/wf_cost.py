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

PHASE_RE = re.compile(r"prompts[/\\](\w+)-phase\.md")
RUN_RE = re.compile(r"wf[/\\]+runs[/\\]+([\w.-]+(?:[/\\]+subtasks[/\\]+\d+)?)")
ATTEMPT_RE = re.compile(r"Attempt:\s*(\d+)")


def first_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return ""


def scan_transcript(path):
    """One subagent transcript -> phase-dispatch record, or None if not a wf phase."""
    with open(path, encoding="utf-8") as f:
        try:
            head = json.loads(f.readline())
        except (json.JSONDecodeError, ValueError):
            return None
        if head.get("type") != "user":
            return None
        prompt = first_text((head.get("message") or {}).get("content"))
        m_run = RUN_RE.search(prompt.replace("\\\\", "\\"))
        m_phase = PHASE_RE.search(prompt)
        if not (m_run and m_phase):
            return None
        rec = {"run": m_run.group(1).replace("\\", "/"),
               "phase": m_phase.group(1),
               "attempt": int(m.group(1)) if (m := ATTEMPT_RE.search(prompt)) else 1,
               "api_calls": 0, "output": 0, "cache_write": 0, "cache_read": 0,
               "peak_ctx": 0}
        for line in f:
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            u = (row.get("message") or {}).get("usage") if row.get("type") == "assistant" else None
            if not u:
                continue
            rec["api_calls"] += 1
            rec["output"] += u.get("output_tokens", 0)
            rec["cache_write"] += u.get("cache_creation_input_tokens", 0)
            rec["cache_read"] += u.get("cache_read_input_tokens", 0)
            rec["peak_ctx"] = max(rec["peak_ctx"], sum(
                u.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                      "cache_read_input_tokens", "output_tokens")))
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


def report(dirs, match):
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
            {"type": "user", "message": {"role": "user", "content":
                "Read and follow `x/prompts/implement-phase.md`. Run dir: "
                "`.claude/wf/runs/HER-1/subtasks/2`. Attempt: 3."}},
            {"type": "assistant", "message": {"usage": usage}},
            {"type": "assistant", "message": {"usage": usage}},
        ]
        with open(os.path.join(sub, "agent-a1.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in lines)
        with open(os.path.join(sub, "agent-a1.meta.json"), "w", encoding="utf-8") as f:
            json.dump({"agentType": "wf-phase"}, f)
        # non-wf transcript is ignored
        with open(os.path.join(sub, "agent-a2.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "explore stuff"}}) + "\n")

        r = report([os.path.join(td, "proj")], match=[])
        assert len(r["phase_dispatches"]) == 1, r
        row = r["phase_dispatches"][0]
        assert row["run"] == "HER-1/subtasks/2" and row["phase"] == "implement", row
        assert row["attempt"] == 3 and row["agent"] == "wf-phase", row
        assert row["api_calls"] == 2 and row["cache_read"] == 2000, row
        assert row["peak_ctx"] == 1125, row
        assert r["total"]["output"] == 40, r
        assert report([os.path.join(td, "proj")], match=["HER-9"])["phase_dispatches"] == []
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
    print(json.dumps(report(dirs, args.match), indent=2))


if __name__ == "__main__":
    main()
