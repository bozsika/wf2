#!/usr/bin/env python3
"""Scripted metrics over all run manifests. No model. JSON on stdout."""
import argparse
import glob
import json
import os
import statistics
from datetime import datetime

import wf_cost


def find_manifests(runs_dirs):
    """Walk one or more run roots. Archived done-runs live under a second root
    (config `archive_dir`), so `_subtask` must be judged per-root — relpath against
    the wrong one would misread an archived subtask as a top-level run."""
    if isinstance(runs_dirs, str):
        runs_dirs = [runs_dirs]
    out = []
    for runs_dir in runs_dirs:
        for root, _dirs, files in os.walk(runs_dir):
            if "manifest.json" in files:
                with open(os.path.join(root, "manifest.json"), encoding="utf-8") as f:
                    m = json.load(f)
                rel = os.path.relpath(root, runs_dir).replace("\\", "/")
                m["_subtask"] = "subtasks" in rel.split("/")  # nested under an epic run
                m["_rel"] = rel  # dir under its root; joins to transcript runs
                out.append(m)
    return out


def secs(a, b):
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except (TypeError, ValueError):
        return None


def apply_transcript_tokens(manifests, cost_rows):
    """Overwrite each phase's `agent_tokens` with the transcript's peak_ctx where a
    transcript exists. The Task-tool figure the manifest records under-reports —
    an advisor call is invisible to it, ~2x low on the deep tier — so the
    transcript is the trusted number and the manifest only a fallback. Keyed on
    the run dir (archive `-runN` suffix stripped), phase, attempt; a reworked slug
    shares transcripts with its earlier run, so peaks may blend across reworks.

    Also stashes `_active_s` per phase: the transcript's suspend-capped active
    wall time (summed over multiple dispatches of the same phase attempt, e.g.
    verify plus its judge). The manifest's started..ended span silently absorbs
    machine-off time — one overnight suspend inside a phase poisons every
    per-phase average — so where a transcript exists its active time wins."""
    peak, active = {}, {}
    for r in cost_rows:
        key = (r["run"], r["phase"], r.get("attempt", 1))
        peak[key] = max(peak.get(key, 0), r["peak_ctx"])
        active[key] = active.get(key, 0) + (r.get("active_s") or 0)
    counts = {"transcript": 0, "manifest_fallback": 0}
    for m in manifests:
        run = wf_cost.norm_match(m.get("_rel") or m.get("id") or "")
        for p in m.get("phases", []):
            key = (run, p["phase"], p.get("attempt", 1))
            if key in peak:
                p["agent_tokens"] = peak[key]
                # 0 means the transcript carried no timestamps — no signal, not
                # "took no time"; stamping it would erase a real manifest span.
                if active[key] > 0:
                    p["_active_s"] = active[key]
                counts["transcript"] += 1
            elif p.get("agent_tokens"):
                counts["manifest_fallback"] += 1
    return counts


def started_since(manifests, since):
    """The runs whose first phase started at or after `since` (an ISO date or timestamp). A run
    with no readable phase start is left out: it cannot be placed."""
    def first(m):
        return min((p["started"] for p in m.get("phases", []) if secs(p.get("started"), p.get("started")) is not None),
                   default="")
    return [m for m in manifests if first(m) >= since]


def backfill_sessions(manifests, projects_root):
    """Give the sessions recorded before the driver kept the edit and advisor counters those
    counters from their transcripts. Returns how many sessions it filled; a session whose
    transcript is gone stays without them, which the report reads as unknown, never as zero."""
    paths, filled = None, 0
    for m in manifests:
        for p in m.get("phases", []):
            for s in p.get("sessions") or []:
                if all(s.get(k) is not None for k in ("advisor_calls", "read_ctx")) or not s.get("session_id"):
                    continue
                if paths is None:
                    paths = {os.path.basename(f)[:-len(".jsonl")]: f
                             for f in glob.glob(os.path.join(projects_root, "*", "*.jsonl"))}
                path = paths.get(s["session_id"])
                if path:
                    usage = wf_cost.session_usage(path)
                    s.update({k: usage[k] for k in wf_cost.SESSION_KEYS})
                    if s.get("api_calls") is None:
                        s["api_calls"] = usage["api_calls"]
                    filled += 1
    return filled


def session_stats(manifests):
    """What the worker sessions did, per role: advisor calls, and for builds how far in the
    first edit came. A resumed session is recorded once per launch with figures that run from
    its start, so only its last record counts. `counted` is the sessions whose advisor figures
    are known; the averages and shares are over those."""
    last = {}
    for m in manifests:
        for p in m.get("phases", []):
            for i, s in enumerate(p.get("sessions") or []):
                role = s.get("role") or p.get("agent") or p["phase"]
                last[s.get("session_id") or (id(p), i)] = (role, s)
    per_role = {}
    for role, s in last.values():
        r = per_role.setdefault(role, {"sessions": 0, "counted": 0, "advisor_calls": 0,
                                       "advisor_after_edit_sessions": 0})
        r["sessions"] += 1
        if s.get("advisor_calls") is None:
            continue
        r["counted"] += 1
        r["advisor_calls"] += s["advisor_calls"]
        r["advisor_after_edit_sessions"] += bool(s.get("advisor_after_edit"))
    for r in per_role.values():
        c = r["counted"]
        r["advisor_calls_per_session"] = round(r["advisor_calls"] / c, 2) if c else None
        r["advisor_after_edit_share"] = round(r["advisor_after_edit_sessions"] / c, 3) if c else None

    builds = [s for role, s in last.values() if role == "build"]

    def median(key):
        vals = [s[key] for s in builds if s.get(key) is not None]
        return statistics.median(vals) if vals else None

    firsts = [p for m in manifests for p in m.get("phases", [])
              if p["phase"] == "review" and p.get("attempt", 1) == 1]
    passed = sum(1 for p in firsts if p.get("status") == "pass")
    return {
        "per_role": per_role,
        "build": {"sessions": len(builds), "median_api_calls": median("api_calls"),
                  "median_first_edit_call": median("first_edit_call"),
                  "median_first_edit_ctx": median("first_edit_ctx"),
                  "median_peak_ctx": median("peak_ctx"), "median_read_ctx": median("read_ctx"),
                  "median_ref_read_ctx": median("ref_read_ctx")},
        "first_review": {"runs": len(firsts), "passed": passed,
                         "pass_rate": round(passed / len(firsts), 3) if firsts else None},
    }


PEAK_HIGH = 250000


def subtask_stats(manifests):
    """How the subtasks of the recorded epics came out against what their decompose declared:
    per number of declared areas, how many subtasks, the files their commits changed and the
    largest context of their builds. `counted` is the subtasks whose commit size was recorded;
    `peak_high_share` the share of those with a known peak that went over PEAK_HIGH."""
    peak = {}
    for m in manifests:
        ctx = [s["peak_ctx"] for p in m.get("phases", []) if p["phase"] == "build"
               for s in p.get("sessions") or [] if s.get("peak_ctx")]
        if ctx:
            peak[m.get("id")] = max(ctx)
    subs = [dict(s, peak=peak.get(s.get("id"))) for m in manifests for s in m.get("subtasks") or []
            if isinstance(s, dict) and s.get("files") is not None]

    def med(rows, key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return statistics.median(vals) if vals else None

    def row(rows):
        return {"subtasks": len(rows), "median_files": med(rows, "files"), "median_lines": med(rows, "lines"),
                "median_seams": med(rows, "seams"), "median_peak_ctx": med(rows, "peak")}
    by_areas = {}
    for s in subs:
        by_areas.setdefault(str(len(s.get("areas") or [])), []).append(s)
    peaks = [s["peak"] for s in subs if s["peak"] is not None]
    return dict(row(subs), counted=len(subs),
                peak_high_share=round(sum(1 for v in peaks if v > PEAK_HIGH) / len(peaks), 3) if peaks else None,
                by_declared_areas={k: row(v) for k, v in sorted(by_areas.items())})


def report(manifests, token_budget=100000):
    n = len(manifests)
    if n == 0:
        return {"runs": 0}

    def rate(pred):
        return round(sum(1 for m in manifests if pred(m)) / n, 3)

    def toks(m):
        return sum(p.get("agent_tokens") or 0 for p in m.get("phases", []))

    per_phase, per_agent, violations, wall_run = {}, {}, [], []
    retry_spend = first_spend = agent_unstamped = 0
    for m in manifests:
        # run wall-clock = sum of phase durations (active time); gaps between
        # phases -- notably waiting_user, i.e. user think-time -- are excluded
        run_wall, has_wall = 0.0, False
        for p in m.get("phases", []):
            t = p.get("agent_tokens") or 0
            if p.get("attempt", 1) > 1:
                retry_spend += t
            else:
                first_spend += t
            # phase-start --agent stamps which agent ran the phase; unstamped
            # records predate the stamp and are counted so shares stay honest.
            if p.get("agent"):
                ag = per_agent.setdefault(p["agent"],
                                          {"phases": 0, "tokens": 0, "retry_tokens": 0})
                ag["phases"] += 1
                ag["tokens"] += t
                if p.get("attempt", 1) > 1:
                    ag["retry_tokens"] += t
            else:
                agent_unstamped += 1
            st = per_phase.setdefault(p["phase"], {"tokens": 0, "count": 0, "wall_s": 0.0})
            st["tokens"] += t
            st["count"] += 1
            # Transcript active time beats the manifest span: the span absorbs
            # suspend/machine-off gaps the transcript's capped deltas exclude.
            d = p.get("_active_s")
            if d is None:
                d = secs(p.get("started"), p.get("ended"))
            if d is not None:
                st["wall_s"] += d
                run_wall += d
                has_wall = True
            if t > token_budget:
                violations.append({"run": m.get("id"), "phase": p["phase"],
                                   "attempt": p.get("attempt"), "tokens": t})
        if has_wall:
            wall_run.append(run_wall)

    by_status, by_workflow = {}, {}
    for m in manifests:
        b = by_status.setdefault(m.get("status"), {"runs": 0, "tokens": 0})
        b["runs"] += 1
        b["tokens"] += toks(m)
        # subtask spend rolls up under "epic" (not "task") so cost per workflow
        # kind reflects what an epic actually costs; subtasks add no run count
        wf = "epic" if m.get("_subtask") else m.get("workflow")
        b = by_workflow.setdefault(wf, {"runs": 0, "tokens": 0})
        if not m.get("_subtask"):
            b["runs"] += 1
        b["tokens"] += toks(m)
    for bucket in (by_status, by_workflow):
        for b in bucket.values():
            b["avg_tokens"] = round(b["tokens"] / b["runs"]) if b["runs"] else None

    esc = [m for m in manifests if m.get("escalations")]
    esc_tokens = sum(toks(m) for m in esc)

    # A run whose prompts were uncommitted, or edited between phases, is not reproducible:
    # its results cannot be attributed to any version of the system.
    dirty = [m.get("id") for m in manifests if str(m.get("wf", "")).endswith("-dirty")
             or any(str(p.get("wf", "")).endswith("-dirty") for p in m.get("phases", []))]
    drifted = [m.get("id") for m in manifests
               if any("wf" in p for p in m.get("phases", []))]

    total = retry_spend + first_spend
    return {
        "runs": n,
        "rates": {
            "first_attempt_pass": rate(lambda m: m.get("status") == "done" and all(
                p.get("attempt", 1) == 1 for p in m.get("phases", []))),
            "skipped": rate(lambda m: m.get("status") == "skipped"),
            "escalated": rate(lambda m: bool(m.get("escalations"))),
            "coverage_none": rate(lambda m: (m.get("kb") or {}).get("coverage") == "none"),
            "research": rate(lambda m: any(
                p["phase"] == "research" for p in m.get("phases", []))),
            "user_verification": rate(lambda m: m.get("verification_source") == "user"),
        },
        "tokens": {
            "total": total, "avg_per_run": round(total / n),
            "retry_spend": retry_spend, "first_attempt_spend": first_spend,
            "per_phase": per_phase, "by_status": by_status, "by_workflow": by_workflow,
            "per_agent": per_agent, "agent_unstamped_phases": agent_unstamped,
            "escalated": {"runs": len(esc), "tokens": esc_tokens,
                          "avg_tokens": round(esc_tokens / len(esc)) if esc else None},
        },
        "kb": {
            "avg_docs_per_run": round(sum(
                len((m.get("kb") or {}).get("docs", [])) for m in manifests) / n, 1),
            "avg_bytes_per_run": round(sum(
                (m.get("kb") or {}).get("bytes", 0) for m in manifests) / n),
        },
        "provenance": {
            "unstamped_runs": sum(1 for m in manifests if not m.get("wf")),
            "dirty_plugin_runs": sorted(set(dirty)),
            "mid_run_plugin_change": sorted(set(drifted)),
        },
        "sessions": session_stats(manifests),
        "subtasks": subtask_stats(manifests),
        "budget_violations": violations,
        "wall_clock": {
            "avg_run_s": round(sum(wall_run) / len(wall_run)) if wall_run else None,
            "per_phase_avg_s": {k: round(v["wall_s"] / v["count"])
                                for k, v in per_phase.items()},
        },
    }


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        def write_manifest(rel, m):
            d = os.path.join(td, rel)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(m, f)

        write_manifest("r1", {
            "id": "r1", "workflow": "task", "status": "done", "wf": "abc1234",
            "kb": {"docs": ["a"], "coverage": "matched", "bytes": 1000},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": 1000, "agent": "wf-phase",
                 "started": "2026-08-07T10:00:00+00:00", "ended": "2026-08-07T10:05:00+00:00"}],
            "escalations": [], "verification_source": "auto"})
        # 20-min gap between phases (a waiting_user stretch): run wall-clock must
        # sum phase durations (600+600=1200), not span min..max (2400)
        write_manifest("r2", {
            "id": "r2", "workflow": "task", "status": "skipped", "wf": "abc1234",
            "kb": {"docs": [], "coverage": "none", "bytes": 0},
            "phases": [
                {"phase": "research", "attempt": 1, "status": "pass",
                 "agent_tokens": 200000,
                 "started": "2026-08-07T10:00:00+00:00", "ended": "2026-08-07T10:10:00+00:00"},
                # the plugin was edited, and left uncommitted, between the two phases
                {"phase": "implement", "attempt": 2, "status": "fail",
                 "agent_tokens": 3000, "wf": "def5678-dirty", "agent": "wf-phase",
                 "started": "2026-08-07T10:30:00+00:00", "ended": "2026-08-07T10:40:00+00:00"}],
            "escalations": [{"phase": "review", "reason": "plan wrong"}],
            "verification_source": "user"})

        # Epic + nested subtask manifest (recursive walk; subtask tokens roll up to "epic")
        write_manifest("epic1", {
            "id": "epic1", "workflow": "epic", "status": "done",
            "kb": {"docs": [], "coverage": "matched", "bytes": 0},
            "phases": [
                {"phase": "decompose", "attempt": 1, "status": "pass",
                 "agent_tokens": 700,
                 "started": "2026-08-07T11:00:00+00:00", "ended": "2026-08-07T11:02:00+00:00"}],
            "escalations": [], "verification_source": "auto"})
        write_manifest("epic1/subtasks/1", {
            "id": "r3", "workflow": "task", "status": "done",
            "kb": {"docs": ["x", "y"], "coverage": "matched", "bytes": 500},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": 500,
                 "started": "2026-08-07T11:00:00+00:00", "ended": "2026-08-07T11:05:00+00:00"}],
            "escalations": [], "verification_source": "auto"})

        # Test independent failure of first_attempt_pass: status=done but attempt>1
        write_manifest("r4", {
            "id": "r4", "workflow": "task", "status": "done",
            "kb": {"docs": [], "coverage": "none", "bytes": 0},
            "phases": [
                {"phase": "implement", "attempt": 2, "status": "pass",
                 "agent_tokens": 1000,
                 "started": "2026-08-07T12:00:00+00:00", "ended": "2026-08-07T12:05:00+00:00"}],
            "escalations": [], "verification_source": "auto"})

        # Test missing/malformed timestamps don't crash
        write_manifest("r5", {
            "id": "r5", "workflow": "task", "status": "done",
            "kb": {"docs": [], "coverage": "none", "bytes": 0},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": 100,
                 "started": "malformed-timestamp", "ended": "2026-08-07T13:05:00+00:00"}],
            "escalations": [], "verification_source": "auto"})

        # status=running with all phases attempt=1 and agent_tokens=null:
        # exercises the status condition of first_attempt_pass and null-token handling
        write_manifest("r6", {
            "id": "r6", "workflow": "task", "status": "running",
            "kb": {"docs": [], "coverage": None, "bytes": 0},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": None,
                 "started": "2026-08-07T14:00:00+00:00", "ended": "2026-08-07T14:10:00+00:00"}],
            "escalations": [], "verification_source": "auto"})

        r = report(find_manifests(td))
        assert r["runs"] == 7, f"Expected 7 runs, got {r['runs']}"

        # first_attempt_pass = done AND all phases attempt 1: r1, r3, r5, epic1
        # (r2 skipped; r4 attempt 2; r6 status running despite attempt 1)
        assert r["rates"]["first_attempt_pass"] == round(4/7, 3), r["rates"]
        assert r["rates"]["skipped"] == round(1/7, 3), r["rates"]
        assert r["rates"]["escalated"] == round(1/7, 3), r["rates"]
        assert r["rates"]["coverage_none"] == round(3/7, 3), r["rates"]  # r2, r4, r5
        assert r["rates"]["research"] == round(1/7, 3), r["rates"]
        assert r["rates"]["user_verification"] == round(1/7, 3), r["rates"]

        # retry = attempt>1: r2 implement 3000 + r4 1000; the rest is first-attempt
        assert r["tokens"]["retry_spend"] == 4000, r["tokens"]["retry_spend"]
        assert r["tokens"]["first_attempt_spend"] == 202300, r["tokens"]["first_attempt_spend"]
        assert r["tokens"]["total"] == 206300, r["tokens"]["total"]  # r6 null -> 0

        # per-agent: r1 (1000, attempt 1) + r2 implement (3000, attempt 2) are
        # stamped wf-phase; every other phase record predates the stamp.
        assert r["tokens"]["per_agent"] == {"wf-phase": {
            "phases": 2, "tokens": 4000, "retry_tokens": 3000}}, r["tokens"]["per_agent"]
        assert r["tokens"]["agent_unstamped_phases"] == 6, r["tokens"]

        # subtask r3 (workflow "task", nested) counts under "epic" tokens, not runs
        assert r["tokens"]["by_workflow"]["task"] == {
            "runs": 5, "tokens": 205100, "avg_tokens": 41020}, r["tokens"]["by_workflow"]
        assert r["tokens"]["by_workflow"]["epic"] == {
            "runs": 1, "tokens": 1200, "avg_tokens": 1200}, r["tokens"]["by_workflow"]
        assert r["tokens"]["by_status"]["done"]["avg_tokens"] == 660, r["tokens"]["by_status"]
        assert r["tokens"]["by_status"]["running"]["avg_tokens"] == 0, r["tokens"]["by_status"]
        # escalated-cost bucket (spec 10: completed vs skipped/escalated): only r2
        assert r["tokens"]["escalated"] == {
            "runs": 1, "tokens": 203000, "avg_tokens": 203000}, r["tokens"]["escalated"]

        assert r["budget_violations"] == [
            {"run": "r2", "phase": "research", "attempt": 1, "tokens": 200000}], r["budget_violations"]

        assert r["provenance"] == {
            "unstamped_runs": 5,
            "dirty_plugin_runs": ["r2"],
            "mid_run_plugin_change": ["r2"],
        }, r["provenance"]

        # avg_run_s sums phase durations: r1 300, r2 1200 (gap excluded), r3 300,
        # r4 300, r6 600, epic1 120; r5 has no valid duration -> excluded
        assert r["wall_clock"]["avg_run_s"] == 470, r["wall_clock"]
        # per-phase count includes r5's None-duration record; its wall_s does not
        assert r["wall_clock"]["per_phase_avg_s"]["implement"] == 350, r["wall_clock"]  # 2100/6
        assert r["wall_clock"]["per_phase_avg_s"]["research"] == 600, r["wall_clock"]
        assert r["wall_clock"]["per_phase_avg_s"]["decompose"] == 120, r["wall_clock"]

        assert r["kb"]["avg_docs_per_run"] == round(3/7, 1), r["kb"]
        assert r["kb"]["avg_bytes_per_run"] == round(1500/7), r["kb"]

        # recursive walk found the nested manifest and tagged it
        found = {m["id"]: m.get("_subtask") for m in find_manifests(td)}
        assert found["r3"] is True and found["epic1"] is False, found
        # a bare string root still works — main() passes a list, callers may not
        assert len(find_manifests(td)) == 7

        # Multi-root: config `archive_dir` holds the done runs, so metrics must read
        # both roots. _subtask is judged per-root — relpath against the wrong root
        # would misread the archived subtask as a top-level run.
        with tempfile.TemporaryDirectory() as arch:
            def write_arch(rel, m):
                d = os.path.join(arch, rel)
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump(m, f)

            write_arch("HER-900", {
                "id": "HER-900", "workflow": "epic", "status": "done",
                "kb": {"docs": [], "coverage": "matched", "bytes": 0},
                "phases": [
                    {"phase": "decompose", "attempt": 1, "status": "pass",
                     "agent_tokens": 50,
                     "started": "2026-08-08T10:00:00+00:00",
                     "ended": "2026-08-08T10:01:00+00:00"}],
                "escalations": [], "verification_source": "auto"})
            write_arch("HER-900/subtasks/1", {
                "id": "HER-900-s1", "workflow": "task", "status": "done",
                "kb": {"docs": [], "coverage": "matched", "bytes": 0},
                "phases": [
                    {"phase": "implement", "attempt": 1, "status": "pass",
                     "agent_tokens": 60,
                     "started": "2026-08-08T10:02:00+00:00",
                     "ended": "2026-08-08T10:03:00+00:00"}],
                "escalations": [], "verification_source": "auto"})

            both = find_manifests([td, arch])
            assert len(both) == 9, f"Expected 7 active + 2 archived, got {len(both)}"
            tags = {m["id"]: m["_subtask"] for m in both}
            assert tags["HER-900"] is False, tags
            assert tags["HER-900-s1"] is True, tags
            assert tags["r3"] is True and tags["epic1"] is False, tags
            # the archived epic's subtask rolls up under "epic", exactly as an active one
            r2roots = report(both)
            assert r2roots["runs"] == 9, r2roots["runs"]
            assert r2roots["tokens"]["by_workflow"]["epic"]["tokens"] == 1200 + 110, \
                r2roots["tokens"]["by_workflow"]["epic"]
            # a missing root is skipped, not a crash
            assert len(find_manifests([td, os.path.join(arch, "nope")])) == 7

        assert report([]) == {"runs": 0}, "Empty manifests should return {\"runs\": 0}"

        # Transcript peak_ctx overrides the manifest's agent_tokens; keyed on the
        # run dir so archived (`-runN`) runs and epic subtasks both join; phases
        # with no transcript keep the manifest figure and count as fallback.
        ms = [
            {"id": "HER-272", "_rel": "HER-272-run2", "phases": [
                {"phase": "review", "attempt": 1, "agent_tokens": 131059},
                {"phase": "verify", "attempt": 1, "agent_tokens": 50}]},
            {"id": "HER-900-s1", "_rel": "HER-900/subtasks/1", "phases": [
                {"phase": "implement", "attempt": 2, "agent_tokens": 10}]},
        ]
        rows = [
            {"run": "HER-272", "phase": "review", "attempt": 1, "peak_ctx": 255489,
             "active_s": 30},
            {"run": "HER-272", "phase": "review", "attempt": 1, "peak_ctx": 200000,
             "active_s": 20},
            {"run": "HER-900/subtasks/1", "phase": "implement", "attempt": 2, "peak_ctx": 77},
        ]
        counts = apply_transcript_tokens(ms, rows)
        assert counts == {"transcript": 2, "manifest_fallback": 1}, counts
        assert ms[0]["phases"][0]["agent_tokens"] == 255489, "max of duplicate rows wins"
        assert ms[0]["phases"][0]["_active_s"] == 50, "duplicate dispatches sum active time"
        assert ms[0]["phases"][1]["agent_tokens"] == 50, "no transcript -> manifest kept"
        assert "_active_s" not in ms[0]["phases"][1], "no transcript -> no active stamp"
        assert ms[1]["phases"][0]["agent_tokens"] == 77, "subtask joins on its dir"
        assert "_active_s" not in ms[1]["phases"][0], \
            "a timestamp-less transcript is no signal, not zero time"

        # report() prefers transcript active time over the manifest span: a phase
        # spanning a powered-off night (9h span) reports its worked minutes.
        rp = report([{
            "id": "rz", "workflow": "task", "status": "done",
            "kb": {"docs": [], "coverage": "matched", "bytes": 0},
            "phases": [{"phase": "verify", "attempt": 1, "status": "fail",
                        "agent_tokens": 10, "_active_s": 600,
                        "started": "2026-08-07T21:49:00+00:00",
                        "ended": "2026-08-08T06:37:00+00:00"}],
            "escalations": [], "verification_source": None}])
        assert rp["wall_clock"]["per_phase_avg_s"]["verify"] == 600, rp["wall_clock"]
        assert rp["wall_clock"]["avg_run_s"] == 600, rp["wall_clock"]

        # Session figures. One build called the advisor before and after its first edit, one
        # only before; a third predates the counters and is unknown, not zero. The review was
        # resumed: its two records are one session, read from the later one.
        def run(rid, build, review_status, review_sessions=()):
            return {"id": rid, "workflow": "task", "status": "done",
                    "kb": {"docs": [], "coverage": "matched", "bytes": 0}, "escalations": [],
                    "phases": [{"phase": "build", "attempt": 1, "status": "pass", "agent": "build",
                                "sessions": [dict(build, role="build")]},
                               {"phase": "review", "attempt": 1, "status": review_status,
                                "sessions": [dict(s, role="review") for s in review_sessions]},
                               {"phase": "review", "attempt": 2, "status": "pass", "sessions": []}]}
        st = report([
            run("s1", {"session_id": "b1", "api_calls": 80, "first_edit_call": 30, "first_edit_ctx": 150000,
                       "advisor_calls": 2, "advisor_after_edit": 1}, "fail",
                [{"session_id": "v1", "advisor_calls": 1, "advisor_after_edit": 0},
                 {"session_id": "v1", "advisor_calls": 2, "advisor_after_edit": 0}]),
            run("s2", {"session_id": "b2", "api_calls": 100, "first_edit_call": 40, "first_edit_ctx": 170000,
                       "advisor_calls": 1, "advisor_after_edit": 0}, "pass"),
            run("s3", {"session_id": "b3", "api_calls": 60}, "pass"),
        ])["sessions"]
        assert st["per_role"]["build"] == {
            "sessions": 3, "counted": 2, "advisor_calls": 3, "advisor_after_edit_sessions": 1,
            "advisor_calls_per_session": 1.5, "advisor_after_edit_share": 0.5}, st["per_role"]
        assert st["per_role"]["review"]["sessions"] == 1, st["per_role"]
        assert st["per_role"]["review"]["advisor_calls_per_session"] == 2.0, st["per_role"]
        assert st["build"] == {"sessions": 3, "median_api_calls": 80, "median_first_edit_call": 35.0,
                               "median_first_edit_ctx": 160000.0, "median_peak_ctx": None,
                               "median_read_ctx": None, "median_ref_read_ctx": None}, st["build"]

        # Subtasks of an archived epic: the commit size and the declared areas come from the
        # epic's record, the peak from the subtask's own build. One without a commit size is
        # left out.
        def sub_run(rid, peak):
            return {"id": rid, "phases": [{"phase": "build", "attempt": 1, "sessions": [
                {"role": "build", "session_id": rid, "peak_ctx": peak}, {"role": "build", "session_id": rid, "peak_ctx": peak - 1}]}]}
        ss = subtask_stats([
            {"id": "E", "phases": [], "subtasks": [
                {"id": "E-s1", "areas": ["data"], "seams": 3, "files": 5, "lines": 100},
                {"id": "E-s2", "areas": ["data", "screen"], "seams": 8, "files": 20, "lines": 900},
                {"id": "E-s3", "areas": ["logic"], "seams": 4, "files": 7, "lines": 300},
                {"id": "E-s4", "areas": [], "seams": None, "files": None, "lines": None}]},
            sub_run("E-s1", 150000), sub_run("E-s2", 300000), sub_run("E-s3", 170000), sub_run("E-s4", 400000)])
        assert ss["counted"] == 3 and ss["median_files"] == 7 and ss["median_peak_ctx"] == 170000, ss
        assert ss["peak_high_share"] == 0.333, ss
        assert ss["by_declared_areas"] == {
            "1": {"subtasks": 2, "median_files": 6.0, "median_lines": 200.0, "median_seams": 3.5, "median_peak_ctx": 160000.0},
            "2": {"subtasks": 1, "median_files": 20, "median_lines": 900, "median_seams": 8, "median_peak_ctx": 300000}}, ss
        assert r["subtasks"]["counted"] == 0 and r["subtasks"]["peak_high_share"] is None, r["subtasks"]
        assert st["first_review"] == {"runs": 3, "passed": 2, "pass_rate": 0.667}, st["first_review"]
        assert r["sessions"]["first_review"] == {"runs": 0, "passed": 0, "pass_rate": None}, r["sessions"]

        # --since keeps the runs that started on or after the day; r5 has no usable start
        recent = started_since(find_manifests(td), "2026-08-07T12")
        assert sorted(m["id"] for m in recent) == ["r4", "r6"], [m["id"] for m in recent]
        assert len(started_since(find_manifests(td), "2026-08-07")) == 6
        assert started_since([{"id": "none", "phases": []}], "2026-01-01") == []

        # An older session gets its counters from its transcript; one without a transcript
        # stays unknown.
        proj = os.path.join(td, "projects", "p1")
        os.makedirs(proj)
        with open(os.path.join(proj, "old1.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(l) + "\n" for l in [
                {"type": "assistant", "requestId": "q1", "message": {"usage": {"input_tokens": 10}, "content": [
                    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "advisor", "input": {}}]}},
                {"type": "assistant", "requestId": "q2", "message": {"usage": {"input_tokens": 20}, "content": [
                    {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "a"}}]}}])
        old = [{"id": "o1", "phases": [{"phase": "build", "attempt": 1, "sessions": [
            {"role": "build", "session_id": "old1"}, {"role": "build", "session_id": "lost"},
            {"role": "build", "session_id": "new", "advisor_calls": 0, "advisor_after_edit": 0}]}]}]
        assert backfill_sessions(old, os.path.join(td, "projects")) == 1
        got = old[0]["phases"][0]["sessions"]
        assert got[0]["advisor_calls"] == 1 and got[0]["first_edit_call"] == 2 and got[0]["api_calls"] == 2, got
        assert "advisor_calls" not in got[1] and got[2]["advisor_calls"] == 0, got
    print("wf_metrics selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs-dir", nargs="+", default=[".claude/wf/runs"])
    ap.add_argument("--token-budget", type=int, default=100000)
    ap.add_argument("--projects-root",
                    default=os.path.join(os.path.expanduser("~"), ".claude", "projects"))
    ap.add_argument("--since", help="only runs whose first phase started at or after this ISO date or "
                    "timestamp, e.g. the day a batch began")
    ap.add_argument("--no-transcripts", action="store_true",
                    help="skip the transcript scan; report the manifests' agent_tokens as-is")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    manifests = find_manifests([d for d in args.runs_dir if os.path.isdir(d)])
    if args.since:
        manifests = started_since(manifests, args.since)
    out_extra = {}
    if not args.no_transcripts:
        rows = wf_cost.report(
            wf_cost.project_dirs(args.projects_root, os.getcwd()), [])["phase_dispatches"]
        out_extra["token_source"] = apply_transcript_tokens(manifests, rows)
        out_extra["sessions_backfilled"] = backfill_sessions(manifests, args.projects_root)
    out = report(manifests, args.token_budget)
    out.update(out_extra)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
