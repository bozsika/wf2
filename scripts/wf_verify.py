#!/usr/bin/env python3
"""Run the project's verify_commands as one sweep. Each entry appends stdout+stderr
to <run-dir>/verify.log under a `=== <cmd>` header; the sweep is fail-fast (later
entries assume earlier ones: build before test, test before smoke). Config
`verify_teardown` entries always run, pass or fail, and never affect the verdict --
teardown as a guarantee instead of prompt discipline. `--stage` picks the command
list: `full` (verify_commands, the implement exit gate), `quick`
(verify_quick_commands: what a comment-only edit still has to pass) or `final`
(verify_final_commands: the once-per-run checks -- a host boot -- the orchestrator
runs after review). A green sweep records the working tree's content hash so a
later edit can be classified against the swept tree (wf_tree.py delta). Entries run through bash when
available (the shell they are written for), else the platform shell. Replaces one
tool round-trip per command -- each of which re-sends the caller's whole context --
with a single call. Python 3 stdlib only. JSON on stdout."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wf_tree  # noqa: E402

STAGE_KEY = {"full": "verify_commands", "quick": "verify_quick_commands",
             "final": "verify_final_commands"}


def run_cmd(cmd, log_path):
    bash = shutil.which("bash")
    with open(log_path, "a", encoding="utf-8") as log:
        log.write("=== %s\n" % cmd)
        log.flush()
        t0 = time.monotonic()
        if bash:
            r = subprocess.run([bash, "-c", cmd], stdout=log, stderr=subprocess.STDOUT)
        else:
            r = subprocess.run(cmd, shell=True, stdout=log, stderr=subprocess.STDOUT)
        return {"cmd": cmd, "exit": r.returncode,
                "seconds": round(time.monotonic() - t0, 1)}


def sweep(run_dir, config_path, log_name=None, stage="full"):
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)
    suffix = "" if stage == "full" else "-" + stage
    log_path = os.path.join(run_dir, log_name or "verify%s.log" % suffix)
    open(log_path, "w", encoding="utf-8").close()  # truncate once per sweep
    results, ok = [], True
    try:
        for cmd in cfg.get(STAGE_KEY[stage]) or []:
            res = run_cmd(cmd, log_path)
            results.append(res)
            if res["exit"] != 0:
                ok = False
                break
    finally:
        for cmd in cfg.get("verify_teardown") or []:
            results.append(dict(run_cmd(cmd, log_path), teardown=True))
    out = {"pass": ok, "stage": stage, "results": results,
           "log": log_path.replace("\\", "/"),
           "tree_hash": wf_tree.tree_hash() if ok else None}
    # verify.json is the orchestrator's trust anchor: the sweep runs inside the
    # implement subagent, whose stdout the orchestrator never sees.
    with open(os.path.join(run_dir, "verify%s.json" % suffix), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    return out


def selftest():
    import tempfile
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as root:
        # The recorded tree hash needs a repo to hash; the run dir sits under the
        # bookkeeping path the hash excludes, as it does in a real run.
        os.chdir(root)
        subprocess.run(["git", "init", "-q"], check=True)
        td = os.path.join(root, ".claude", "wf", "runs", "r1")
        os.makedirs(td)
        cfgp = os.path.join(td, "config.json")

        def write_cfg(cfg):
            with open(cfgp, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

        write_cfg({"verify_commands": ["echo one", "echo two"],
                   "verify_teardown": ["echo bye"]})
        r = sweep(td, cfgp)
        assert r["pass"] is True and [x["exit"] for x in r["results"]] == [0, 0, 0], r
        assert r["results"][-1]["teardown"] is True
        with open(os.path.join(td, "verify.json"), encoding="utf-8") as f:
            vj = json.load(f)
            assert vj["pass"] is True and vj["stage"] == "full", vj
            assert vj["tree_hash"] == wf_tree.tree_hash(), "a green sweep records the swept tree"
        log = open(os.path.join(td, "verify.log"), encoding="utf-8").read()
        assert "=== echo one" in log and "one" in log and "bye" in log

        # fail-fast: the failing entry ends the sweep; teardown still runs.
        write_cfg({"verify_commands": ["echo start", "exit 3", "echo never"],
                   "verify_teardown": ["echo cleanup"]})
        r = sweep(td, cfgp)
        assert r["pass"] is False, r
        assert [x["cmd"] for x in r["results"]] == ["echo start", "exit 3", "echo cleanup"], \
            "entries after a failure must not run; teardown must"
        assert r["results"][1]["exit"] == 3, r
        log = open(os.path.join(td, "verify.log"), encoding="utf-8").read()
        assert "never" not in log and "cleanup" in log

        # a teardown failure is recorded but never flips the verdict.
        write_cfg({"verify_commands": ["echo fine"], "verify_teardown": ["exit 9"]})
        r = sweep(td, cfgp)
        assert r["pass"] is True and r["results"][-1]["exit"] == 9, r

        # empty commands: trivially pass (verify with nothing to run).
        write_cfg({})
        assert sweep(td, cfgp)["pass"] is True

        # the log truncates per sweep, not per command.
        log = open(os.path.join(td, "verify.log"), encoding="utf-8").read()
        assert "fine" not in log

        # a red sweep records no hash: nothing vouches for that tree.
        write_cfg({"verify_commands": ["exit 1"]})
        assert sweep(td, cfgp)["tree_hash"] is None

        # stages read their own command list and write their own files, leaving
        # the full sweep's verdict untouched.
        write_cfg({"verify_commands": ["exit 1"], "verify_final_commands": ["echo boot"],
                   "verify_teardown": ["echo bye"]})
        r = sweep(td, cfgp, stage="final")
        assert r["pass"] is True and r["stage"] == "final", r
        assert [x["cmd"] for x in r["results"]] == ["echo boot", "echo bye"], r
        assert os.path.exists(os.path.join(td, "verify-final.json"))
        assert "boot" in open(os.path.join(td, "verify-final.log"), encoding="utf-8").read()
        with open(os.path.join(td, "verify.json"), encoding="utf-8") as f:
            assert json.load(f)["pass"] is False, "a stage never overwrites the full verdict"
        assert sweep(td, cfgp, stage="quick")["pass"] is True, "an unset stage list is empty"
        os.chdir(cwd)  # before cleanup: Windows cannot remove the cwd
    print("wf_verify selftest OK")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--selftest"]:
        selftest()
        return
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-dir", required=True, help="where verify.log lands")
    ap.add_argument("--config", default=".claude/wf/config.json")
    ap.add_argument("--log-name", default=None, help="default verify[-<stage>].log")
    ap.add_argument("--stage", choices=sorted(STAGE_KEY), default="full")
    a = ap.parse_args(argv)
    print(json.dumps(sweep(a.run_dir, a.config, a.log_name, a.stage), indent=2))


if __name__ == "__main__":
    main()
