#!/usr/bin/env python3
"""Scripted metrics over all run manifests. No model. JSON on stdout."""
import argparse
import json
import os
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
    print("wf_metrics selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs-dir", nargs="+", default=[".claude/wf/runs"])
    ap.add_argument("--token-budget", type=int, default=100000)
    ap.add_argument("--projects-root",
                    default=os.path.join(os.path.expanduser("~"), ".claude", "projects"))
    ap.add_argument("--no-transcripts", action="store_true",
                    help="skip the transcript scan; report the manifests' agent_tokens as-is")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    manifests = find_manifests([d for d in args.runs_dir if os.path.isdir(d)])
    out_extra = {}
    if not args.no_transcripts:
        rows = wf_cost.report(
            wf_cost.project_dirs(args.projects_root, os.getcwd()), [])["phase_dispatches"]
        out_extra["token_source"] = apply_transcript_tokens(manifests, rows)
    out = report(manifests, args.token_budget)
    out.update(out_extra)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
