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
later edit can be classified against the swept tree (wf_tree.py delta).
With env WF_WAVE_MODE=1, every stage drops the entries listed in config `wave_mode_skip`
(a batch's wave-end gate runs them instead) and names them in the verdict's
`wave_mode_skipped`; any other value, or no key, runs every entry.
A sweep can outlast one Bash tool call (the harness moves a foreground call past its
timeout to the background, and a background task dies with the agent's turn), so
`--detach` starts the sweep as a detached process that survives the caller and then
waits up to `--budget` seconds for it; `--wait` waits again on the same run. Both exit 0
with the verdict once verify<suffix>.json exists, 2 when the process died without a
verdict (a `pass: false` verdict is written so nothing waits on it again), 3 when the
budget ran out and the sweep is still alive -- call `--wait` again. Entries run through bash when
available (the shell they are written for), else the platform shell. Replaces one
tool round-trip per command -- each of which re-sends the caller's whole context --
with a single call. Python 3 stdlib only. JSON on stdout."""
import argparse
import contextlib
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


def find_bash():
    """The bash for configured commands. From PowerShell the PATH lookup finds the WSL launcher in
    System32 or WindowsApps, which knows none of this machine's tools; Git for Windows carries the
    right one."""
    found = shutil.which("bash")
    if os.name != "nt" or (found and not any(alias in found.lower() for alias in ("system32", "windowsapps"))):
        return found
    r = subprocess.run(["git", "--exec-path"], capture_output=True, text=True)
    d = r.stdout.strip()
    while d and d != os.path.dirname(d):
        candidate = os.path.join(d, "bin", "bash.exe")
        if os.path.isfile(candidate):
            return candidate
        d = os.path.dirname(d)
    return found


# Context manager entered with a command's pid while it runs; the wf2 driver records it on its locks.
track_child = contextlib.nullcontext


def run_cmd(cmd, log_path, cwd=None, env=None):
    bash = find_bash()
    with open(log_path, "a", encoding="utf-8") as log:
        log.write("=== %s\n" % cmd)
        log.flush()
        t0 = time.monotonic()
        # A detached sweep has no console, so each child would otherwise allocate a
        # visible one and steal focus; CREATE_NO_WINDOW keeps the whole chain headless.
        kw = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "cwd": cwd}
        if env:
            kw["env"] = dict(os.environ, **env)
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        p = subprocess.Popen([bash, "-c", cmd] if bash else cmd, shell=not bash, **kw)
        try:
            with track_child(p.pid):
                code = p.wait()
        except BaseException:
            p.kill()
            raise
        return {"cmd": cmd, "exit": code,
                "seconds": round(time.monotonic() - t0, 1)}


def sweep(run_dir, config_path, log_name=None, stage="full"):
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)
    suffix = "" if stage == "full" else "-" + stage
    log_path = os.path.join(run_dir, log_name or "verify%s.log" % suffix)
    open(log_path, "w", encoding="utf-8").close()  # truncate once per sweep
    commands = cfg.get(STAGE_KEY[stage]) or []
    wave_skip = set(cfg.get("wave_mode_skip") or []) if os.environ.get("WF_WAVE_MODE") == "1" else set()
    skipped = [c for c in commands if c in wave_skip]
    results, ok = [], True
    try:
        for cmd in (c for c in commands if c not in wave_skip):
            res = run_cmd(cmd, log_path)
            results.append(res)
            if res["exit"] != 0:
                ok = False
                break
    finally:
        for cmd in cfg.get("verify_teardown") or []:
            results.append(dict(run_cmd(cmd, log_path), teardown=True))
    # Skipped entries are listed apart from results: a reader must see them as not run, not as passed.
    out = {"pass": ok, "stage": stage, "results": results, "wave_mode_skipped": skipped,
           "log": log_path.replace("\\", "/"),
           "tree_hash": wf_tree.tree_hash() if ok else None}
    # verify.json is the orchestrator's trust anchor: the sweep runs inside the
    # implement subagent, whose stdout the orchestrator never sees.
    with open(os.path.join(run_dir, "verify%s.json" % suffix), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    return out


def _paths(run_dir, stage):
    suffix = "" if stage == "full" else "-" + stage
    return (os.path.join(run_dir, "verify%s.json" % suffix),
            os.path.join(run_dir, "verify%s.pid" % suffix),
            os.path.join(run_dir, "verify%s.log" % suffix))


def _alive(pid):
    if os.name == "nt":
        # os.kill(pid, 0) terminates on Windows; query the exit code instead.
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def proc_stamp(pid):
    """A running process's identity: its pid plus creation time, so a reused pid does not match.
    None when no such process runs."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32")
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            times = [wintypes.FILETIME() for _ in range(4)]
            k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            k.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
            if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            if not k.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
                return None
            return "%d.%d" % (times[0].dwHighDateTime, times[0].dwLowDateTime)
        finally:
            k.CloseHandle.argtypes = (wintypes.HANDLE,)
            k.CloseHandle(h)
    try:
        with open("/proc/%d/stat" % pid, encoding="ascii", errors="replace") as f:
            fields = f.read().rpartition(")")[2].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        pass
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip() or None


def _kill_tree(pid, hard=False):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=0x08000000)  # CREATE_NO_WINDOW
    else:
        import signal
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL if hard else signal.SIGTERM)
        except OSError:
            pass


def detach(run_dir, config_path, stage="full"):
    """Start the sweep as a process no tool call or agent turn owns; return its pid.
    A prior sweep still alive for this run is killed with its tree first: two test
    swarms on one database and one build output is the failure this exists to avoid."""
    json_path, pid_path, _ = _paths(run_dir, stage)
    if os.path.exists(pid_path):
        with open(pid_path, encoding="utf-8") as f:
            old = f.read().strip()
        if old.isdigit() and _alive(int(old)):
            _kill_tree(int(old))
    for p in (json_path, pid_path):
        if os.path.exists(p):
            os.remove(p)
    args = [sys.executable, os.path.abspath(__file__), "--run-dir", run_dir,
            "--config", config_path, "--stage", stage]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
          "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x8 | 0x200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    pid = subprocess.Popen(args, **kw).pid
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(pid))
    return pid


def wait(run_dir, stage="full", budget=240, poll=5):
    """Return (exit_code, dict): 0 verdict, 2 sweep died, 3 still running."""
    json_path, pid_path, log_path = _paths(run_dir, stage)
    if not os.path.exists(pid_path):
        return 2, {"state": "died", "reason": "no pid file -- was --detach run?"}
    with open(pid_path, encoding="utf-8") as f:
        pid = int(f.read().strip())
    deadline = time.monotonic() + budget
    while True:
        if os.path.exists(json_path):
            with open(json_path, encoding="utf-8") as f:
                out = json.load(f)
            out["state"] = "done"
            return 0, out
        if not _alive(pid):
            out = {"pass": False, "stage": stage, "state": "died", "pid": pid,
                   "reason": "sweep process ended without writing a verdict",
                   "results": [], "log": log_path.replace("\\", "/"), "tree_hash": None}
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(out, f, indent=2)
            return 2, out
        if time.monotonic() >= deadline:
            return 3, {"state": "running", "pid": pid, "log": log_path.replace("\\", "/")}
        time.sleep(poll)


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

        # wave mode: only WF_WAVE_MODE=1 drops the wave_mode_skip entries, from every stage,
        # and the verdict names them apart from the results.
        write_cfg({"verify_commands": ["echo build", "echo release", "echo test"],
                   "verify_final_commands": ["echo smoke"],
                   "wave_mode_skip": ["echo release", "echo smoke"],
                   "verify_teardown": ["echo bye"]})
        saved = os.environ.pop("WF_WAVE_MODE", None)
        try:
            for value in (None, "0", "true"):
                if value is None:
                    os.environ.pop("WF_WAVE_MODE", None)
                else:
                    os.environ["WF_WAVE_MODE"] = value
                r = sweep(td, cfgp)
                assert [x["cmd"] for x in r["results"]] == \
                    ["echo build", "echo release", "echo test", "echo bye"], (value, r)
                assert r["wave_mode_skipped"] == [], (value, r)
            os.environ["WF_WAVE_MODE"] = "1"
            r = sweep(td, cfgp)
            assert r["pass"] is True and r["tree_hash"] is not None, r
            assert [x["cmd"] for x in r["results"]] == ["echo build", "echo test", "echo bye"], r
            assert r["wave_mode_skipped"] == ["echo release"], r
            log = open(os.path.join(td, "verify.log"), encoding="utf-8").read()
            assert "=== echo release" not in log and "=== echo test" in log
            with open(os.path.join(td, "verify.json"), encoding="utf-8") as f:
                assert json.load(f)["wave_mode_skipped"] == ["echo release"]
            # a stage whose every entry is skipped is an empty sweep: it passes.
            r = sweep(td, cfgp, stage="final")
            assert r["pass"] is True and r["wave_mode_skipped"] == ["echo smoke"], r
            assert [x["cmd"] for x in r["results"]] == ["echo bye"], r
            # the detached process inherits the switch.
            detach(td, cfgp)
            code, out = wait(td, budget=30, poll=0.2)
            assert code == 0 and out["wave_mode_skipped"] == ["echo release"], out
        finally:
            os.environ.pop("WF_WAVE_MODE", None)
            if saved is not None:
                os.environ["WF_WAVE_MODE"] = saved

        # detach: the sweep outlives the launcher; wait collects the verdict and clears
        # the stale one first.
        write_cfg({"verify_commands": ["sleep 2", "echo late"]})
        detach(td, cfgp)
        assert not os.path.exists(os.path.join(td, "verify.json")), "detach clears the stale verdict"
        code, out = wait(td, budget=1, poll=0.2)
        assert code == 3 and out["state"] == "running", out
        code, out = wait(td, budget=30, poll=0.2)
        assert code == 0 and out["pass"] is True and out["state"] == "done", out
        assert "late" in open(os.path.join(td, "verify.log"), encoding="utf-8").read()

        # a sweep that dies without a verdict gets a red one written for it.
        dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                              capture_output=True, text=True, check=True).stdout.strip()
        os.remove(os.path.join(td, "verify.json"))
        with open(os.path.join(td, "verify.pid"), "w", encoding="utf-8") as f:
            f.write(dead)
        code, out = wait(td, budget=5, poll=0.2)
        assert code == 2 and out["state"] == "died" and out["pass"] is False, out
        with open(os.path.join(td, "verify.json"), encoding="utf-8") as f:
            assert json.load(f)["pass"] is False

        # a second detach on the same run kills the live first sweep instead of
        # running two side by side.
        write_cfg({"verify_commands": ["sleep 30"]})
        first = detach(td, cfgp)
        write_cfg({"verify_commands": ["echo second"]})
        second = detach(td, cfgp)
        time.sleep(1)
        assert first != second and not _alive(first), "the prior sweep must be dead"
        code, out = wait(td, budget=30, poll=0.2)
        assert code == 0 and out["results"][0]["cmd"] == "echo second", out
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
    ap.add_argument("--detach", action="store_true",
                    help="start the sweep detached, then wait up to --budget for it")
    ap.add_argument("--wait", action="store_true", help="wait on a detached sweep")
    ap.add_argument("--budget", type=int, default=240,
                    help="seconds a --detach/--wait call may block (under the 5m "
                         "prompt-cache TTL, so a polling agent's cache stays warm)")
    a = ap.parse_args(argv)
    if a.detach or a.wait:
        if a.detach:
            detach(a.run_dir, a.config, a.stage)
        code, out = wait(a.run_dir, a.stage, a.budget)
        print(json.dumps(out, indent=2))
        sys.exit(code)
    print(json.dumps(sweep(a.run_dir, a.config, a.log_name, a.stage), indent=2))


if __name__ == "__main__":
    main()
