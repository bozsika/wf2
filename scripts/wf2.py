#!/usr/bin/env python3
"""wf2 driver: scripts own bookkeeping and verification, models own judgement.

  wf2.py run <spec> [--tier simple|task|large] [--no-review] [--no-commit] [--no-ticket]
  wf2.py resume <run-dir>      continue a capped or stopped run, or a batch
  wf2.py batch <specs...> [--slots N]    specs ordered into waves, tasks and epics, on a slot pool
  wf2.py batch add <specs...> [--first]  join specs to the running (or latest) batch
  wf2.py slot add <path>       seed a worktree as a slot
  wf2.py test [--class C]...   an agent's inner loop: build under build.lock, run the tree's
                               changed test classes and the named ones
  wf2.py build-host            build the host project under build.lock (config test.host_build)
  wf2.py gate [--changed f]... [--class C]...   the proportional gate
  wf2.py sweep                 the full regression sweep, smoke first
  wf2.py ticket <record> --ids I... [--journal F] [--hold L]   transition tickets and post the gap
                               comment of a record; a journal makes a repeat skip what already ran
  wf2.py writeback             turn the collected lessons into KB docs
  wf2.py --selftest

Everything project-specific comes from the `wf2` key of .claude/wf/config.json. Workers are
`claude -p` sessions with the prompt on stdin (--allowedTools is variadic and would swallow a
positional prompt). Python 3 stdlib only."""
import argparse
import contextlib
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(os.path.dirname(SCRIPTS), "prompts")
sys.path.insert(0, SCRIPTS)
import kb_retrieve  # noqa: E402
import wf_cost  # noqa: E402
import wf_manifest  # noqa: E402
import wf_tree  # noqa: E402
import wf_verify  # noqa: E402
import wf2_hooks  # noqa: E402

CONFIG = ".claude/wf/config.json"
LESSONS = ".claude/wf/lessons.jsonl"
# The whole built-in tool set of a worker, not only what it may use unasked: every schema left
# out, like the skill listing, is context no worker call has to carry. ToolSearch stays in: without
# it the MCP servers' schemas load in full instead of by name.
TOOLS = ["Read", "Edit", "Write", "Grep", "Glob", "Bash", "Agent", "ToolSearch"]
BUILD_CMD = re.compile(r"\bdotnet\s+build\b")
CHANGED_ARGS_LIMIT = 20000  # Under Windows' 32 KB command line, with room for the runner's own words.
# Credentials outranking the subscription login would bill the workers elsewhere.
BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID")
STRIP_ENV = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_AGENT_SDK_VERSION") + BILLING_ENV
HIDDEN = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW
AGENT_KILL_WAIT_S = 5
DEFAULTS = {
    "claude_cmd": None,
    "permission_mode": "auto",
    "agent_timeout_s": 4 * 3600,
    # `advisor`: false takes the advisor tool away from the role's sessions; true leaves whatever
    # the user's settings give a worker. Off is enforced; how often an on role calls it is not.
    "agents": {
        "retrieve": {"model": "haiku", "effort": "medium", "advisor": False},
        "plan": {"model": "opus", "effort": "medium", "advisor": True},
        "build": {"model": "opus", "effort": "medium", "advisor": True},
        "fix": {"model": "opus", "effort": "medium", "advisor": False},
        "review": {"model": "opus", "effort": "medium", "advisor": True},
        "comment": {"model": "haiku", "effort": "medium", "advisor": False},
        "writeback": {"model": "sonnet", "effort": "medium", "advisor": False},
        "decompose": {"model": "opus", "effort": "medium", "advisor": True},
        "merge": {"model": "opus", "effort": "medium", "advisor": False},
        "spec": {"model": "sonnet", "effort": "medium", "advisor": False},
        "drive": {"model": "sonnet", "effort": "medium", "advisor": False},
        "order": {"model": "opus", "effort": "medium", "advisor": False},
    },
    # Rounds per agent; 0 records only. Hard ceiling is twice the cap, or `uncapped_ceiling`.
    "caps": {"plan": 0, "build": 0, "fix": 0, "review": 0, "review_delta": 0, "decompose": 40, "merge": 0, "order": 40},
    "uncapped_ceiling": 500,
    "max_fix_attempts": 2,
    "brief": {"command": None, "max_bytes": 50000},
    "gate": {"always": [], "build": None, "by_path": [], "tests": None, "drive": None,
             "teardown": [], "sweep": [], "class_check": None, "tests_after_fix": None, "dirty_exempt": []},
    # `build` may take {args}, the same `--class` list `run` gets, to build only what they need.
    # `notice`: a regex; the test log lines it matches come back to the agent after every run.
    "test": {"build": None, "run": None, "host_build": None, "notice": None},
    # `drive`: an epic's subtasks leave their browser checks to one drive agent on the merged tree,
    # which runs `gate.drive`. `drive_docs`: the docs that agent reads before authoring its spec.
    # `spec_check`: an epic of at least `min_epic_bytes` whose subtask specs each carry, on average, more
    # than `max_shared` of the epic on top of their own slice has its decompose asked to trim them.
    # `sizing`: `areas` maps the kinds of work a project tells apart to what each covers; a subtask in
    # more than `max_areas` of them, or with more than `max_seams` `extend` seams, has its decompose
    # asked to split it. With no areas the seam count alone sizes a subtask. A decompose gets one such
    # follow-up, the split before the trim.
    "epic": {"drive": False, "drive_docs": [], "spec_check": {"min_epic_bytes": 30000, "max_shared": 0.2},
             "sizing": {"areas": {}, "max_areas": 2, "max_seams": 10}},
    "test_command": "scoped",
    "test_next": {},
    # `state` prints a ticket's current state on its last line; `transition` then runs only if that
    # matches the `move_from` regex, so a repeat or a ticket a human advanced stays put. Both or neither.
    "ticket": {"transition": None, "comment_instruction": None, "state": None, "move_from": None, "timeout_s": 300},
    "review": {"checklist": None, "edit_only": r"^tests/|\.Tests/", "test_only_skip_lines": 40},
    "path_triggers": True,
    "tier": {"large_extract_bytes": 15000, "large_criteria": 12},
    # `defs`: {path, branch, database, port}. `seed.copy`: paths a checkout lacks because git does not
    # track them; `seed.files`: path -> template with {database} {port} {name} {path}.
    "slots": {"integration": None, "default": 2, "defs": [],
              "seed": {"copy": [], "files": {}, "build": None, "database": "{name}", "port_base": None, "port_skip": []}},
    "queue": {"spec_path": ".claude/wf/specs/{id}.md"},
    # Lines from both sides are kept for these paths at a merge; no agent needed.
    "merge": {"union": [LESSONS]},
    # [from_hour, to_hour] local time a sweep does not start in.
    "locks": {"sweep_quiet_hours": None},
}


class Stop(Exception):
    """The run cannot go on by itself: `status` is the manifest status, `why` the report line."""

    def __init__(self, status, why):
        super().__init__(why)
        self.status, self.why = status, why


def merged(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merged(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path=CONFIG):
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    out = merged(DEFAULTS, cfg.get("wf2"))
    # `test_command` picks the runner. "scoped" (default) uses the top-level `test` and `gate` blocks;
    # "test" overlays the `test_next` block on them, e.g. {"test_next": {"test": {...}, "gate": {...}}}.
    if out["test_command"] == "test":
        out = merged(out, out["test_next"])
    out["kb_dir"] = cfg.get("kb_dir", ".claude/kb")
    out["archive_dir"] = cfg.get("archive_dir")
    out["spec_source"] = cfg.get("spec_source")
    return out


def claude_cmd(cfg):
    if cfg.get("claude_cmd"):
        return shlex.split(cfg["claude_cmd"])
    found = shutil.which("claude")
    if found:
        return [found]
    # The VS Code extension ships its CLI under a version-stamped path, not on PATH.
    pattern = os.path.expanduser("~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude*")
    hits = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if not hits:
        raise SystemExit("wf2: no claude CLI found; set wf2.claude_cmd in %s" % CONFIG)
    return [hits[0]]


def worker_env(extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_") and k not in STRIP_ENV}
    env.update(extra)
    return env


def setting_sources(cwd=None):
    """The `--setting-sources` value leaving out each settings file that sets `apiKeyHelper` or a
    billing variable, or None when none does. A settings file cannot be stripped like the environment,
    and whether a higher level can null the key is undocumented; leaving the file out is documented."""
    files = {"user": os.path.expanduser("~/.claude/settings.json"),
             "project": os.path.join(cwd or ".", ".claude", "settings.json"),
             "local": os.path.join(cwd or ".", ".claude", "settings.local.json")}
    keep = []
    for source, path in files.items():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            keep.append(source)
            continue
        env = data.get("env") or {}
        if "apiKeyHelper" not in data and not any(k in env for k in BILLING_ENV):
            keep.append(source)
    return ",".join(keep) if len(keep) < len(files) else None


# ---------------------------------------------------------------- locks
LOCK_BYTE = 1 << 30  # Windows locks are mandatory: past EOF, so the pid at the start stays readable.


def lock_dir():
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], capture_output=True, text=True, **HIDDEN).stdout.strip()
    path = os.path.abspath(os.path.join(common or ".", "wf2-locks"))
    os.makedirs(path, exist_ok=True)
    return path


def poll_seconds():
    return float(os.environ.get("WF2_POLL_S", "2"))


def _os_lock(fd):
    """Take the OS lock on `fd` without waiting; OSError when another handle holds it. The OS drops it
    when the holder dies, whatever way, so a stale holder cannot exist and no two can hold it. A pid
    file cannot promise that: a reused pid never clears, and two takers of a dead pid can both win."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, LOCK_BYTE, 0)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _open_lock(path):
    return os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0))


_this_thread = threading.local()


def _write_holder(entry):
    """First line the holder's pid, then one `pid stamp` per child running under this lock."""
    fd = entry["fd"]
    os.lseek(fd, 0, 0)
    os.ftruncate(fd, 0)
    os.write(fd, "\n".join([str(os.getpid())] + ["%d %s" % kv for kv in entry["kids"].items()]).encode())


def _orphans(fd):
    """Children a dead holder recorded on this lock file that still run. Read with the OS lock taken:
    only a holder that died leaves records behind, and its work is still going while they live."""
    os.lseek(fd, 0, 0)
    lines = os.read(fd, 65536).decode("ascii", "replace").splitlines()
    pids = []
    for ln in lines[1:]:
        pid, _, stamp = ln.partition(" ")
        if pid.isdigit() and wf_verify.proc_stamp(int(pid)) == stamp:
            pids.append(int(pid))
    return pids


@contextlib.contextmanager
def lock(name, poll_s=None):
    """A named lock shared by every worktree of the repo, in the common git dir. Yields the seconds
    spent waiting. While it waits it holds a `<name>.wait.*` marker, which is how a sweep sees a queue.
    The lock file names its holder's pid and running children while held; a dead holder's live child
    keeps the lock taken until it exits."""
    poll_s = poll_seconds() if poll_s is None else poll_s
    fd = _open_lock(os.path.join(lock_dir(), name + ".lock"))
    t0 = time.monotonic()
    marker = None
    stack = _this_thread.__dict__.setdefault("held", [])
    entry = None
    try:
        while True:
            try:
                _os_lock(fd)
                break
            except OSError:
                marker = marker or _queue_marker(name)
                time.sleep(poll_s)
        while _orphans(fd):
            marker = marker or _queue_marker(name)
            time.sleep(poll_s)
        entry = {"fd": fd, "kids": {}}
        _write_holder(entry)
        stack.append(entry)
        waited = round(time.monotonic() - t0, 1)
        if marker:
            _drop_marker(marker)
            marker = None
        yield waited
    finally:
        if entry in stack:
            stack.remove(entry)
        if marker:
            _drop_marker(marker)
        if entry:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
        os.close(fd)


@contextlib.contextmanager
def track_child(pid):
    """Record `pid` on every lock this thread holds for as long as the block runs: a killed holder's
    child may outlive it, and the work it does is what the lock protects."""
    entries = list(_this_thread.__dict__.get("held", ()))
    stamp = wf_verify.proc_stamp(pid)
    for entry in entries if stamp else ():
        entry["kids"][pid] = stamp
        _write_holder(entry)
    try:
        yield
    finally:
        for entry in entries if stamp else ():
            del entry["kids"][pid]
            _write_holder(entry)


wf_verify.track_child = track_child


@contextlib.contextmanager
def claim(names):
    """Take the named locks for the block without waiting, in one process-lifetime hold that outlasts
    any child. Yields the first name someone else holds, with none of them kept, or None."""
    fds, busy = [], None
    for name in names:
        fd = _open_lock(os.path.join(lock_dir(), name + ".lock"))
        try:
            _os_lock(fd)
            fds.append(fd)
        except OSError:
            os.close(fd)
            busy = name
            break
    if busy:
        while fds:
            os.close(fds.pop())
    try:
        yield busy
    finally:
        for fd in fds:
            os.close(fd)


def lock_pids(name):
    """Every pid the named lock's file records, for a message naming what a wait is on."""
    with contextlib.suppress(OSError):
        with open(os.path.join(lock_dir(), name + ".lock"), encoding="ascii", errors="replace") as f:
            return [int(ln.split()[0]) for ln in f.read().splitlines() if ln.split() and ln.split()[0].isdigit()]
    return []


def _queue_marker(name):
    """The waiter's marker, or None for now: `queued` probes a marker by locking it, and one probing
    right after the create takes the lock first. The waiter's next poll tries again."""
    path = os.path.join(lock_dir(), "%s.wait.%d.%d" % (name, os.getpid(), threading.get_ident()))
    fd = _open_lock(path)
    try:
        _os_lock(fd)
    except OSError:
        os.close(fd)
        return None
    return fd, path


def _drop_marker(marker):
    fd, path = marker
    os.close(fd)
    with contextlib.suppress(OSError):
        os.remove(path)


def held(name):
    """Whether a live process holds the named lock right now, or a dead holder's child still runs."""
    path = os.path.join(lock_dir(), name + ".lock")
    if not os.path.exists(path):
        return False
    fd = _open_lock(path)
    try:
        _os_lock(fd)
        return bool(_orphans(fd))
    except OSError:
        return True
    finally:
        os.close(fd)


def held_locks():
    return sorted(n for n in os.listdir(lock_dir()) if n.endswith(".lock") and held(n[:-5]))


def queued(name):
    """Whether a live process waits for the named lock. A dead waiter's marker is cleared."""
    for path in glob.glob(os.path.join(lock_dir(), name + ".wait.*")):
        try:
            fd = _open_lock(path)
        except OSError:
            continue
        try:
            _os_lock(fd)
        except OSError:
            os.close(fd)
            return True
        os.close(fd)
        with contextlib.suppress(OSError):
            os.remove(path)
    return False


def in_quiet_hours(window, hour):
    if not window:
        return False
    start, end = window
    return start <= hour < end if start <= end else hour >= start or hour < end


@contextlib.contextmanager
def sweep_lock(cfg, poll_s=None):
    """sweep.lock, then gate.lock for the whole sweep. It holds back while a gate is queued or in the
    configured quiet hours: a sweep saturates the box and would stall every gate behind it."""
    poll_s = poll_seconds() if poll_s is None else poll_s
    t0 = time.monotonic()
    with lock("sweep", poll_s):
        while queued("gate") or in_quiet_hours(cfg["locks"]["sweep_quiet_hours"], time.localtime().tm_hour):
            time.sleep(poll_s)
        with lock("gate", poll_s):
            yield round(time.monotonic() - t0, 1)


# ---------------------------------------------------------------- worker sessions
def settings_file(run_dir, role, advisor=True):
    """The role's `--settings` file: the hooks, and for a role without the advisor an empty
    `advisorModel`, which takes the tool away. An absent key leaves the user's setting in force,
    and null does not remove the tool. One file per role, so two roles of a run never share one."""
    hook = 'python "%s"' % os.path.join(SCRIPTS, "wf2_hooks.py").replace("\\", "/")
    settings = {"hooks": {
        "PreToolUse": [{"hooks": [{"type": "command", "command": hook + " pre"}]}],
        "PostToolUse": [{"matcher": "Edit|Write|Bash|PowerShell", "hooks": [{"type": "command", "command": hook + " post"}]}],
    }}
    if not advisor:
        settings["advisorModel"] = ""
    path = os.path.join(run_dir, "worker-settings-%s.json" % role)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f)
    return path


def find_transcript(session_id):
    hits = glob.glob(os.path.join(os.path.expanduser("~/.claude/projects"), "*", session_id + ".jsonl"))
    return hits[0] if hits else None


def agent_process(argv, prompt, raw_path, env, cwd, timeout):
    """Run one agent to its exit or its hard limit; (exit code, stderr), -1 and "timeout" at the limit,
    with its process tree killed. Files instead of pipes: a grandchild that outlives the agent cannot
    hold the driver on a pipe it inherited."""
    kw = dict(HIDDEN) if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stderr, open(raw_path, "wb") as stdout:
        stdin.write(prompt.encode("utf-8"))
        stdin.seek(0)
        p = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr, env=env, cwd=cwd, **kw)
        try:
            with track_child(p.pid):
                try:
                    code, err = p.wait(timeout=timeout), None
                except subprocess.TimeoutExpired:
                    wf_verify._kill_tree(p.pid)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p.wait(timeout=AGENT_KILL_WAIT_S)
                    code, err = -1, "timeout"
                    wf_verify._kill_tree(p.pid, hard=True)
                    p.kill()
        except BaseException:
            wf_verify._kill_tree(p.pid, hard=True)
            raise
        if err is None:
            stderr.seek(0)
            err = stderr.read().decode("utf-8", "replace")
    return code, err


def agent_json(raw):
    """The agent's result object. A straggler holding the output file may append after it; the first
    JSON value is the agent's."""
    try:
        out, _ = json.JSONDecoder().raw_decode(raw.lstrip())
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def run_agent(cfg, run_dir, role, prompt, cap=0, resume=None, env_extra=None, phase=None, attempt=1, cwd=None):
    """One `claude -p` session. Returns result text plus usage; `capped` when the soft cap fired
    or the ceiling ended it. Recorded on the phase's manifest record. `cwd` is the checkout it works in."""
    agent = cfg["agents"][role]
    transcript_before = 0
    if resume:
        path = find_transcript(resume)
        transcript_before = wf2_hooks.rounds_done(path, None) if path else 0
    ceiling = (cap * 2 if cap else cfg["uncapped_ceiling"]) + transcript_before
    argv = claude_cmd(cfg) + ["-p", "--output-format", "json", "--model", agent["model"],
                              "--effort", agent["effort"], "--permission-mode", cfg["permission_mode"],
                              "--settings", settings_file(run_dir, role, agent.get("advisor", True)),
                              "--max-turns", str(ceiling)]
    sources = setting_sources(cwd)
    if sources is not None:
        argv += ["--setting-sources", sources]
    argv += ["--disable-slash-commands", "--tools", ",".join(TOOLS), "--allowedTools"] + TOOLS
    if resume:
        argv += ["--resume", resume]
    env = worker_env({"WF2_RUN": os.path.abspath(run_dir), "WF2_ROLE": role,
                      "WF2_SOFT_CAP": str(cap + transcript_before if cap else 0)})
    table = os.path.join(run_dir, "kb-paths.json")
    if cfg["path_triggers"] and os.path.exists(table):
        env["WF2_KB_PATHS"] = os.path.abspath(table)
    env.update(env_extra or {})
    marker = os.path.join(run_dir, "capped-%s" % role)
    with contextlib.suppress(OSError):
        os.remove(marker)
    t0 = time.monotonic()
    seq = len(glob.glob(os.path.join(run_dir, "agent-%s-*.json" % role))) + 1
    raw_path = os.path.join(run_dir, "agent-%s-%d.json" % (role, seq))
    code, err = agent_process(argv, prompt, raw_path, env, cwd, cfg["agent_timeout_s"])
    with open(raw_path, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    out = agent_json(raw)
    session = out.get("session_id") or resume
    subtype = out.get("subtype")
    usage = {}
    path = find_transcript(session) if session else None
    if path:
        usage = wf_cost.session_usage(path)
        usage["rounds"] = wf2_hooks.rounds_done(path, None)
    res = {"role": role, "session_id": session, "subtype": subtype, "exit": code,
           "result": out.get("result") or "", "cost_usd": out.get("total_cost_usd"),
           "num_turns": out.get("num_turns"), "wall_s": round(time.monotonic() - t0),
           "capped": subtype == "error_max_turns" or os.path.exists(marker) or code == -1,
           "stderr": (err or "")[-400:], **usage}
    if phase:
        record(run_dir, phase, attempt, res)
    return res


def session_record(res):
    """What a phase record keeps of one agent session."""
    return {k: res.get(k) for k in (
        "role", "session_id", "subtype", "rounds", "api_calls", "peak_ctx", "cache_read", "output",
        "cost_usd", "num_turns", "wall_s", "capped") + wf_cost.SESSION_KEYS}


def record(run_dir, phase, attempt, res):
    """Agent figures on the phase's last record, so metrics keep working from the manifest."""
    m = wf_manifest.load(run_dir)
    recs = [p for p in m["phases"] if p["phase"] == phase and p["attempt"] == attempt]
    if recs:
        rec = recs[-1]
        rec["sessions"] = rec.get("sessions", []) + [session_record(res)]
        if res.get("peak_ctx") is not None:
            rec["agent_tokens"] = max(rec.get("agent_tokens") or 0, res["peak_ctx"])
        wf_manifest.save(run_dir, m)


def mf(*args):
    with contextlib.redirect_stdout(open(os.devnull, "w")):
        wf_manifest.main(list(args))


def prompt_text(name, **fields):
    with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
        return f.read().format(**fields)


# ---------------------------------------------------------------- return parsing
def parse_return(text):
    """The build/fix return shape; status None when the agent returned no such shape."""
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip() != "```"]
    while lines and not lines[0].strip():
        lines.pop(0)
    out = {"status": None, "subject": "", "summary": [], "tests": [], "gaps": [], "manual": [], "question": ""}
    if not lines:
        return out
    first = lines[0].strip()
    if first.startswith("BLOCKED"):
        out["status"] = "BLOCKED"
        out["question"] = first.partition(":")[2].strip() or "\n".join(lines[1:]).strip()
        return out
    if first != "DONE":
        return out
    out["status"] = "DONE"
    section = "summary"
    for ln in lines[1:]:
        low = ln.strip().lower()
        if low.startswith("subject:"):
            out["subject"] = ln.split(":", 1)[1].strip()
        elif low.rstrip(":") in ("tests", "gaps", "manual") and low.endswith(":"):
            section = low.rstrip(":")
        elif not ln.strip():
            continue
        elif section == "summary":
            out["summary"].append(ln)
        elif ln.strip().lstrip("- ").strip().lower() not in ("", "none", "(none)"):
            out[section].append(ln.strip().lstrip("- ").strip())
    return out


def parse_findings(text):
    """The review's fenced JSON block, or None. The reviewer returns it instead of writing a file
    because a cap-deny on Write would otherwise lose the whole review."""
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    for block in reversed(blocks + [(text or "").strip()]):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("findings"), list):
            return data
    return None


def critical(findings):
    return [f for f in findings if str(f.get("severity", "")).lower() == "critical"]


# ---------------------------------------------------------------- spec shape
def spec_facts(text, filename):
    """Commit prefix, ticket ids, evidence classes and the browser-only marker from a spec."""
    ids = []
    m = re.search(r"^\*\*Ticket:\*\*\s*(.+)$", text, re.M)
    if m:
        ids = re.findall(r"[A-Z]+-\d+", m.group(1))
    prefix = "".join("[%s]" % i for i in ids)
    if not prefix:
        m = re.match(r"([A-Z]\d+)-", os.path.basename(filename))
        prefix = "[%s]" % m.group(1) if m else ""
    extra = []
    for found in re.findall(r"^gate-extra:\s*(.+)$", text, re.M):
        extra += [c.strip() for c in found.split(",") if c.strip()]
    return {"ids": ids, "prefix": prefix, "gate_extra": extra,
            "drive": bool(re.search(r"^drive:", text, re.M))}


def criteria_count(text):
    m = re.search(r"^## (?:Success criteria|Sikerkrit).*?$(.*?)(?=^## |\Z)", text, re.M | re.S | re.I)
    return len(re.findall(r"^\s*(?:[-*]|\d+\.)\s", m.group(1), re.M)) if m else 0


def choose_tier(requested, spec_text, brief_bytes, cfg):
    if requested:
        return requested
    t = cfg["tier"]
    if brief_bytes > t["large_extract_bytes"] or criteria_count(spec_text) > t["large_criteria"]:
        return "large"
    return "task"


def path_matches(path, globs):
    return any(kb_retrieve.glob_to_re(g).search(path) for g in globs)


def commit_subject(prefix, subject, limit=72):
    room = limit - len(prefix) - (1 if prefix else 0)
    if len(subject) > room:
        subject = subject[:room].rsplit(" ", 1)[0]
    return (prefix + " " + subject).strip()


# ---------------------------------------------------------------- gate
def gate_plan(cfg, changed, classes=(), run_dir=None, drive=False, scoped=False):
    """The gate's commands in order: checks, build, path-triggered ones (the host boots slowly right
    after a sharded run, so before the tests), drive, tests. `scoped` swaps in gate.tests_after_fix
    when the config has one."""
    g = cfg["gate"]
    steps = [("check", c) for c in g["always"]]
    if g["build"]:
        steps.append(("build", g["build"]))
    for rule in g["by_path"]:
        if any(path_matches(p, rule["globs"]) for p in changed):
            steps += [("boot", c) for c in rule["commands"]]
    if drive and g["drive"]:
        steps.append(("drive", g["drive"].format(run=run_dir or ".")))
    tests = (g.get("tests_after_fix") if scoped else None) or g["tests"]
    if tests:
        batches = changed_batches(changed)
        batches[-1] = (batches[-1] + " " + " ".join("--class %s" % shlex.quote(c) for c in classes)).strip()
        steps += [("tests", tests.format(args=args)) for args in batches]
    return steps


def changed_batches(changed):
    """`--changed` arguments, one string per test command. A list past the command line limit becomes
    several commands, not a shorter list: any changed path may be what selects a test project."""
    batches = [""]
    for p in changed:
        arg = "--changed %s" % shlex.quote(p)
        if batches[-1] and len(batches[-1]) + len(arg) + 1 > CHANGED_ARGS_LIMIT:
            batches.append("")
        batches[-1] = (batches[-1] + " " + arg).strip()
    return batches


def run_gate(cfg, changed, classes=(), run_dir=".", log_name="gate.log", drive=False, scoped=False):
    """Fail-fast under gate.lock, the build under build.lock too, teardown on every path."""
    log = os.path.join(run_dir, log_name)
    open(log, "w", encoding="utf-8").close()
    t0 = time.monotonic()
    results, ok, wait = [], True, 0.0
    env = {"WF2_RUN": os.path.abspath(run_dir)}
    if drive and not os.path.exists(os.path.join(run_dir, "drive-spec.json")):
        return {"pass": False, "failed": "drive", "results": [], "log": log, "queue_wait_s": 0, "wall_s": 0,
                "reason": "the spec marks a browser-only symptom and the run left no drive-spec.json"}
    with lock("gate") as waited:
        wait += waited
        try:
            for kind, cmd in gate_plan(cfg, changed, classes, run_dir, drive, scoped):
                if kind == "build":
                    with lock("build") as w:
                        wait += w
                        res = wf_verify.run_cmd(cmd, log, env=env)
                else:
                    res = wf_verify.run_cmd(cmd, log, env=env)
                res["kind"] = kind
                results.append(res)
                if res["exit"] != 0:
                    ok = False
                    break
        finally:
            for cmd in cfg["gate"]["teardown"]:
                wf_verify.run_cmd(cmd, log, env=env)
    failed = next((r["kind"] for r in results if r["exit"] != 0), None)
    return {"pass": ok, "failed": failed, "results": results, "log": log,
            "queue_wait_s": round(wait, 1), "wall_s": round(time.monotonic() - t0)}


def log_tail(path, lines=60):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def lesson(kind, run, text):
    os.makedirs(os.path.dirname(LESSONS), exist_ok=True)
    with open(LESSONS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "run": run, "text": text, "at": wf_manifest.now()}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- run state
def state_path(run_dir):
    return os.path.join(run_dir, "state.json")


def load_state(run_dir):
    with open(state_path(run_dir), encoding="utf-8") as f:
        return json.load(f)


def save_state(run_dir, st):
    with open(state_path(run_dir), "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, ensure_ascii=False)


def changed_files(run_dir):
    return wf_tree.compute_changed(run_dir)["changed"]


def file_hashes(paths):
    out = {}
    for p in paths:
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out[p] = hashlib.sha256(f.read()).hexdigest()
    return out


def untracked_lines(paths):
    """{path: line count} of the paths git does not track yet; `git diff HEAD` is blind to them."""
    r = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard", "--"] + paths,
                       capture_output=True, text=True, encoding="utf-8")
    out = {}
    for p in filter(None, r.stdout.split("\0")):
        with open(p, "rb") as f:
            out[p] = f.read().count(b"\n")
    return out


def diff_lines(paths):
    r = subprocess.run(["git", "diff", "HEAD", "--numstat", "--"] + paths, capture_output=True, text=True)
    total = sum(untracked_lines(paths).values())
    for ln in r.stdout.splitlines():
        a, d, _ = ln.split("\t", 2)
        total += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    return total


def diffstat(paths):
    stat = subprocess.run(["git", "diff", "HEAD", "--stat", "--"] + paths, capture_output=True, text=True).stdout
    new = "".join(" %s | %d lines, new\n" % kv for kv in untracked_lines(paths).items())
    return (stat + new) or "\n".join(paths)


def test_command():
    return 'python "%s" test (foreground Bash call, 600000 ms timeout)' % os.path.join(SCRIPTS, "wf2.py").replace("\\", "/")


def host_build_note(cfg):
    """The prompt line telling a build agent how to rebuild the host before a drive; empty when
    the project configures no host build."""
    if not cfg["test"]["host_build"]:
        return ""
    return ('- **Before a drive** that follows a product edit, run `python "%s" build-host` (foreground, '
            "600000 ms timeout): the test build leaves the host binaries stale."
            % os.path.join(SCRIPTS, "wf2.py").replace("\\", "/"))


# ---------------------------------------------------------------- steps
def setup(cfg, a):
    with open(a.spec, encoding="utf-8") as f:
        text = f.read()
    args = ["setup", "--workflow", "simple" if a.tier == "simple" else "task", "--spec", a.spec]
    if getattr(a, "run_id", None):
        args += ["--run-dir", ".claude/wf/runs/" + a.run_id, "--id", a.run_id]
    run_dir = json.loads(_capture(wf_manifest.main, args))["run_dir"]
    facts = spec_facts(text, a.spec)
    if getattr(a, "prefix", None):
        facts["prefix"] = a.prefix
    st = dict(facts, spec=a.spec, step="retrieve", tier=None, build={}, fix_attempts=0, review_done=False,
              findings=[], reviewer_tests={}, no_review=a.no_review, no_commit=a.no_commit, no_ticket=a.no_ticket)
    brief = os.path.join(run_dir, "brief.md")
    spec_copy = os.path.join(run_dir, "spec.md")
    if cfg["brief"]["command"]:
        cmd = cfg["brief"]["command"].format(spec=shlex.quote(spec_copy), out=shlex.quote(brief))
        res = wf_verify.run_cmd(cmd, os.path.join(run_dir, "setup.log"))
        if res["exit"] != 0:
            raise Stop("skipped", "brief command failed; see %s/setup.log" % run_dir)
    else:
        shutil.copyfile(spec_copy, brief)
    size = os.path.getsize(brief)
    if size > cfg["brief"]["max_bytes"]:
        raise Stop("skipped", "the brief is %d bytes, over %d: decompose first" % (size, cfg["brief"]["max_bytes"]))
    if getattr(a, "notes", None):
        with open(a.notes, encoding="utf-8") as f, open(brief, "a", encoding="utf-8") as out:
            out.write("\n" + f.read())
    st["tier"] = choose_tier(a.tier, text, size, cfg)
    st["brief_bytes"] = size
    write_kb_table(cfg, run_dir)
    save_state(run_dir, st)
    return run_dir, st


def _capture(fn, args, *call):
    """stdout of fn(args), or of fn(*call) when args is None."""
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*call) if args is None else fn(args)
    return buf.getvalue()


def write_kb_table(cfg, run_dir):
    """Path-trigger table for the edit-time hook; docs flagged broad never fire."""
    rows = []
    for fp in glob.glob(os.path.join(cfg["kb_dir"], "**", "*.md"), recursive=True):
        with open(fp, encoding="utf-8", errors="replace") as f:
            meta, _ = kb_retrieve.parse_frontmatter(f.read())
        globs = ((meta or {}).get("triggers") or {}).get("paths") if meta else None
        if globs and not kb_retrieve.is_broad(meta):
            rows.append({"path": kb_retrieve.norm(fp), "description": meta.get("description", ""), "globs": globs})
    with open(os.path.join(run_dir, "kb-paths.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)


def brief_doc_lines(listing):
    """Index lines as brief entries; a failure mode owning a file this run names is read in full."""
    lines = []
    for ln in listing.splitlines():
        parts = ln.split(" :: ")
        if len(parts) >= 3:
            hit = "[PATH-HIT]" in ln
            desc = parts[2].replace("[PATH-HIT]", "").strip()
            lines.append("- `%s` — %s%s" % (parts[0].strip(), desc, " **read in full**" if hit and "failure-modes" in parts[0] else ""))
    return lines


def step_retrieve(cfg, run_dir, st):
    """The one retrieval of the run: selection by judgement, its list appended to the brief. The
    index rides in the prompt: as a file it takes several range reads past the Read token cap. It is
    scoped to implement because the build agent, not a plan phase, is who the selection serves."""
    mf("phase-start", "--run-dir", run_dir, "--phase", "retrieve", "--agent", "retrieve")
    spec = "%s/spec.md" % run_dir
    index = _capture(kb_retrieve.main, ["--index", "--kb-dir", cfg["kb_dir"], "--task-file", spec, "--phase", "implement"])
    with open(os.path.join(run_dir, "brief.md"), encoding="utf-8") as f:
        task = f.read()
    res = run_agent(cfg, run_dir, "retrieve", prompt_text("retrieve.md", task=task, index=index), phase="retrieve")
    with open(os.path.join(run_dir, "kb-selection.md"), "w", encoding="utf-8") as f:
        f.write(res["result"] or "")
    docs = re.findall(r"^\s*[-*]?\s*`?([^\s`]+\.md)`?\s*$", res["result"], re.M)
    coverage = "matched" if docs else "none"
    if docs:
        mf("set-kb", "--run-dir", run_dir, "--docs", *docs, "--coverage", coverage)
    mf("phase-end", "--run-dir", run_dir, "--phase", "retrieve", "--status", "pass")
    lines = []
    if docs:
        lines = brief_doc_lines(_capture(kb_retrieve.main, ["--index", "--kb-dir", cfg["kb_dir"], "--task-file", spec, "--restrict-to", *docs]))
    block = ["", "## This run", "",
             "Commit subject prefix the driver adds: `%s`" % (st["prefix"] or "(none)")]
    if st["gate_extra"]:
        block.append("gate-extra (the gate runs these classes): %s" % ", ".join(st["gate_extra"]))
    if st["drive"]:
        block.append("drive: this spec marks a browser-only symptom. Author `%s/drive-spec.json`, run the "
                     "project's capture drive before and after the fix; the gate re-runs it and a missing "
                     "or red one fails the run." % run_dir)
    block += ["", "## KB docs selected for this run", ""] + (lines or ["(none)"]) + [""]
    with open(os.path.join(run_dir, "brief.md"), "a", encoding="utf-8") as f:
        f.write("\n".join(block))
    st["kb_docs"] = docs
    st["step"] = "plan" if st["tier"] == "large" else "build"


def step_plan(cfg, run_dir, st):
    mf("phase-start", "--run-dir", run_dir, "--phase", "plan", "--agent", "plan")
    plan = "%s/plan.md" % run_dir
    res = run_agent(cfg, run_dir, "plan", prompt_text("plan.md", brief="%s/brief.md" % run_dir, plan=plan),
                    cap=cfg["caps"]["plan"], phase="plan")
    ret = (res["result"] or "").strip()
    if ret.startswith("BLOCKED"):
        mf("phase-end", "--run-dir", run_dir, "--phase", "plan", "--status", "fail")
        raise Stop("waiting_user", ret)
    if not os.path.exists(plan):
        mf("phase-end", "--run-dir", run_dir, "--phase", "plan", "--status", "fail")
        raise Stop("capped", "the plan agent ended without writing %s (%s)" % (plan, res.get("subtype")))
    mf("phase-end", "--run-dir", run_dir, "--phase", "plan", "--status", "pass", "--artifact", "plan.md")
    with open(plan, encoding="utf-8") as f:
        body = f.read()
    # The plan is the first place the run's files are known: their owning docs join the brief.
    listing = _capture(kb_retrieve.main, ["--index", "--kb-dir", cfg["kb_dir"], "--task-file", plan, "--phase", "implement",
                                          "--exclude", *st.get("kb_docs", [])])
    owning = brief_doc_lines("\n".join(ln for ln in listing.splitlines() if "[PATH-HIT]" in ln))
    with open(os.path.join(run_dir, "brief.md"), "a", encoding="utf-8") as f:
        f.write("\n## Plan\n\n" + body + "\n")
        if owning:
            f.write("\n## KB docs owning the planned files\n\n" + "\n".join(owning) + "\n")
    st["step"] = "build"


def recover_return(cfg, run_dir, role, res, ask, phase, attempt):
    """A session that hit its ceiling or stopped short has no result: one round to get it back."""
    if res.get("session_id"):
        again = run_agent(cfg, run_dir, role, ask, resume=res["session_id"], phase=phase, attempt=attempt)
        return again
    return res


def step_build(cfg, run_dir, st):
    drive = ("- **Reproduction drive (required).** Before touching product code author `%s/drive-spec.json`, "
             "run `node tools/workflow/wf.mjs capture --spec %s/drive-spec.json --out %s/drive --drive` foreground; "
             "re-run it green after the fix.") % (run_dir, run_dir, run_dir) if st["drive"] else ""
    prompt = prompt_text("build.md", brief="%s/brief.md" % run_dir, test=test_command(), drive=drive,
                         host=host_build_note(cfg))
    attempt = st["build"].get("attempt", 0) + 1
    st["build"]["attempt"] = attempt
    mf("phase-start", "--run-dir", run_dir, "--phase", "build", "--attempt", str(attempt), "--agent", "build")
    if st["build"].get("session_id"):
        prompt = "Continue the task from where you stopped. Return the shape your first prompt asks for."
    res = run_agent(cfg, run_dir, "build", prompt, cap=cfg["caps"]["build"],
                    resume=st["build"].get("session_id"), phase="build", attempt=attempt)
    st["build"]["session_id"] = res["session_id"]
    ret = parse_return(res["result"])
    if res["capped"] and ret["status"] != "DONE":
        res2 = recover_return(cfg, run_dir, "build", res, "Return the summary now, in the shape your first prompt asks for. No tools.", "build", attempt)
        ret = parse_return(res2["result"])
    if res["capped"]:
        mf("phase-end", "--run-dir", run_dir, "--phase", "build", "--attempt", str(attempt), "--status", "fail")
        st["build"]["return"] = ret
        raise Stop("capped", "the build agent hit its budget after %s rounds; the diff is kept. "
                   "Its account: %s. Continue with `wf2.py resume %s`." % (res.get("rounds"), " ".join(ret["summary"])[:300] or "(none)", run_dir))
    if ret["status"] == "BLOCKED":
        mf("phase-end", "--run-dir", run_dir, "--phase", "build", "--attempt", str(attempt), "--status", "fail")
        raise Stop("waiting_user", "BLOCKED: %s" % ret["question"])
    if ret["status"] != "DONE":
        mf("phase-end", "--run-dir", run_dir, "--phase", "build", "--attempt", str(attempt), "--status", "fail")
        raise Stop("capped", "the build agent returned no DONE (%s, exit %s): %s" % (res.get("subtype"), res.get("exit"), (res["result"] or res["stderr"])[:300]))
    mf("phase-end", "--run-dir", run_dir, "--phase", "build", "--attempt", str(attempt), "--status", "pass")
    st["build"]["return"] = ret
    st["step"] = "gate"


def gaps_need_review(st):
    return st["tier"] == "simple" and st["build"].get("return", {}).get("gaps")


def check_gate_classes(cfg, run_dir, st):
    """A `gate-extra:` class that does not exist is a spec problem no fix agent can solve."""
    check = cfg["gate"]["class_check"]
    if not (check and st["gate_extra"]):
        return
    log = os.path.join(run_dir, "gate-classes.log")
    open(log, "w", encoding="utf-8").close()
    args = " ".join("--class %s" % shlex.quote(c) for c in st["gate_extra"])
    if wf_verify.run_cmd(check.format(args=args), log)["exit"] != 0:
        raise Stop("capped", "the spec's gate-extra names a class the tree does not have: %s. Correct the "
                   "spec's list or add the test, then `wf2.py resume %s`." % (log_tail(log, 3).strip()[-300:], run_dir))


def step_gate(cfg, run_dir, st):
    check_gate_classes(cfg, run_dir, st)
    changed = changed_files(run_dir)
    n = sum(1 for p in wf_manifest.load(run_dir)["phases"] if p["phase"] == "gate") + 1
    mf("phase-start", "--run-dir", run_dir, "--phase", "gate", "--attempt", str(n))
    # Only a fix pass runs the scoped selection, and never the last gate: a scoped pass queues one
    # full gate before review or close, so no run leaves the gate on the scoped selection.
    scoped = bool(cfg["gate"]["tests_after_fix"]) and st["fix_attempts"] > 0         and st.get("after_gate") != "close" and not st.get("full_gate")
    result = run_gate(cfg, changed, st["gate_extra"], run_dir, log_name="gate-%d.log" % n, drive=st["drive"], scoped=scoped)
    with open(os.path.join(run_dir, "gate-%d.json" % n), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    mf("phase-end", "--run-dir", run_dir, "--phase", "gate", "--attempt", str(n),
       "--status", "pass" if result["pass"] else "fail")
    m = wf_manifest.load(run_dir)
    rec = [p for p in m["phases"] if p["phase"] == "gate" and p["attempt"] == n][-1]
    rec["queue_wait_s"], rec["wall_s"] = result["queue_wait_s"], result["wall_s"]
    wf_manifest.save(run_dir, m)
    if result["pass"] and scoped:
        st["full_gate"] = True
        return
    st["full_gate"] = False
    if result["pass"]:
        st["fix_attempts"] = 0
        if gaps_need_review(st):
            st["tier"] = "task"
        st["step"] = st.get("after_gate") or ("review" if needs_review(cfg, st, changed) else "close")
        st["after_gate"] = None
        return
    with open(os.path.join(run_dir, "gate-%d-tail.md" % n), "w", encoding="utf-8") as f:
        f.write("# Gate %d failed: %s\n\n%s\n\n```\n%s```\n"
                % (n, result.get("failed"), result.get("reason") or "", log_tail(result["log"], 60)))
    lesson("gate", os.path.basename(run_dir), "%s failed: %s" % (result.get("failed"), result.get("reason") or log_tail(result["log"], 8)[-400:]))
    if st["fix_attempts"] >= cfg["max_fix_attempts"]:
        raise Stop("capped", "the gate is still red after %d fix passes (%s); see %s. Continue with `wf2.py resume %s`."
                   % (st["fix_attempts"], result.get("failed"), result["log"], run_dir))
    st["findings_file"] = result["log"]
    st["fix_source"] = "gate"
    st["gate_reason"] = result.get("reason")
    st["step"] = "fix"


def needs_review(cfg, st, changed):
    if st["no_review"] or st["tier"] == "simple":
        return False
    tests = cfg["review"]["edit_only"]
    only_tests = changed and all(re.search(tests, p) for p in changed)
    return not (only_tests and diff_lines(changed) < cfg["review"]["test_only_skip_lines"])


def step_fix(cfg, run_dir, st):
    changed = changed_files(run_dir)
    st["fix_attempts"] += 1
    # The manifest label counts every fix pass of the run; fix_attempts restarts per cause and only gates the cap.
    attempt = sum(1 for p in wf_manifest.load(run_dir)["phases"] if p["phase"] == "fix") + 1
    for x in raw_manual(st):
        st.setdefault("manual_stale", {}).setdefault(x, attempt)
    mf("phase-start", "--run-dir", run_dir, "--phase", "fix", "--attempt", str(attempt), "--agent", "fix")
    deny = os.path.join(run_dir, "reviewer-tests.json")
    guarded = dict(st["reviewer_tests"])
    env = {}
    if guarded:
        with open(deny, "w", encoding="utf-8") as f:
            json.dump(list(guarded), f)
        env["WF2_EDIT_DENY"] = os.path.abspath(deny)
    findings = st.get("findings_file")
    if st.get("gate_reason"):
        findings = "%s (%s)" % (findings, st["gate_reason"])
    template = "fix-review.md" if st.get("fix_source") == "review" else "fix.md"
    prompt = prompt_text(template, brief="%s/brief.md" % run_dir, findings=findings, diffstat=diffstat(changed), test=test_command())
    res = run_agent(cfg, run_dir, "fix", prompt, cap=cfg["caps"]["fix"], env_extra=env, phase="fix", attempt=attempt)
    ret = parse_return(res["result"])
    # The re-review is told to weigh a disputed claim and an unproducible shot; it can only do
    # that with the fix agent's own words in front of it.
    if st.get("fix_source") == "review":
        st["fix_return"] = "\n".join(ret["summary"])
    status = "pass" if ret["status"] == "DONE" and not res["capped"] else "fail"
    mf("phase-end", "--run-dir", run_dir, "--phase", "fix", "--attempt", str(attempt), "--status", status)
    if res["capped"]:
        raise Stop("capped", "the fix agent hit its budget after %s rounds; the diff is kept and the gate has not seen it. "
                   "Continue with `wf2.py resume %s`." % (res.get("rounds"), run_dir))
    if ret["status"] == "BLOCKED":
        raise Stop("waiting_user", "BLOCKED: %s" % ret["question"])
    if ret["status"] != "DONE" or res["exit"] != 0:
        raise Stop("capped", "the fix agent returned no DONE (%s, exit %s): %s; the diff is kept. Continue with `wf2.py resume %s`."
                   % (res.get("subtype"), res.get("exit"), (res["result"] or res["stderr"])[:300], run_dir))
    if file_hashes(list(guarded)) != guarded:
        raise Stop("capped", "the fix agent changed a test the reviewer edited; the diff is kept for inspection")
    st["step"] = "gate"


def review_kb_list(cfg, run_dir, st, changed):
    """The run's selected docs plus the docs owning the files the diff actually touched: phase 0
    never sees implementation-time failure modes, and the diff is where they become knowable."""
    listing = _capture(kb_retrieve.main, ["--index", "--kb-dir", cfg["kb_dir"], "--phase", "review", "--paths", *changed])
    hits = [ln.replace("[PATH-HIT]", "").strip() for ln in listing.splitlines() if "[PATH-HIT]" in ln]
    path = "%s/kb-review.md" % run_dir
    with open(path, "w", encoding="utf-8") as f:
        f.write("Selected for this run: see `## KB docs selected for this run` in `%s/brief.md`.\n\n"
                "Owning the changed files:\n%s\n" % (run_dir, "\n".join("- " + h for h in hits) or "(none)"))
    return path


def step_review(cfg, run_dir, st):
    changed = changed_files(run_dir)
    rounds = sum(1 for p in wf_manifest.load(run_dir)["phases"] if p["phase"] == "review") + 1
    mf("phase-start", "--run-dir", run_dir, "--phase", "review", "--attempt", str(rounds), "--agent", "review")
    ret = st["build"].get("return") or {}
    summary = "\n".join(ret.get("summary", []) + ["tests:"] + ret.get("tests", []) + ["gaps:"] + ret.get("gaps", []))
    delta = ""
    if rounds > 1:
        delta = ("This is a re-review of the fix for these prior findings; check only that they are cleared and "
                 "that the fix introduced nothing new. Do not re-review the rest:\n\n%s"
                 % json.dumps(st["findings"], indent=1, ensure_ascii=False))
        if st.get("fix_return"):
            delta += "\n\nThe fix agent's return:\n\n%s" % st["fix_return"]
    prompt = prompt_text("review.md", brief="%s/brief.md" % run_dir, spec="%s/spec.md" % run_dir, checklist=cfg["review"]["checklist"] or "(none)",
                         kb=review_kb_list(cfg, run_dir, st, changed), summary=summary, changed="\n".join(changed), delta=delta)
    before = file_hashes(changed)
    env = {"WF2_EDIT_ONLY": cfg["review"]["edit_only"]}
    cap = cfg["caps"]["review_delta"] if rounds > 1 else cfg["caps"]["review"]
    res = run_agent(cfg, run_dir, "review", prompt, cap=cap, env_extra=env, phase="review", attempt=rounds)
    data = parse_findings(res["result"])
    if data is None and res.get("session_id"):
        res2 = run_agent(cfg, run_dir, "review", "Return your findings now as the one fenced JSON block your first prompt asks for. No tools.",
                         resume=res["session_id"], env_extra=env, phase="review", attempt=rounds)
        data = parse_findings(res2["result"])
    if data is None:
        mf("phase-end", "--run-dir", run_dir, "--phase", "review", "--attempt", str(rounds), "--status", "fail")
        raise Stop("capped", "the review returned no findings block (%s); nothing was closed. Continue with `wf2.py resume %s`." % (res.get("subtype"), run_dir))
    findings = list(data.get("findings") or [])
    after_set = changed_files(run_dir)
    after = file_hashes(after_set)
    edited = [p for p in after_set if after.get(p) != before.get(p)]
    test_re = cfg["review"]["edit_only"]
    product = [p for p in edited if not re.search(test_re, p)]
    tests = [p for p in edited if re.search(test_re, p)]
    for p in product:
        findings.append({"severity": "Critical", "file": p, "line": 0, "claim": "the reviewer changed a product file", "fix_hint": "review the edit"})
    if tests:
        st["reviewer_tests"].update({p: after[p] for p in tests if p in after})
        outcome = run_tests(cfg, tests, os.path.join(run_dir, "review-tests-%d.log" % rounds))
        if outcome != 0:
            findings.append({"severity": "Critical", "file": tests[0], "line": 0,
                             "claim": "a test the reviewer wrote or strengthened is red: see review-tests-%d.log" % rounds,
                             "fix_hint": "make the product meet the test; the test stays"})
    with open(os.path.join(run_dir, "findings-%d.json" % rounds), "w", encoding="utf-8") as f:
        json.dump(dict(data, findings=findings), f, indent=2, ensure_ascii=False)
    st["manual"] = data.get("manual") or st.get("manual") or []
    for x in data.get("manual") or []:
        st.get("manual_stale", {}).pop(x, None)
    st["tests_written"] = st.get("tests_written", []) + (data.get("tests_written") or [])
    crit = critical(findings)
    for c in crit:
        lesson("review", os.path.basename(run_dir), "%s: %s" % (c.get("file"), c.get("claim")))
    mf("phase-end", "--run-dir", run_dir, "--phase", "review", "--attempt", str(rounds),
       "--status", "fail" if crit else "pass", "--artifact", "findings-%d.json" % rounds)
    st["findings"] = crit
    if not crit:
        st["step"] = "close"
        return
    # Before the stop below: `resume` hands the fix agent this round's findings, not the last round's.
    st["findings_file"] = "%s/findings-%d.json" % (run_dir, rounds)
    st["fix_source"] = "review"
    st["gate_reason"] = None
    if rounds >= 2:
        raise Stop("capped", "Critical findings survive the fix-review pass; see %s/findings-%d.json. Continue with `wf2.py resume %s`." % (run_dir, rounds, run_dir))
    st["fix_attempts"] = 0
    st["after_gate"] = "review"
    st["step"] = "fix"


def run_tests(cfg, files, log):
    """Build, then only the classes these files declare."""
    open(log, "w", encoding="utf-8").close()
    if cfg["test"]["build"]:
        with lock("build"):
            if wf_verify.run_cmd(cfg["test"]["build"], log)["exit"] != 0:
                return 1
    if not cfg["test"]["run"]:
        return 0
    args = " ".join("--changed %s" % shlex.quote(p) for p in files)
    return wf_verify.run_cmd(cfg["test"]["run"].format(args=args), log)["exit"]


def raw_manual(st):
    """The build agent's and the review's manual lines, not yet marked stale."""
    ret = st["build"].get("return") or {}
    return [x for x in dict.fromkeys((ret.get("manual") or []) + (st.get("manual") or [])) if x not in st.get("manual_stale", {})]


def manual_checks(st):
    """What only a human can confirm. A line made before a later fix pass is marked with that
    pass: the fix may have changed what it observed."""
    stale = st.get("manual_stale", {})
    return ["before fix %d: %s" % (n, x) for x, n in stale.items()] + raw_manual(st)


DRIVE_KEEP_BYTES = 2_000_000


def drive_evidence(run_dir, st):
    """Drive folders the report cites, within a size budget: (kept, dropped) names."""
    ret = st["build"].get("return") or {}
    text = "\n".join((ret.get("summary") or []) + (ret.get("tests") or []) + (ret.get("gaps") or [])
                     + manual_checks(st) + (st.get("tests_written") or []))
    kept, dropped, used = [], [], 0
    for name in dict.fromkeys(re.findall(r"[\\/`](drive\d*)\b", text)):
        path = os.path.join(run_dir, name)
        if not os.path.isdir(path):
            continue
        size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)
        if used + size > DRIVE_KEEP_BYTES:
            dropped.append(name)
        else:
            kept.append(name)
            used += size
    return kept, dropped


def write_summary(run_dir, st, dropped=()):
    """The run's account for the archive: the fields below exist nowhere else after close."""
    ret = st["build"].get("return") or {}
    sections = [("Tests", ret.get("tests")), ("Gaps", ret.get("gaps")), ("Manual checks", manual_checks(st)),
                ("Tests the review wrote", st.get("tests_written")),
                ("Cited drive evidence over the archive size budget, not kept", list(dropped))]
    # The summary is one paragraph wrapped over lines; the other sections are one item per line.
    parts = ["## Summary\n\n%s\n" % "\n".join(ret.get("summary") or [])]
    parts += ["## %s\n\n%s\n" % (title, "\n".join("- %s" % x for x in items)) for title, items in sections if items]
    with open(os.path.join(run_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(parts))


def step_close(cfg, run_dir, st, report):
    ret = st["build"].get("return") or {}
    gaps = ret.get("gaps") or []
    if gaps:
        with open(os.path.join(run_dir, "gaps.md"), "w", encoding="utf-8") as f:
            f.write("\n".join("- %s" % g for g in gaps) + "\n")
    kept, dropped = drive_evidence(run_dir, st)
    write_summary(run_dir, st, dropped)
    mf("phase-start", "--run-dir", run_dir, "--phase", "close")
    if st["no_commit"]:
        mf("phase-end", "--run-dir", run_dir, "--phase", "close", "--status", "pass")
        mf("set-status", "--run-dir", run_dir, "--status", "done")
        report["commit"] = "not committed (--no-commit); the run dir stays at %s" % run_dir
        report["tracker"] = ["no ticket action: nothing was committed"]
    else:
        changed = changed_files(run_dir)
        if not changed:
            raise Stop("capped", "the run changed nothing; nothing to close")
        to_add, _ = wf_tree.split_unmatched(changed)
        if to_add:
            wf_tree.git("add", "-A", "--", *to_add)
        subject = commit_subject(st["prefix"], ret.get("subject") or "Implement %s" % os.path.basename(run_dir))
        mf("phase-end", "--run-dir", run_dir, "--phase", "close", "--status", "pass")
        mf("set-status", "--run-dir", run_dir, "--status", "done")
        record_path = run_dir
        if cfg["archive_dir"]:
            out = json.loads(_capture(wf_manifest.main, ["archive", "--run-dir", run_dir, "--archive-dir", cfg["archive_dir"], "--keep", *kept]))
            record_path = out["archived"]
            if out.get("left"):
                report["left"] = out["left"]
        wf_tree.git("add", "--", record_path)
        message = os.path.join(record_path, "commit-message.txt")
        with open(message, "w", encoding="utf-8") as f:
            f.write(subject + "\n\n" + "\n".join(ret.get("summary") or []) + "\n")
        env = dict(os.environ, WF_AUTO_COMMIT="1")
        r = subprocess.run(["git", "commit", "-q", "-F", message], capture_output=True, text=True, env=env)
        with contextlib.suppress(OSError):
            os.remove(message)
        if r.returncode != 0:
            raise Stop("capped", "git commit failed: %s" % (r.stderr or r.stdout)[-400:])
        report["commit"] = subject
        report["record"] = record_path
        run_dir = record_path
        report["tracker"] = close_ticket(cfg, run_dir, st, gaps)
    st["step"] = "done"
    return run_dir


COMMENT_RETRY = ("\n\nAn earlier attempt at this comment was cut off and may have posted it. Read the ticket's comments "
                 "first; post only what is not there yet, and report that plainly when nothing is left to post.")


def ticket_shell(cmd, timeout=None):
    """(exit code, stdout, stderr) of a configured ticket command. Output goes to a file, not a pipe,
    and the whole process tree dies at `timeout`: a call hung on the tracker cannot hold the caller."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        raw = os.path.join(td, "stdout")
        code, err = agent_process([wf_verify.find_bash() or "bash", "-c", cmd], "", raw, None, None, timeout)
        with open(raw, encoding="utf-8", errors="replace") as f:
            out = f.read()
    return code, out, ("timed out after %ss" % timeout if err == "timeout" else err)


class TicketJournal:
    """What this record's ticket calls got to, saved around each call so a repeat after a kill skips
    what ran. `path` None keeps nothing: a plain run closes once."""

    def __init__(self, path):
        self.path, self.steps = path, {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.steps = json.load(f)

    def get(self, key):
        return self.steps.get(key) or {}

    def note(self, key, state, line=None):
        self.steps[key] = {"state": state, "line": line}
        if self.path:
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.steps, f, ensure_ascii=False, indent=1)
            os.replace(self.path + ".tmp", self.path)


def move_ticket(t, tid, journal):
    """One ticket's transition, its report line. With `state` and `move_from` the tracker decides
    whether a repeat is due; without them a call cut off mid-way or exited non-zero counts as made."""
    step = journal.get(tid)
    if step.get("state") == "done":
        return step["line"]
    if t.get("state") and t.get("move_from"):
        code, out, err = ticket_shell(t["state"].format(id=tid), t["timeout_s"])
        current = (out.strip().splitlines() or [""])[-1].strip()
        if code != 0 or not current:
            return "FAILED: %s state read: %s" % (tid, (err or out).strip()[:200])
        if not re.search(t["move_from"], current):
            line = "%s: left at %s" % (tid, current[:160])
            journal.note(tid, "done", line)
            return line
    elif step.get("state") in ("intent", "failed"):
        line = "%s: a call cut off or failed earlier may have moved it; not repeated, check it by hand" % tid
        journal.note(tid, "done", line)
        return line
    journal.note(tid, "intent")
    code, out, err = ticket_shell(t["transition"].format(id=tid), t["timeout_s"])
    if code != 0:
        journal.note(tid, "failed")
        return "FAILED: %s transition: %s" % (tid, err.strip()[:200])
    line = "%s: %s" % (tid, (out.strip().splitlines() or [""])[-1][:160])
    journal.note(tid, "done", line)
    return line


def post_comment(cfg, run_dir, journal):
    """The gap comment, its report line."""
    step = journal.get("comment")
    if step.get("state") == "done":
        return step["line"]
    journal.note("comment", "intent")
    # run_dir is the committed archive by now: the agent's session files go to a scratch dir.
    scratch = ".claude/wf/runs/%s.close" % os.path.basename(os.path.normpath(run_dir))
    os.makedirs(scratch, exist_ok=True)
    try:
        prompt = ("Read and follow `%s/on-end-phase.md`. Run dir: `%s`. Spec: `%s/spec.md`. Gaps: `%s/gaps.md`. Instructions:\n1. %s"
                  % (PROMPTS.replace("\\", "/"), scratch, run_dir, run_dir, cfg["ticket"]["comment_instruction"]))
        res = run_agent(cfg, scratch, "comment", prompt + (COMMENT_RETRY if step else ""))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    text = (res["result"] or "").strip()[:300]
    if res["exit"] != 0 or not text:
        journal.note("comment", "failed")
        return "FAILED: the comment agent returned nothing" if not text else "FAILED: %s" % text
    if any(ln.startswith("FAILED") for ln in text.splitlines()):
        journal.note("comment", "failed")
        return text
    journal.note("comment", "done", text)
    return text


def close_ticket(cfg, run_dir, st, gaps, journal_path=None):
    """State transition by script; the Hungarian gap comment needs a model, and only on gaps."""
    lines = []
    if st["no_ticket"] or not st["ids"]:
        return ["no ticket action"] if st["ids"] else ["no ticket on the spec"]
    t = cfg["ticket"]
    journal = TicketJournal(journal_path)
    for tid in st["ids"]:
        if t["transition"]:
            lines.append(move_ticket(t, tid, journal))
    if gaps and t["comment_instruction"]:
        lines.append(post_comment(cfg, run_dir, journal))
    else:
        lines.append("no gaps, no comment")
    return lines


def agent_stats(run_dir):
    try:
        m = wf_manifest.load(run_dir)
    except OSError:
        return []
    out = []
    for p in m["phases"]:
        for s in p.get("sessions", []):
            out.append("%s/%s: %s rounds, peak %sk, %ss" % (p["phase"], p["attempt"], s.get("rounds"),
                       round((s.get("peak_ctx") or 0) / 1000), s.get("wall_s")))
    return out


def print_report(run_dir, st, report, stopped=None):
    ret = st["build"].get("return") or {}
    outcome = "done" if not stopped else "not done (%s)" % stopped.status
    print("Outcome: %s, tier %s, run %s" % (outcome, st.get("tier"), report.get("record") or run_dir))
    if stopped:
        print("Stopped: %s" % stopped.why)
    print("Not delivered: %s" % ("; ".join(ret.get("gaps") or []) or "nothing"))
    print("Manual checks: %s" % ("; ".join(manual_checks(st)) or "none"))
    if st.get("tests_written"):
        print("Tests the review wrote: %s" % "; ".join(st["tests_written"]))
    if report.get("commit"):
        print("Commit: %s" % report["commit"])
    print("Tracker: %s" % ("; ".join(report.get("tracker") or []) or "untouched"))
    if report.get("left"):
        print("Left in the run dir, held open by a process that outlived the agent: %s" % "; ".join(report["left"][:8]))
    stats = agent_stats(report.get("record") or run_dir)
    if stats:
        print("Agents: %s" % " | ".join(stats))


STEPS = {"retrieve": step_retrieve, "plan": step_plan, "build": step_build, "gate": step_gate,
         "fix": step_fix, "review": step_review}


def drive(cfg, run_dir, st):
    """Advance the run until it closes or stops. State is saved after every step: `resume` needs
    nothing but the run dir."""
    report = {}
    try:
        while st["step"] != "done":
            if st["step"] == "close":
                run_dir = step_close(cfg, run_dir, st, report)
            else:
                STEPS[st["step"]](cfg, run_dir, st)
            # After close the run dir is the committed archive: nothing more goes in it.
            if st["step"] != "done":
                save_state(run_dir, st)
    except Stop as stop:
        save_state(run_dir, st)
        kw = {"kind": "escalation", "question": stop.why} if stop.status == "waiting_user" else {}
        args = ["set-status", "--run-dir", run_dir, "--status", stop.status]
        for k, v in kw.items():
            args += ["--" + k, v]
        mf(*args)
        print_report(run_dir, st, report, stop)
        return 2
    print_report(run_dir, st, report)
    return 0


# ---------------------------------------------------------------- commands
def cmd_run(cfg, a):
    try:
        run_dir, st = setup(cfg, a)
    except Stop as stop:
        print("Outcome: not run. %s" % stop.why)
        return 2
    print("wf2: run %s, tier %s, brief %d bytes" % (run_dir, st["tier"], st["brief_bytes"]), flush=True)
    return drive(cfg, run_dir, st)


def cmd_resume(cfg, a):
    st = load_state(a.run_dir)
    if st.get("batch"):
        import wf2_batch
        return wf2_batch.cmd_resume(cfg, a)
    mf("set-status", "--run-dir", a.run_dir, "--status", "running")
    if st["step"] in ("fix", "gate"):
        st["fix_attempts"] = 0
    if st["step"] == "review" and st["findings"]:
        st["step"] = "fix"
        st["fix_source"] = "review"
    return drive(cfg, a.run_dir, st)


FAILURES_SHOWN, MESSAGE_LINES, FRAMES_SHOWN, DIGEST_LINE_CHARS = 5, 8, 3, 300
DIGEST_BLOCK_END = re.compile(r"\s*(Passed |Skipped |Standard Output Messages:|Failed!|Passed!)")


def failure_digest(text):
    """Each failed test of a `dotnet test` log with its message and the frames that carry a source
    line, bounded: the agent acts on the return instead of grepping the log, and a wide red run
    does not flood its context."""
    blocks, cur = [], None
    for ln in text.splitlines():
        if re.match(r"\s*Failed \S", ln):
            cur = {"name": ln.strip(), "message": [], "frames": [], "part": None}
            blocks.append(cur)
        elif cur is None:
            continue
        elif re.match(r"\s*Error Message:", ln):
            cur["part"] = "message"
        elif re.match(r"\s*Stack Trace:", ln):
            cur["part"] = "frames"
        elif DIGEST_BLOCK_END.match(ln) or (not ln.strip() and cur["part"] == "frames"):
            cur = None
        elif cur["part"] and ln.strip():
            cur[cur["part"]].append(ln.strip()[:DIGEST_LINE_CHARS])
    names, out = [], []
    for b in blocks:
        if b["name"] in names:
            continue
        names.append(b["name"])
        if len(names) > FAILURES_SHOWN:
            continue
        own = [f for f in b["frames"] if ":line " in f] or b["frames"]
        out += [b["name"]] + ["  " + m for m in b["message"][:MESSAGE_LINES]] + ["    " + f for f in own[:FRAMES_SHOWN]]
    if len(names) > FAILURES_SHOWN:
        out.append("... and %d more failed test(s) in the log" % (len(names) - FAILURES_SHOWN))
    return "\n".join(out)


def test_notices(text, pattern, limit=10):
    """Log lines the project wants an agent to see after any run, green or red."""
    if not pattern:
        return []
    found = list(dict.fromkeys(ln.strip()[:DIGEST_LINE_CHARS] for ln in text.splitlines() if re.search(pattern, ln)))
    more = len(found) - limit
    return found[:limit] + (["... and %d more such line(s) in the log" % more] if more > 0 else [])


def cmd_test(cfg, a):
    """An agent's inner loop. The whole log goes to a file; a bounded digest comes back."""
    run = os.environ.get("WF2_RUN") or "."
    log = os.path.join(run, "last-test.log")
    open(log, "w", encoding="utf-8").close()
    args = " ".join("--class %s" % shlex.quote(c) for c in a.cls)
    if cfg["test"]["build"]:
        with lock("build"):
            res = wf_verify.run_cmd(cfg["test"]["build"].replace("{args}", args), log)
        if res["exit"] != 0:
            errors = [ln for ln in log_tail(log, 400).splitlines() if ": error " in ln]
            print("\n".join(dict.fromkeys(errors)) or log_tail(log, 30))
            print("wf2 test: build failed; log %s" % log)
            return 1
    res = wf_verify.run_cmd(cfg["test"]["run"].format(args=args), log)
    text = log_tail(log, 4000)
    print(failure_digest(text))
    notices = test_notices(text, cfg["test"]["notice"])
    if notices:
        print("\n".join(notices))
    print(log_tail(log, 6) if res["exit"] else "wf2 test: green in %ss" % res["seconds"])
    print("wf2 test: log %s" % log)
    return res["exit"]


def cmd_build_host(cfg, a):
    """Build the host project under build.lock, for a drive that must serve current product code."""
    cmd = cfg["test"]["host_build"]
    if not cmd:
        print("wf2 build-host: test.host_build is not configured")
        return 1
    log = os.path.join(os.environ.get("WF2_RUN") or ".", "last-host-build.log")
    open(log, "w", encoding="utf-8").close()
    with lock("build"):
        res = wf_verify.run_cmd(cmd, log)
    if res["exit"] != 0:
        errors = [ln for ln in log_tail(log, 400).splitlines() if ": error " in ln]
        print("\n".join(dict.fromkeys(errors)) or log_tail(log, 30))
    print("wf2 build-host: %s in %ss; log %s" % ("failed" if res["exit"] else "built", res["seconds"], log))
    return res["exit"]


def cmd_gate(cfg, a):
    os.makedirs(".claude/wf", exist_ok=True)
    changed = list(a.changed)
    if a.changed_from:
        with open(a.changed_from, encoding="utf-8") as f:
            changed += f.read().splitlines()
    if not changed:
        changed = wf_tree.paths_of(wf_tree.status_text().splitlines())
    out = run_gate(cfg, changed, a.cls, ".claude/wf", log_name="gate.log")
    print(json.dumps({k: out.get(k) for k in ("pass", "failed", "reason", "log", "queue_wait_s", "wall_s")}, indent=2))
    return 0 if out["pass"] else 1


def cmd_sweep(cfg, a):
    """Smoke first, then every test; only a green sweep moves sweep-last-green."""
    log = ".claude/wf/sweep.log"
    open(log, "w", encoding="utf-8").close()
    with sweep_lock(cfg):
        for cmd in cfg["gate"]["sweep"]:
            if BUILD_CMD.search(cmd):
                with lock("build"):
                    res = wf_verify.run_cmd(cmd, log)
            else:
                res = wf_verify.run_cmd(cmd, log)
            if res["exit"] != 0:
                print("wf2 sweep: red at `%s`; log %s" % (cmd, log))
                return 1
    with open(".claude/wf/sweep-last-green", "w", encoding="utf-8") as f:
        f.write(subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout)
    print("wf2 sweep: green; log %s" % log)
    return 0


def cmd_ticket(cfg, a):
    """Step 6's tracker half, for a record whose commit is on the integration branch."""
    gaps = []
    path = os.path.join(a.record, "gaps.md")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            gaps = [ln[2:].strip() for ln in f if ln.startswith("- ")]
    lines = close_ticket(cfg, a.record, {"no_ticket": False, "ids": a.ids}, gaps, a.journal)
    print("\n".join(lines))
    return 1 if any(part.startswith("FAILED") for ln in lines for part in ln.splitlines()) else 0


def cmd_writeback(cfg, a):
    """One writeback over the batch's collected lessons, through the existing gate."""
    if not os.path.exists(LESSONS) or not os.path.getsize(LESSONS):
        print("wf2 writeback: no lessons collected")
        return 0
    run = ".claude/wf/runs/writeback-%s" % time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(run)
    shutil.copyfile(LESSONS, os.path.join(run, "lessons.md"))
    prompt = ("Read and follow `%s/writeback-phase.md`. Run dir: `%s`. KB dir: `%s`. Repo root: `.`. Gate script: `%s/wf_gate.py`. "
              "Lessons: every line of `%s/lessons.md` (JSON: gate failures and review Criticals of the last batch)."
              % (PROMPTS.replace("\\", "/"), run, cfg["kb_dir"], SCRIPTS.replace("\\", "/"), run))
    res = run_agent(cfg, run, "writeback", prompt)
    print((res["result"] or "wf2 writeback: no return (%s)" % res.get("subtype")).strip())
    if res.get("exit") == 0:
        os.remove(LESSONS)
    return res.get("exit") or 0


# ---------------------------------------------------------------- selftest
FAKE_CLAUDE = r'''
import json, os, sys
role, prompt = os.environ["WF2_ROLE"], sys.stdin.read()
open(os.environ["FAKE_SCRIPT"] + "." + role, "a", encoding="utf-8", errors="replace").write(prompt + "\n")
script = json.load(open(os.environ["FAKE_SCRIPT"]))
step = script.setdefault("calls", {}).get(role, 0)
script["calls"][role] = step + 1
json.dump(script, open(os.environ["FAKE_SCRIPT"], "w"))
action = script[role][min(step, len(script[role]) - 1)]
for path, body in action.get("write", {}).items():
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    open(path, "w").write(body)
out = {"session_id": "s-%s-%d" % (role, step), "subtype": action.get("subtype", "success"), "num_turns": 1, "total_cost_usd": 0.01}
if "result" in action:
    out["result"] = action["result"]
print(json.dumps(out))
sys.exit(1 if out["subtype"] != "success" else 0)
'''


def selftest():
    import tempfile
    # worker settings: a role without the advisor gets the empty model beside the same hooks
    with tempfile.TemporaryDirectory() as td:
        paths = [settings_file(td, "fix", False), settings_file(td, "build", True)]
        assert [os.path.basename(p) for p in paths] == ["worker-settings-fix.json", "worker-settings-build.json"], paths
        with open(paths[0], encoding="utf-8") as f_off, open(paths[1], encoding="utf-8") as f_on:
            off, on = json.load(f_off), json.load(f_on)
        assert off["advisorModel"] == "" and off["hooks"] == on["hooks"] and set(on["hooks"]) == {"PreToolUse", "PostToolUse"}, off
        assert "advisorModel" not in on, on
    assert sorted(r for r, a in DEFAULTS["agents"].items() if a["advisor"]) == ["build", "decompose", "plan", "review"]
    assert merged(DEFAULTS, {"agents": {"fix": {"model": "sonnet"}}})["agents"]["fix"]["advisor"] is False, "a model override keeps the switch"
    # return shapes
    r = parse_return("```\nDONE\nsubject: Fix the thing\nChanged x.\n\ntests:\n- c1 -> T1\ngaps:\n- none\nmanual:\n- look at it\n```")
    assert r["status"] == "DONE" and r["subject"] == "Fix the thing" and r["summary"] == ["Changed x."]
    assert r["tests"] == ["c1 -> T1"] and r["gaps"] == [] and r["manual"] == ["look at it"]
    assert parse_return("BLOCKED: which one?")["question"] == "which one?"
    assert parse_return("I did some things")["status"] is None
    assert parse_findings('x\n```json\n{"findings": [{"severity": "Critical"}]}\n```')["findings"][0]["severity"] == "Critical"
    assert parse_findings('{"findings": []}')["findings"] == []
    assert parse_findings("no block") is None
    assert len(critical([{"severity": "critical"}, {"severity": "Warning"}])) == 1
    # the inner loop's digest: message and own frames per failure, bounded
    red = "".join("  Failed N.T%d [1 s]\n  Error Message:\n   expected %d\n   got 0\n  Stack Trace:\n     at Lib.Throw()\n"
                  "   at N.T%d() in C:\\t\\T.cs:line %d\n\n" % (i, i, i, i) for i in range(7))
    digest = failure_digest("noise\n" + red + "Failed!  - Failed: 7, Passed: 1\n").splitlines()
    assert digest[:4] == ["Failed N.T0 [1 s]", "  expected 0", "  got 0", "    at N.T0() in C:\\t\\T.cs:line 0"], digest[:4]
    assert len(digest) == 4 * FAILURES_SHOWN + 1 and digest[-1].startswith("... and 2 more"), digest[-1]
    assert failure_digest("Passed!  - Failed: 0, Passed: 3\n") == ""
    assert test_notices("a\n  WARN slow: T1\n  WARN slow: T1\nb\n", "WARN slow") == ["WARN slow: T1"]
    assert test_notices("WARN slow", None) == []
    # spec shape
    f = spec_facts("# T\n**Ticket:** HER-1, HER-2\ngate-extra: A, B\ndrive: yes\n", "x.md")
    assert f == {"ids": ["HER-1", "HER-2"], "prefix": "[HER-1][HER-2]", "gate_extra": ["A", "B"], "drive": True}
    assert spec_facts("# T\n", "B7-number.md")["prefix"] == "[B7]"
    assert spec_facts("# T\n", "free.md")["prefix"] == ""
    assert criteria_count("## Success criteria\n- a\n- b\n## Next\n- c\n") == 2
    tiers = DEFAULTS["tier"]
    assert choose_tier("simple", "", 10 ** 6, {"tier": tiers}) == "simple"
    assert choose_tier(None, "", 16000, {"tier": tiers}) == "large"
    assert choose_tier(None, "", 100, {"tier": tiers}) == "task"
    s = commit_subject("[HER-1]", "word " * 30)
    assert len(s) <= 72 and s.startswith("[HER-1] word")
    assert commit_subject("", "plain") == "plain"
    # gate selection: only the matching path rule fires, boot before tests
    gcfg = merged(DEFAULTS, {"gate": {"always": ["chk"], "build": "bld", "tests": "tst {args}", "by_path": [
        {"globs": ["Hosts/**", "**/DatabaseUpdate/**"], "commands": ["boot"]}]}})
    assert [c for _, c in gate_plan(gcfg, ["README.md"])] == ["chk", "bld", "tst --changed README.md"]
    assert [c for _, c in gate_plan(gcfg, ["Core/DatabaseUpdate/a.cs"], ["K"])] == ["chk", "bld", "boot", "tst --changed Core/DatabaseUpdate/a.cs --class K"]
    assert gate_plan(gcfg, ["a"], scoped=True)[-1][1] == "tst --changed a", "no tests_after_fix: same command"
    scfg = merged(gcfg, {"gate": {"tests_after_fix": "fast {args}"}})
    assert gate_plan(scfg, ["a"], scoped=True)[-1][1] == "fast --changed a"
    assert gate_plan(scfg, ["a"])[-1][1] == "tst --changed a"
    with tempfile.TemporaryDirectory() as ctd:
        cp = os.path.join(ctd, "c.json")
        with open(cp, "w", encoding="utf-8") as f:
            json.dump({"wf2": {"gate": {"tests": "old"}, "test_next": {"gate": {"tests": "new"}, "test": {"run": "r"}}}}, f)
        assert load_config(cp)["gate"]["tests"] == "old" and load_config(cp)["test"]["run"] is None
        with open(cp, "w", encoding="utf-8") as f:
            json.dump({"wf2": {"test_command": "test", "gate": {"tests": "old", "always": ["k"]},
                               "test_next": {"gate": {"tests": "new"}, "test": {"run": "r"}}}}, f)
        nxt = load_config(cp)
        assert nxt["gate"]["tests"] == "new" and nxt["gate"]["always"] == ["k"] and nxt["test"]["run"] == "r"

    with tempfile.TemporaryDirectory() as td:
        cwd = os.getcwd()
        os.chdir(td)
        try:
            for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
                subprocess.run(["git"] + args, check=True)
            os.makedirs(".claude/wf")
            with open("seed.txt", "w") as f:
                f.write("x\n")
            with open(".gitignore", "w") as f:
                f.write(".claude/wf/runs/\n.claude/wf/*.log\n.claude/wf/*.jsonl\n.claude/wf/*.json\n")
            subprocess.run(["git", "add", "-A"], check=True)
            subprocess.run(["git", "commit", "-qm", "seed"], check=True)
            # locks: a dead holder is taken over; a live one is waited on
            with lock("x") as waited:
                assert waited < 1
            with open(os.path.join(lock_dir(), "y.lock"), "w") as f:
                f.write("999999")
            with lock("y") as waited:
                assert waited < 1

            fake = os.path.join(td, "fake_claude.py")
            with open(fake, "w") as f:
                f.write(FAKE_CLAUDE)
            config = {"kb_dir": "kb", "archive_dir": "archive", "wf2": {
                "claude_cmd": "%s %s" % (shlex.quote(sys.executable.replace("\\", "/")), shlex.quote(fake.replace("\\", "/"))),
                "gate": {"always": ["test -f product.txt"], "tests": "! grep -q BAD product.txt", "by_path": []},
                "review": {"test_only_skip_lines": 0},
            }}
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            os.makedirs("kb/failure-modes")
            with open("kb/failure-modes/impl.md", "w", encoding="utf-8") as f:
                f.write("---\nname: impl\ndescription: Implement-only doc\nphases: [implement, review]\n---\nBody.\n")
            cfg = load_config()

            def run(spec_name, spec_text, script, **kw):
                with open(spec_name, "w", encoding="utf-8") as f:
                    f.write(spec_text)
                # Inside .git: the fake rewrites it per call, and a tracked file would read as run work.
                with open(".git/fake.json", "w") as f:
                    json.dump(script, f)
                subprocess.run(["git", "add", spec_name], check=True)
                subprocess.run(["git", "commit", "-qm", "spec " + spec_name], check=True)
                os.environ["FAKE_SCRIPT"] = os.path.abspath(".git/fake.json")
                a = argparse.Namespace(spec=spec_name, tier=kw.get("tier", "task"), no_review=kw.get("no_review", False),
                                       no_commit=kw.get("no_commit", False), no_ticket=kw.get("no_ticket", True))
                with contextlib.redirect_stdout(sys.stderr if os.environ.get("WF2_SELFTEST_VERBOSE") else open(os.devnull, "w")):
                    return cmd_run(cfg, a)

            done = "DONE\nsubject: Add the product\nDid it.\nShots in `.claude/wf/runs/HER-5/drive2`, not `.claude/wf/runs/HER-5/drive9`.\ntests:\n- c -> T\ngaps:\nmanual:\n- rate shows 6\n"
            retrieve = [{"result": "Coverage: none\nDocs:\n"}]

            # Red gate -> fix -> Critical -> fix -> gate -> clean re-review -> commit with prefix.
            code = run("HER-5.md", "# T\n**Ticket:** HER-5\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve,
                "build": [{"write": {"product.txt": "BAD\n", ".claude/wf/runs/HER-5/drive2/a.png": "png",
                                     ".claude/wf/runs/HER-5/drive1/b.png": "png"}, "result": done}],
                "fix": [{"write": {"product.txt": "good\n"}, "result": "DONE\nfixed"},
                        {"write": {"product.txt": "better\n"}, "result": "DONE\nfixed more"}],
                "review": [{"result": '```json\n{"findings": [{"severity": "Critical", "file": "product.txt", "line": 1, "claim": "c", "fix_hint": "h"}]}\n```'},
                           {"result": '```json\n{"findings": [], "manual": ["look"]}\n```'}],
            })
            assert code == 0
            log = subprocess.run(["git", "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip()
            assert log == "[HER-5] Add the product", log
            assert open("product.txt").read() == "better\n"
            assert os.path.exists("archive/HER-5/manifest.json") and not os.path.exists(".claude/wf/runs/HER-5")
            m = wf_manifest.load("archive/HER-5")
            assert m["status"] == "done"
            assert [p["status"] for p in m["phases"] if p["phase"] == "gate"] == ["fail", "pass", "pass"]
            assert [p["status"] for p in m["phases"] if p["phase"] == "review"] == ["fail", "pass"]
            assert subprocess.run(["git", "status", "--porcelain", "product.txt"], capture_output=True, text=True).stdout == ""
            assert os.path.exists(LESSONS) and '"gate"' in open(LESSONS, encoding="utf-8").read()
            assert os.path.exists("archive/HER-5/findings-1.json") and os.path.exists("archive/HER-5/summary.md")
            assert open("archive/HER-5/summary.md", encoding="utf-8").read().startswith("## Summary\n\nDid it.\n")
            assert not os.path.exists("archive/HER-5/state.json")
            # Distinct fix labels, the failed gate's tail, cited drive evidence only, stale manual lines marked.
            assert [p["attempt"] for p in m["phases"] if p["phase"] == "fix"] == [1, 2]
            assert "Gate 1 failed" in open("archive/HER-5/gate-1-tail.md", encoding="utf-8").read()
            assert not os.path.exists("archive/HER-5/gate-2-tail.md")
            assert os.path.exists("archive/HER-5/drive2/a.png") and not os.path.exists("archive/HER-5/drive1")
            assert "- before fix 1: rate shows 6" in open("archive/HER-5/summary.md", encoding="utf-8").read()
            assert "- look" in open("archive/HER-5/summary.md", encoding="utf-8").read()
            assert [r for r in agent_stats("archive/HER-5") if r.startswith("fix/")][1].startswith("fix/2")
            fix_prompts = open(".git/fake.json.fix", encoding="utf-8").read()
            assert fix_prompts.index("came back red") < fix_prompts.index("found Critical defects"), "red gate, then review"
            assert "Implement-only doc" in open(".git/fake.json.retrieve", encoding="utf-8").read(), "implement-scoped index"

            # A cap hit lands in `capped`, never closes, keeps the diff; resume finishes it.
            code = run("S2.md", "# T2\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve,
                "build": [{"write": {"product.txt": "half\n"}, "subtype": "error_max_turns"},
                          {"result": "DONE\nsubject: Half\nAccount.\n"},
                          {"write": {"product.txt": "whole\n"}, "result": "DONE\nsubject: Finish the half\nDone now.\ngaps:\n"}],
            }, tier="simple")
            run_dir = glob.glob(".claude/wf/runs/*t2*") + glob.glob(".claude/wf/runs/*")
            run_dir = [d for d in run_dir if os.path.isdir(d)][0]
            assert code == 2
            assert wf_manifest.load(run_dir)["status"] == "capped"
            assert open("product.txt").read() == "half\n", "the diff is kept"
            assert not os.path.exists(os.path.join("archive", os.path.basename(run_dir)))
            with contextlib.redirect_stdout(open(os.devnull, "w")):
                assert cmd_resume(cfg, argparse.Namespace(run_dir=run_dir)) == 0
            assert subprocess.run(["git", "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip() == "Finish the half"

            # A simple run with gaps escalates to review instead of closing unreviewed.
            code = run("S3.md", "# T3\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve,
                "build": [{"write": {"product.txt": "s3\n"}, "result": "DONE\nsubject: Part\nP.\ngaps:\n- half of it | needs a user decision\n"}],
                "review": [{"result": '```json\n{"findings": []}\n```'}],
            }, tier="simple", no_commit=True)
            assert code == 0
            run_dir = [d for d in glob.glob(".claude/wf/runs/*") if os.path.isdir(d)][0]
            assert [p["phase"] for p in wf_manifest.load(run_dir)["phases"]].count("review") == 1
            assert "half of it" in open(os.path.join(run_dir, "gaps.md"), encoding="utf-8").read()
            subprocess.run(["git", "checkout", "-q", "--", "product.txt"], check=True)
            shutil.rmtree(run_dir)

            # A fix agent that touches a reviewer-edited test stops the run.
            config["wf2"]["review"]["edit_only"] = r"^tests/"
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()
            code = run("S4.md", "# T4\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve,
                "build": [{"write": {"product.txt": "s4\n"}, "result": "DONE\nsubject: S4\nP.\n"}],
                "review": [{"write": {"tests/a.txt": "strong\n"},
                            "result": '```json\n{"findings": [{"severity": "Critical", "file": "x", "line": 1, "claim": "c", "fix_hint": "h"}]}\n```'}],
                "fix": [{"write": {"tests/a.txt": "weak\n"}, "result": "DONE\nweakened"}],
            }, no_commit=True)
            assert code == 2
            run_dir = [d for d in glob.glob(".claude/wf/runs/*") if os.path.isdir(d)][0]
            assert wf_manifest.load(run_dir)["status"] == "capped"
            assert open("tests/a.txt").read() == "weak\n", "the refused diff stays for inspection"

            def clean():
                shutil.rmtree(".claude/wf/runs", ignore_errors=True)
                subprocess.run(["git", "reset", "-q", "--hard"], check=True)
                subprocess.run(["git", "clean", "-fdq", "-e", "fake_claude.py", "-e", "kb"], check=True)
                os.makedirs(".claude/wf/runs", exist_ok=True)

            # A new test file counts in full toward the test-only review skip.
            clean()
            os.makedirs("tests", exist_ok=True)
            with open("tests/new.txt", "w") as f:
                f.write("x\n" * 50)
            skip = merged(cfg, {"review": {"test_only_skip_lines": 40}})
            assert needs_review(skip, {"no_review": False, "tier": "task"}, ["tests/new.txt"])
            assert "tests/new.txt" in diffstat(["tests/new.txt"])
            with open("tests/new.txt", "w") as f:
                f.write("x\n")
            assert not needs_review(skip, {"no_review": False, "tier": "task"}, ["tests/new.txt"])

            # Criticals surviving the fix-review stop with that round's findings on record.
            clean()
            crit_block = '```json\n{"findings": [{"severity": "Critical", "file": "x", "line": 1, "claim": "c", "fix_hint": "h"}]}\n```'
            code = run("S5.md", "# T5\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve,
                "build": [{"write": {"product.txt": "s5\n"}, "result": "DONE\nsubject: S5\nP.\n"}],
                "review": [{"result": crit_block}],
                "fix": [{"result": "DONE\nfixed"}],
            }, no_commit=True)
            run_dir = [d for d in glob.glob(".claude/wf/runs/*") if os.path.isdir(d)][0]
            assert code == 2 and load_state(run_dir)["findings_file"].endswith("findings-2.json")

            # A fix pass that hit its budget, or returned no DONE, never reaches the gate and close
            # even though its partial edit would turn the gate green.
            for name, fix in (("S5c", {"write": {"product.txt": "good\n"}, "subtype": "error_max_turns", "result": "DONE\nfixed"}),
                              ("S5d", {"write": {"product.txt": "good\n"}, "result": "I did some things"})):
                clean()
                code = run(name + ".md", "# T\n## Issue\ni\n## Success criteria\n- c\n", {
                    "retrieve": retrieve,
                    "build": [{"write": {"product.txt": "BAD\n"}, "result": "DONE\nsubject: %s\nP.\n" % name}],
                    "fix": [fix],
                }, tier="simple")
                run_dir = [d for d in glob.glob(".claude/wf/runs/*") if os.path.isdir(d)][0]
                assert code == 2 and wf_manifest.load(run_dir)["status"] == "capped", name
                assert [p["phase"] for p in wf_manifest.load(run_dir)["phases"]].count("gate") == 1, "no gate after a failed fix: " + name
                assert open("product.txt").read() == "good\n", "the diff is kept"
                assert subprocess.run(["git", "log", "-1", "--format=%s"], capture_output=True, text=True).stdout.strip() == "spec %s.md" % name

            # --no-commit leaves the ticket alone; a committed gapped run moves it, and the comment
            # agent's session files stay out of the committed archive.
            clean()
            config["wf2"]["ticket"] = {"transition": "echo {id} >> .git/moved", "comment_instruction": "comment"}
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()
            gapped = "DONE\nsubject: S6\nP.\ngaps:\n- part | needs a user decision\nmanual:\n- look at it\n"
            clean_review = [{"result": '```json\n{"findings": [], "manual": ["drive it"], "tests_written": ["T.x: y"]}\n```'}]
            code = run("HER-6.md", "# T6\n**Ticket:** HER-6\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve, "build": [{"write": {"product.txt": "s6\n"}, "result": gapped}],
                "review": clean_review, "comment": [{"result": "commented"}],
            }, no_commit=True, no_ticket=False)
            assert code == 0 and not os.path.exists(".git/moved"), "no commit, no transition"
            clean()
            with open(".git/fake.json", "w") as f:
                json.dump({"retrieve": retrieve, "build": [{"write": {"product.txt": "s7\n"}, "result": gapped}],
                           "review": clean_review, "comment": [{"result": "commented"}]}, f)
            status_before = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout
            buf = _capture(cmd_run, None, cfg, argparse.Namespace(spec="HER-6.md", tier="task", no_review=False, no_commit=False, no_ticket=False))
            assert open(".git/moved").read().split() == ["HER-6"]
            assert "Manual checks: look at it; drive it" in buf and "T.x: y" in buf, buf
            status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout
            assert status == status_before, "the comment agent left the tree dirty: " + status
            assert not glob.glob(".claude/wf/runs/*.close")

            # A gate-extra class the tree lacks stops the run instead of feeding a fix agent.
            clean()
            config["wf2"]["gate"]["class_check"] = "! echo {args} | grep -q Missing"
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()
            fixes_before = open(".git/fake.json.fix", encoding="utf-8").read()
            code = run("S8.md", "# T8\ngate-extra: Missing\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve, "build": [{"write": {"product.txt": "s8\n"}, "result": "DONE\nsubject: S8\nP.\n"}],
            }, no_commit=True)
            run_dir = [d for d in glob.glob(".claude/wf/runs/*") if os.path.isdir(d)][0]
            assert code == 2 and wf_manifest.load(run_dir)["status"] == "capped"
            assert open(".git/fake.json.fix", encoding="utf-8").read() == fixes_before, "no fix agent"
            assert not [p for p in wf_manifest.load(run_dir)["phases"] if p["phase"] == "gate"], "stopped before the gate"

            # tests_after_fix: scoped after a fix, then one full gate before review or close.
            sel = lambda name: "echo %s >> .git/sel.log; ! grep -q BAD product.txt" % name
            config["wf2"]["gate"].update({"tests": sel("full"), "tests_after_fix": sel("scoped"), "class_check": None})
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()
            picks = lambda: open(".git/sel.log").read().split()
            clean()
            if os.path.exists(".git/sel.log"):
                os.remove(".git/sel.log")
            bad = {"write": {"product.txt": "BAD\n"}, "result": "DONE\nsubject: S9\nP.\n"}
            assert run("S9.md", "# T9\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve, "build": [bad], "fix": [{"write": {"product.txt": "ok\n"}, "result": "DONE\nf"}],
            }, no_commit=True, no_review=True) == 0
            assert picks() == ["full", "scoped", "full"], picks()
            clean()
            os.remove(".git/sel.log")
            crit = '```json\n{"findings": [{"severity": "Critical", "file": "product.txt", "line": 1, "claim": "c", "fix_hint": "h"}]}\n```'
            assert run("S10.md", "# T10\n## Issue\ni\n## Success criteria\n- c\n", {
                "retrieve": retrieve, "build": [dict(bad, write={"product.txt": "ok\n"})],
                "fix": [{"write": {"product.txt": "ok2\n"}, "result": "DONE\nf"}],
                "review": [{"result": crit}, {"result": '```json\n{"findings": []}\n```'}],
            }, no_commit=True) == 0
            assert picks() == ["full", "scoped", "full"], "review fix: scoped, then full before the review: " + str(picks())
            clean()
            config["wf2"]["gate"].pop("tests_after_fix")
            config["wf2"]["gate"]["tests"] = "! grep -q BAD product.txt"
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()

            # The sweep builds under build.lock and excludes gates throughout.
            clean()
            config["wf2"]["gate"]["sweep"] = ["dotnet build a", "echo tests"]
            with open(CONFIG, "w") as f:
                json.dump(config, f)
            cfg = load_config()
            real_run, seen = wf_verify.run_cmd, []

            def spy(cmd, log):
                seen.append((cmd, held_locks()))
                return {"cmd": cmd, "exit": 0, "seconds": 0}
            wf_verify.run_cmd = spy
            try:
                with contextlib.redirect_stdout(open(os.devnull, "w")):
                    assert cmd_sweep(cfg, None) == 0
            finally:
                wf_verify.run_cmd = real_run
            assert seen == [("dotnet build a", ["build.lock", "gate.lock", "sweep.lock"]),
                            ("echo tests", ["gate.lock", "sweep.lock"])], seen

            # Gate commands see the run dir as WF2_RUN.
            probe = 'case "$WF2_RUN" in /*|?:*) ;; *) exit 1;; esac; test "$(basename "$WF2_RUN")" = wf'
            gate_env = merged(cfg, {"gate": {"always": [], "build": None, "by_path": [], "teardown": [], "tests": probe}})
            assert run_gate(gate_env, [], run_dir=".claude/wf")["pass"], "gate commands get WF2_RUN"

            # build-host runs the configured command under build.lock; unconfigured is a refusal.
            hb = merged(cfg, {"test": {"host_build": "dotnet build host"}})
            real_run, seen = wf_verify.run_cmd, []

            def spy_host(cmd, log, **kw):
                seen.append((cmd, held_locks()))
                return {"cmd": cmd, "exit": 0, "seconds": 0}
            wf_verify.run_cmd = spy_host
            try:
                with contextlib.redirect_stdout(open(os.devnull, "w")):
                    assert cmd_build_host(hb, None) == 0
                    assert cmd_build_host(cfg, None) == 1 and len(seen) == 1
            finally:
                wf_verify.run_cmd = real_run
            assert seen == [("dotnet build host", ["build.lock"])], seen
            assert "build-host" in host_build_note(hb) and host_build_note(cfg) == ""
        finally:
            os.environ.pop("FAKE_SCRIPT", None)
            os.chdir(cwd)
    import wf2_batch
    wf2_batch.selftest()
    print("wf2 selftest OK")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--selftest"]:
        selftest()
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("spec")
    p.add_argument("--tier", choices=["simple", "task", "large"])
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--no-commit", action="store_true")
    p.add_argument("--no-ticket", action="store_true")
    p.add_argument("--run-id", help="run dir and manifest id, instead of the spec's slug")
    p.add_argument("--prefix", help="commit subject prefix, instead of the spec's")
    p.add_argument("--notes", help="file appended to the brief")
    p.add_argument("--hold", help="named lock to hold for the whole run")
    p = sub.add_parser("resume")
    p.add_argument("run_dir")
    p.add_argument("--retry", action="store_true", help="a batch: also retry its stopped, parked, skipped and failed items")
    p.add_argument("--hold", help="named lock to hold for the whole run")
    p = sub.add_parser("test")
    p.add_argument("--class", dest="cls", action="append", default=[])
    sub.add_parser("build-host")
    p = sub.add_parser("gate")
    p.add_argument("--changed", nargs="*", default=[])
    p.add_argument("--class", dest="cls", action="append", default=[])
    p.add_argument("--changed-from", help="file with more changed paths, one per line")
    p.add_argument("--hold", help="named lock to hold for the whole gate")
    sub.add_parser("sweep")
    sub.add_parser("writeback")
    p = sub.add_parser("ticket")
    p.add_argument("record")
    p.add_argument("--ids", nargs="+", required=True)
    p.add_argument("--journal", help="file recording which calls ran, so a repeat skips them")
    p.add_argument("--hold", help="named lock to hold for the whole call")
    import wf2_batch
    wf2_batch.add_parsers(sub)
    a = ap.parse_args(argv)
    cfg = load_config()
    handler = {"run": cmd_run, "resume": cmd_resume, "test": cmd_test, "build-host": cmd_build_host, "gate": cmd_gate,
               "sweep": cmd_sweep, "writeback": cmd_writeback, "ticket": cmd_ticket,
               "batch": wf2_batch.cmd_batch, "slot": wf2_batch.cmd_slot}[a.cmd]
    if getattr(a, "hold", None):
        with lock(a.hold):
            return handler(cfg, a)
    return handler(cfg, a)


if __name__ == "__main__":
    sys.exit(main())
