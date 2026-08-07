#!/usr/bin/env python3
"""Scripted metrics over all run manifests. No model. JSON on stdout."""
import argparse
import json
import os
from datetime import datetime


def find_manifests(runs_dir):
    out = []
    for root, _dirs, files in os.walk(runs_dir):
        if "manifest.json" in files:
            with open(os.path.join(root, "manifest.json"), encoding="utf-8") as f:
                out.append(json.load(f))
    return out


def secs(a, b):
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except (TypeError, ValueError):
        return None


def report(manifests, token_budget=100000):
    n = len(manifests)
    if n == 0:
        return {"runs": 0}

    def rate(pred):
        return round(sum(1 for m in manifests if pred(m)) / n, 3)

    def toks(m):
        return sum(p.get("agent_tokens") or 0 for p in m.get("phases", []))

    per_phase, violations, wall_run = {}, [], []
    retry_spend = first_spend = 0
    for m in manifests:
        starts = [p["started"] for p in m.get("phases", []) if p.get("started")]
        ends = [p["ended"] for p in m.get("phases", []) if p.get("ended")]
        if starts and ends:
            d = secs(min(starts), max(ends))
            if d is not None:
                wall_run.append(d)
        for p in m.get("phases", []):
            t = p.get("agent_tokens") or 0
            if p.get("attempt", 1) > 1:
                retry_spend += t
            else:
                first_spend += t
            st = per_phase.setdefault(p["phase"], {"tokens": 0, "count": 0, "wall_s": 0.0})
            st["tokens"] += t
            st["count"] += 1
            d = secs(p.get("started"), p.get("ended"))
            if d is not None:
                st["wall_s"] += d
            if t > token_budget:
                violations.append({"run": m.get("id"), "phase": p["phase"],
                                   "attempt": p.get("attempt"), "tokens": t})

    by_status, by_workflow = {}, {}
    for m in manifests:
        for key, bucket in ((m.get("status"), by_status), (m.get("workflow"), by_workflow)):
            b = bucket.setdefault(key, {"runs": 0, "tokens": 0})
            b["runs"] += 1
            b["tokens"] += toks(m)
    for bucket in (by_status, by_workflow):
        for b in bucket.values():
            b["avg_tokens"] = round(b["tokens"] / b["runs"])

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
        },
        "kb": {
            "avg_docs_per_run": round(sum(
                len((m.get("kb") or {}).get("docs", [])) for m in manifests) / n, 1),
            "avg_bytes_per_run": round(sum(
                (m.get("kb") or {}).get("bytes", 0) for m in manifests) / n),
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
            "id": "r1", "workflow": "task", "status": "done",
            "kb": {"docs": ["a"], "coverage": "matched", "bytes": 1000},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": 1000,
                 "started": "2026-08-07T10:00:00+00:00", "ended": "2026-08-07T10:05:00+00:00"}],
            "escalations": [], "verification_source": "auto"})
        write_manifest("r2", {
            "id": "r2", "workflow": "task", "status": "skipped",
            "kb": {"docs": [], "coverage": "none", "bytes": 0},
            "phases": [
                {"phase": "research", "attempt": 1, "status": "pass",
                 "agent_tokens": 200000,
                 "started": "2026-08-07T10:00:00+00:00", "ended": "2026-08-07T10:10:00+00:00"},
                {"phase": "implement", "attempt": 2, "status": "fail",
                 "agent_tokens": 3000,
                 "started": "2026-08-07T10:10:00+00:00", "ended": "2026-08-07T10:20:00+00:00"}],
            "escalations": [{"phase": "review", "reason": "plan wrong"}],
            "verification_source": "user"})

        # Test nested manifest (recursive walk)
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

        # Test first_attempt_pass status condition independently and null agent_tokens gracefully handled
        # status=running (not "done") with all phases at attempt=1 and agent_tokens=null
        # This fixture independently exercises the status check; if deleted, first_attempt_pass would be 4/6 instead of 3/6
        write_manifest("r6", {
            "id": "r6", "workflow": "task", "status": "running",
            "kb": {"docs": [], "coverage": None, "bytes": 0},
            "phases": [
                {"phase": "implement", "attempt": 1, "status": "pass",
                 "agent_tokens": None,
                 "started": "2026-08-07T14:00:00+00:00", "ended": "2026-08-07T14:10:00+00:00"}],
            "escalations": [], "verification_source": "auto"})

        r = report(find_manifests(td))
        assert r["runs"] == 6, f"Expected 6 runs, got {r['runs']}"

        # Test cases explain the expected values:
        # r1: status=done, all attempt=1 -> first_attempt_pass YES
        # r2: status=skipped -> first_attempt_pass NO
        # r3: status=done, all attempt=1, nested -> first_attempt_pass YES
        # r4: status=done, attempt=2 -> first_attempt_pass NO (wrong attempt)
        # r5: status=done, all attempt=1, malformed timestamp -> first_attempt_pass YES
        # r6: status=running, all attempt=1 -> first_attempt_pass NO (wrong status)
        # With r6, the status condition is independently tested: it excludes r6 even though all phases are attempt=1
        assert r["rates"]["first_attempt_pass"] == 0.5, f"first_attempt_pass: expected 0.5 (r1, r3, r5), got {r['rates']['first_attempt_pass']}"
        assert r["rates"]["skipped"] == round(1/6, 3), f"skipped: expected {round(1/6, 3)}, got {r['rates']['skipped']}"
        assert r["rates"]["escalated"] == round(1/6, 3), f"escalated: expected {round(1/6, 3)}, got {r['rates']['escalated']}"
        assert r["rates"]["coverage_none"] == 0.5, f"coverage_none: expected 0.5 (r2, r4, r5), got {r['rates']['coverage_none']}"
        assert r["rates"]["research"] == round(1/6, 3), f"research: expected {round(1/6, 3)}, got {r['rates']['research']}"
        assert r["rates"]["user_verification"] == round(1/6, 3), f"user_verification: expected {round(1/6, 3)}, got {r['rates']['user_verification']}"

        # Tokens breakdown:
        # r1: 1000 (attempt 1)
        # r2 research: 200000 (attempt 1)
        # r2 implement: 3000 (attempt 2, counts as retry)
        # r3: 500 (attempt 1)
        # r4: 1000 (attempt 2, counts as retry)
        # r5: 100 (attempt 1)
        # r6: null -> 0 (tests null handling)
        assert r["tokens"]["retry_spend"] == 4000, f"retry_spend: expected 4000 (r2_impl:3000 + r4:1000), got {r['tokens']['retry_spend']}"
        assert r["tokens"]["first_attempt_spend"] == 201600, f"first_attempt_spend: expected 201600 (r1:1000 + r2_research:200000 + r3:500 + r5:100), got {r['tokens']['first_attempt_spend']}"
        assert r["tokens"]["by_workflow"]["task"]["runs"] == 6, f"by_workflow task runs: expected 6, got {r['tokens']['by_workflow']['task']['runs']}"
        assert r["tokens"]["by_status"]["done"]["avg_tokens"] == 650, f"by_status done avg_tokens: expected 650 ((1000+500+1000+100)/4), got {r['tokens']['by_status']['done']['avg_tokens']}"
        assert "running" in r["tokens"]["by_status"], "by_status should include 'running' (r6)"
        assert r["tokens"]["by_status"]["running"]["avg_tokens"] == 0, f"by_status running avg: expected 0 (r6 null->0), got {r['tokens']['by_status']['running']['avg_tokens']}"
        assert r["budget_violations"] == [
            {"run": "r2", "phase": "research", "attempt": 1, "tokens": 200000}], f"budget_violations mismatch: {r['budget_violations']}"

        # Wall clock coverage: avg_run_s = (300 + 1200 + 300 + 300 + 600) / 5 = 540
        # (r5 excluded due to malformed start timestamp)
        assert r["wall_clock"]["avg_run_s"] == 540, f"avg_run_s: expected 540, got {r['wall_clock']['avg_run_s']}"

        # Per phase wall_s: count includes r5 even though secs() returned None, but wall_s does not
        # implement: (300 + 600 + 300 + 300 + 0 + 600) / 6 = 2100 / 6 = 350
        # research: 600 / 1 = 600
        assert r["wall_clock"]["per_phase_avg_s"]["implement"] == 350, f"implement wall_s avg: expected 350 (2100/6), got {r['wall_clock']['per_phase_avg_s']['implement']}"
        assert r["wall_clock"]["per_phase_avg_s"]["research"] == 600, f"research wall_s avg: expected 600 (600/1), got {r['wall_clock']['per_phase_avg_s']['research']}"

        assert r["kb"]["avg_docs_per_run"] == 0.5, f"avg_docs_per_run: expected 0.5 ((1+0+2+0+0+0)/6), got {r['kb']['avg_docs_per_run']}"
        assert r["kb"]["avg_bytes_per_run"] == 250, f"avg_bytes_per_run: expected 250 ((1000+0+500+0+0+0)/6), got {r['kb']['avg_bytes_per_run']}"

        # Verify nested manifest was found (tests recursive walk, required behavior from brief)
        ids = [m.get("id") for m in find_manifests(td)]
        assert "r3" in ids, "Nested manifest r3 not found in recursive walk"

        # Verify first_attempt_pass status condition is independently enforced (not deleted from the lambda)
        # r6 has all phases at attempt=1 but status != "done", so it must be excluded
        # If the status check were deleted, first_attempt_pass would be 4/6 = 0.667, not 0.5
        # This assertion proves the status condition is actually used in report()'s logic
        assert r["rates"]["first_attempt_pass"] == 0.5, "Status condition must be independently verified: r6 (status=running, all attempt=1) must not count"

        # Verify null agent_tokens is handled gracefully (wf_manifest.py writes None at phase-start)
        # The fact that report() runs without exception proves null handling works
        # r6's contribution of None -> 0 is included in token totals
        assert r["tokens"]["total"] == 205600, f"total tokens with null r6: expected 205600, got {r['tokens']['total']}"

        assert report([]) == {"runs": 0}, "Empty manifests should return {\"runs\": 0}"
    print("wf_metrics selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs-dir", default=".claude/wf/runs")
    ap.add_argument("--token-budget", type=int, default=100000)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    manifests = find_manifests(args.runs_dir) if os.path.isdir(args.runs_dir) else []
    print(json.dumps(report(manifests, args.token_budget), indent=2))


if __name__ == "__main__":
    main()
