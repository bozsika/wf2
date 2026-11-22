#!/usr/bin/env python3
"""`wf2.py --selftest`, the parallel half: real git worktrees in temp dirs, the real driver as a
process, a fake `claude` and shell gates. Nothing here needs an agent, dotnet or the network."""
import contextlib
import io
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import wf2 as core  # noqa: E402
import wf2_batch as batch  # noqa: E402
import wf_manifest  # noqa: E402
import wf2_hooks  # noqa: E402
import wf_verify  # noqa: E402

WF2 = os.path.join(SCRIPTS, "wf2.py")
PROMPTS = os.path.join(os.path.dirname(SCRIPTS), "prompts")

# Keyed by the basename of WF2_RUN and the role; each call takes the next action, the last repeats.
FAKE_CLAUDE = r'''
import json, os, subprocess, sys, time
role, prompt = os.environ["WF2_ROLE"], sys.stdin.read()
run_dir = os.environ["WF2_RUN"]
run = os.path.basename(run_dir)
root = os.path.dirname(os.environ["FAKE_SCRIPT"])
os.makedirs(os.path.join(root, "prompts"), exist_ok=True)
with open(os.path.join(root, "prompts", "%s.%s" % (run, role)), "a", encoding="utf-8") as f:
    f.write(prompt + "\n=====\n")
if os.environ.get("WF2_EDIT_ONLY"):
    open(os.path.join(root, "prompts", "%s.%s.fence" % (run, role)), "w", encoding="utf-8").write(os.environ["WF2_EDIT_ONLY"])
script = json.load(open(os.environ["FAKE_SCRIPT"], encoding="utf-8"))
defaults = {"retrieve": [{"result": "Coverage: none\nDocs:\n"}], "review": [{"result": '```json\n{"findings": []}\n```'}],
            "comment": [{"result": "commented"}]}
actions = script.get(run, {}).get(role) or script.get("*", {}).get(role) or defaults.get(role) or [{"result": "DONE\nnothing\n"}]
count = os.path.join(run_dir, "fake-%s.count" % role)
step = int(open(count).read()) if os.path.exists(count) else 0
open(count, "w").write(str(step + 1))
action = actions[min(step, len(actions) - 1)]
if action.get("mark"):
    open(os.path.join(root, action["mark"]), "w").write(str(os.getpid()))
for name in action.get("wait", []):
    t0 = time.time()
    while not os.path.exists(os.path.join(root, name)):
        if time.time() - t0 > 180:
            sys.exit(3)
        time.sleep(0.05)
for path, body in action.get("write", {}).items():
    path = path.replace("{run}", run_dir)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    open(path, "w", encoding="utf-8").write(body)
for path in action.get("delete", []):
    os.remove(path)
for args in action.get("git", []):
    subprocess.run(["git"] + args, check=True, capture_output=True)
out = {"session_id": "s-%s-%s-%d" % (run, role, step), "subtype": action.get("subtype", "success"), "num_turns": 1, "total_cost_usd": 0.01}
if "result" in action:
    out["result"] = action["result"]
print(json.dumps(out))
sys.exit(action.get("exit", 1 if out["subtype"] != "success" else 0))
'''

GATE = r'''#!/bin/sh
gate=0; %(held)s gate && gate=1
echo "gate $(git rev-parse HEAD) gate=$gate args=$*" >> "%(events)s"
test -f red-a.txt && test -f red-b.txt && { echo "red: the two do not get along"; exit 1; }
exit 0
'''

# gate.build: every run's gate in its slot, and the post-wave build in the orchestrator checkout (`root`).
BUILD = r'''#!/bin/sh
where=$(basename "$PWD")
locks=""; for l in orchestrator gate build; do %(held)s $l && locks="$locks $l"; done
echo "build $(git rev-parse HEAD) $where$locks" >> "%(events)s"
if test "$where" = root; then while test -f "%(root)s/hold-build"; do sleep 0.05; done; fi
test -f red-a.txt && test -f red-b.txt && { echo "red: the two do not build together"; exit 1; }
exit 0
'''

HELD = """import sys
sys.path.insert(0, %r)
import wf2
sys.exit(0 if wf2.held(sys.argv[1]) else 1)
""" % SCRIPTS

SMOKE = r'''#!/bin/sh
echo "smoke $(git rev-parse HEAD)" >> "%(events)s"
'''


def done(subject="Add it", summary="Did it.", gaps=""):
    return "DONE\nsubject: %s\n%s\ntests:\n- c -> T\ngaps:\n%s\n" % (subject, summary, gaps)


def build(files, subject="Add it", summary="Did it.", gaps="", **kw):
    return dict({"write": files, "result": done(subject, summary, gaps)}, **kw)


class Repo:
    """One integration checkout, its slots made by `wf2 slot add`, and the driver as a process."""

    def __init__(self, td, name, script, slots=2, ticket=True, cfg=None):
        self.td = os.path.join(td, name)
        os.makedirs(self.td)
        self.root = os.path.join(self.td, "root").replace("\\", "/")
        self.events = os.path.join(self.td, "events.log").replace("\\", "/")
        self.script_path = os.path.join(self.td, "fake.json")
        self.write_script(script)
        self.slot_paths = [os.path.join(self.td, "slot-%s" % c).replace("\\", "/") for c in "abc"[:slots]]
        os.makedirs(os.path.join(self.root, ".claude/wf/specs"))
        os.makedirs(os.path.join(self.root, "kb/failure-modes"))
        self.env = dict(os.environ, FAKE_SCRIPT=self.script_path, WF2_POLL_S="0.1", PYTHONIOENCODING="utf-8")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        fake = os.path.join(self.td, "fake_claude.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(FAKE_CLAUDE)
        held = os.path.join(self.td, "held.py")
        with open(held, "w", encoding="utf-8") as f:
            f.write(HELD)
        self.held = '%s %s' % (shlex.quote(sys.executable.replace("\\", "/")), shlex.quote(held.replace("\\", "/")))
        with open(os.path.join(self.td, "gate.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(GATE % {"events": self.events, "root": self.root, "held": self.held})
        with open(os.path.join(self.td, "smoke.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(SMOKE % {"events": self.events})
        with open(os.path.join(self.td, "build.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(BUILD % {"events": self.events, "root": self.root, "held": self.held})
        td_fwd = self.td.replace("\\", "/")
        config = {"kb_dir": "kb", "archive_dir": "archive", "wf2": core.merged({
            "claude_cmd": "%s %s" % (shlex.quote(sys.executable.replace("\\", "/")), shlex.quote(fake.replace("\\", "/"))),
            "gate": {"always": [], "tests": 'sh "%s/gate.sh" {args}' % td_fwd, "build": 'sh "%s/build.sh"' % td_fwd,
                     "by_path": [{"globs": ["Hosts/**"], "commands": ['sh "%s/smoke.sh"' % td_fwd]}]},
            "ticket": {"transition": ('echo "ticket {id} $(git rev-parse main)" >> "%s"' % self.events) if ticket else None,
                       "comment_instruction": "comment"},
            "batch": {"auto_retries": 0, "retry_wait_s": 0, "yield": False},
            "slots": {"defs": [{"path": p, "branch": "wt/%s" % os.path.basename(p)} for p in self.slot_paths],
                      "seed": {"copy": ["fixtures/deep", ".claude/wf/test-durations.json"],
                               "files": {".smoke-env.json": {"url": "http://localhost:{port}/", "connectionString": "Database={database};"}},
                               "build": self.held + ' build && echo warm > .claude/wf/warm.txt',
                               "database": "db_{name}", "port_base": 5100, "port_skip": [5101]}},
        }, cfg or {})}
        with open(os.path.join(self.root, ".claude/wf/config.json"), "w", encoding="utf-8") as f:
            json.dump(config, f, indent=1)
        self.write("kb/failure-modes/impl.md", "---\nname: impl\ndescription: Doc\nphases: [implement, review]\n---\nBody.\n")
        self.write(".gitignore", ".claude/wf/runs/**/*.log\n.claude/wf/runs/**/*.json\n!.claude/wf/runs/**/manifest.json\n.claude/wf/*.log\n.claude/wf/*.txt\n.claude/wf/specs/\n.claude/wf/test-durations.json\n"
                                 "fixtures/deep/\n.smoke-env.json\n")
        self.write(core.LESSONS, "")
        self.write("seed.txt", "seed\n")
        self.write("shared.txt", "one\ntwo\nthree\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "seed")
        self.write("fixtures/deep/a.xml", "<a/>")
        self.write(".claude/wf/test-durations.json", "{}")
        for path in self.slot_paths:
            r = self.driver("slot", "add", path)
            assert r.returncode == 0, r.stdout + r.stderr

    def write(self, rel, body):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)

    def write_script(self, script):
        with open(self.script_path, "w", encoding="utf-8") as f:
            json.dump(script, f)

    def spec(self, ticket, extra=""):
        self.write(".claude/wf/specs/%s.md" % ticket, "# Task %s\n\n**Ticket:** %s\n%s\n## Issue\ni\n\n## Success criteria\n- c\n" % (ticket, ticket, extra))

    def git(self, *args, cwd=None):
        r = subprocess.run(("git",) + args, cwd=cwd or self.root, capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, "git %s: %s" % (args, r.stderr)
        return r.stdout.strip()

    def driver(self, *args):
        return subprocess.run([sys.executable, WF2] + list(args), cwd=self.root, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=self.env, timeout=420)

    def spawn(self, *args):
        return subprocess.Popen([sys.executable, WF2] + list(args), cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", env=self.env)

    def reconfigure(self, **ticket):
        """Change the committed `wf2.ticket` keys; the slots follow the commit."""
        path = os.path.join(self.root, ".claude/wf/config.json")
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
        config["wf2"]["ticket"].update(ticket)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        self.git("add", "-A")
        self.git("commit", "-qm", "ticket config")
        for s in self.slot_paths:
            self.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)

    def touch(self, name):
        open(os.path.join(self.td, name), "w").close()

    def remove(self, name):
        os.remove(os.path.join(self.td, name))

    def held_lock(self, name):
        return core_held_in(self, name)

    def pids(self, name):
        code = "import sys; sys.path.insert(0, %r); import wf2; print(' '.join(map(str, wf2.lock_pids(%r))))" % (SCRIPTS, name)
        r = subprocess.run([sys.executable, "-c", code], cwd=self.root, capture_output=True, text=True)
        return [int(x) for x in r.stdout.split()]

    def set_manifest(self, change, prefix="batch-"):
        m = self.manifest(prefix)
        change(m)
        wf_manifest.save(self.batch_dir(prefix), m)

    def log(self, ref="main", record=False):
        """The subjects on `ref`, newest first; the batch's own record commit only when `record` is set."""
        subjects = self.git("log", "--format=%s", ref).splitlines()
        return subjects if record else [s for s in subjects if not s.startswith("Record the batch ")]

    def work_tip(self, ref="main"):
        """The newest commit on `ref` that is not the batch's record commit."""
        if self.git("log", "-1", "--format=%s", ref).startswith("Record the batch "):
            return self.git("rev-parse", ref + "^")
        return self.git("rev-parse", ref)

    def event_lines(self):
        if not os.path.exists(self.events):
            return []
        with open(self.events, encoding="utf-8") as f:
            return f.read().splitlines()

    def tickets(self):
        return [ln.split()[1] for ln in self.event_lines() if ln.startswith("ticket ")]

    def smokes(self):
        return [ln.split()[1] for ln in self.event_lines() if ln.startswith("smoke ")]

    def has(self, rel, ref="main"):
        return subprocess.run(["git", "cat-file", "-e", "%s:%s" % (ref, rel)], cwd=self.root, capture_output=True).returncode == 0

    def batch_dir(self, prefix="batch-"):
        runs = os.path.join(self.root, ".claude/wf/runs")
        hits = [d for d in os.listdir(runs) if d.startswith(prefix)]
        return os.path.join(runs, sorted(hits)[-1]).replace("\\", "/")

    def manifest(self, prefix="batch-"):
        return wf_manifest.load(self.batch_dir(prefix))

    def sub(self, m, key):
        return next(s for s in m["subtasks"] if s.get("id") == key or s.get("token") == key)

    def item(self, m, key):
        return next(i for i in m["items"] if i["id"] == key or i.get("token") == key)

    def wave_builds(self):
        """The post-wave builds: gate.build run in the orchestrator checkout."""
        return [ln.split()[1] for ln in self.event_lines() if ln.startswith("build ") and ln.split()[2] == "root"]

    def merges(self, ref="main"):
        return [s for s in self.log(ref) if s.startswith("Merge ")]

    def clean_root(self):
        """The orchestrator checkout as the batch found it: nothing tracked changed, no merge going on."""
        assert batch.dirty_paths(self.root, untracked=False) == [], batch.dirty_paths(self.root)
        assert not batch.merge_head(self.root), "a merge was left in the orchestrator checkout"

    def slot_head(self, i=0):
        return self.git("rev-parse", "HEAD", cwd=self.slot_paths[i])

    def prompt(self, name):
        with open(os.path.join(self.td, "prompts", name), encoding="utf-8") as f:
            return f.read()


def wait_for(cond, what, seconds=120):
    t0 = time.time()
    while True:
        try:
            if cond():
                return
        except (OSError, IndexError, KeyError, StopIteration):
            pass
        assert time.time() - t0 < seconds, "timed out waiting for " + what
        time.sleep(0.05)


def check_ancestor(repo, sha, ref):
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, ref], cwd=repo.root).returncode == 0


def ticket_after_land(repo, item, tid):
    """The ticket moved once, after the spec's tip was on the integration branch."""
    events = repo.event_lines()
    moved = [n for n, ln in enumerate(events) if ln.startswith("ticket %s " % tid)]
    assert len(moved) == 1, events
    assert check_ancestor(repo, item["tip"], events[moved[0]].split()[2]), "the ticket moved before its spec landed"


def test_locks(td):
    """Across worktrees, a killed holder clears at once, contention over a stale file never doubles;
    a killed holder's live child keeps the lock taken until it exits, a reused pid does not."""
    repo = Repo(td, "locks", {}, slots=1, cfg={"slots": {"seed": {"build": None}}})
    holder_code = "import sys; sys.path.insert(0, %r); import wf2; \nwith wf2.lock(sys.argv[1]):\n    print('held', flush=True); import time; time.sleep(120)\n" % SCRIPTS
    cwd = os.getcwd()
    os.chdir(repo.root)
    try:
        with open(os.path.join(core.lock_dir(), "stale.lock"), "w", encoding="utf-8") as f:
            f.write("999999")
        with core.lock("stale") as waited:
            assert waited < 1 and core.held("stale")
        assert not core.held("stale")

        holder = subprocess.Popen([sys.executable, "-c", holder_code, "k"], cwd=repo.slot_paths[0], stdout=subprocess.PIPE, text=True)
        assert holder.stdout.readline().strip() == "held"
        assert core.held("k"), "a lock taken in a worktree is held for its siblings"
        assert not core.queued("k")
        waiter = subprocess.Popen([sys.executable, "-c", holder_code, "k"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        wait_for(lambda: core.queued("k"), "the waiter's marker", 30)
        holder.kill()
        holder.wait()
        assert waiter.stdout.readline().strip() == "held", "a killed holder hands over without any clean-up"
        assert not core.queued("k")
        waiter.kill()
        waiter.wait()
        holder.stdout.close()
        waiter.stdout.close()
        with core.lock("k") as waited:
            assert waited < 1
        assert sorted(core.held_locks()) == []

        h2 = subprocess.Popen([sys.executable, "-c", holder_code, "m"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        assert h2.stdout.readline().strip() == "held"
        w2 = subprocess.Popen([sys.executable, "-c", holder_code, "m"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        wait_for(lambda: core.queued("m"), "the queued marker", 30)
        w2.kill()
        w2.wait()
        wait_for(lambda: not core.queued("m"), "the dead waiter's marker to clear", 30)
        h2.kill()
        h2.wait()
        h2.stdout.close()
        w2.stdout.close()

        with open(os.path.join(core.lock_dir(), "many.lock"), "w", encoding="utf-8") as f:
            f.write("999999")
        probe = os.path.join(repo.td, "inside")
        code = ("import os, sys; sys.path.insert(0, %r); import wf2\n"
                "for _ in range(6):\n"
                "    with wf2.lock('many', 0.01):\n"
                "        fd = os.open(%r, os.O_CREAT | os.O_EXCL | os.O_WRONLY)\n"
                "        os.close(fd)\n"
                "        os.remove(%r)\n" % (SCRIPTS, probe, probe))
        takers = [subprocess.Popen([sys.executable, "-c", code], cwd=repo.root, stderr=subprocess.PIPE, text=True) for _ in range(5)]
        for t in takers:
            _, err = t.communicate(timeout=120)
            assert t.returncode == 0, err

        cfg = {"locks": {"sweep_quiet_hours": None}}
        gate_holder = subprocess.Popen([sys.executable, "-c", holder_code, "gate"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        assert gate_holder.stdout.readline().strip() == "held"
        gate_waiter = subprocess.Popen([sys.executable, "-c", holder_code, "gate"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        wait_for(lambda: core.queued("gate"), "the gate queue", 30)
        entered = threading.Event()

        def sweeping():
            with core.sweep_lock(cfg, 0.05):
                assert core.held("gate") and core.held("sweep")
                entered.set()

        t = threading.Thread(target=sweeping, daemon=True)
        t.start()
        time.sleep(0.5)
        assert not entered.is_set(), "no sweep while a gate holds or waits"
        gate_holder.kill()
        gate_holder.wait()
        assert gate_waiter.stdout.readline().strip() == "held"
        time.sleep(0.3)
        assert not entered.is_set(), "the queued gate went first"
        gate_waiter.kill()
        gate_waiter.wait()
        t.join(30)
        assert entered.is_set()
        gate_holder.stdout.close()
        gate_waiter.stdout.close()

        started = os.path.join(repo.td, "child-started").replace("\\", "/")
        log = os.path.join(repo.td, "child.log").replace("\\", "/")
        with_child = ("import sys; sys.path.insert(0, %r); import wf2\n"
                      "with wf2.lock('c'):\n    wf2.wf_verify.run_cmd(%r, %r)\n" % (SCRIPTS, 'touch "%s"; sleep 120' % started, log))
        holder = subprocess.Popen([sys.executable, "-c", with_child], cwd=repo.root)
        wait_for(lambda: os.path.exists(started), "the holder's child", 30)
        holder.kill()
        holder.wait()
        assert core.held("c"), "a killed holder's live child still holds the lock"
        pids = core.lock_pids("c")
        assert len(pids) == 2 and pids[0] == holder.pid, pids
        waiter = subprocess.Popen([sys.executable, "-c", holder_code, "c"], cwd=repo.root, stdout=subprocess.PIPE, text=True)
        wait_for(lambda: core.queued("c"), "the waiter on the orphan", 30)
        time.sleep(0.5)
        assert waiter.poll() is None and core.queued("c"), "nobody takes a lock over a live child"
        wf_verify._kill_tree(pids[1])
        assert waiter.stdout.readline().strip() == "held", "the lock frees when the child exits"
        waiter.kill()
        waiter.wait()
        waiter.stdout.close()
        wait_for(lambda: not core.held("c"), "the last holder's release", 30)

        with open(os.path.join(core.lock_dir(), "reused.lock"), "w", encoding="utf-8") as f:
            f.write("123\n%d not-its-start-time" % os.getpid())
        assert not core.held("reused"), "a reused pid does not read as the recorded child"
        with open(os.path.join(core.lock_dir(), "reused.lock"), "w", encoding="utf-8") as f:
            f.write("123\n%d %s" % (os.getpid(), wf_verify.proc_stamp(os.getpid())))
        assert core.held("reused")
        os.remove(os.path.join(core.lock_dir(), "reused.lock"))

        done_child = ("import sys; sys.path.insert(0, %r); import wf2\n"
                      "with wf2.lock('d'):\n    wf2.wf_verify.run_cmd('true', %r)\n"
                      "    print(open(wf2.lock_dir() + '/d.lock').read().count(chr(10)))\n" % (SCRIPTS, log))
        r = subprocess.run([sys.executable, "-c", done_child], cwd=repo.root, capture_output=True, text=True)
        assert r.stdout.strip() == "0", "a finished child leaves no record: " + r.stdout + r.stderr
    finally:
        os.chdir(cwd)
    assert core.in_quiet_hours([22, 7], 23) and core.in_quiet_hours([22, 7], 3) and not core.in_quiet_hours([22, 7], 12)
    assert core.in_quiet_hours([1, 5], 2) and not core.in_quiet_hours([1, 5], 5) and not core.in_quiet_hours(None, 3)


def test_gate_plan(td):
    """A changed list past the command line limit keeps every path, in several test commands; a path
    in any position fires its by_path rule; below the limit one command, as ever."""
    many = core.merged(core.DEFAULTS, {"gate": {"tests": "t {args}", "by_path": [{"globs": ["Hosts/**"], "commands": ["boot"]}]}})
    paths = ["src/%04d-a-quite-long-file-name-to-pass-the-limit.cs" % i for i in range(700)] + ["Custom/M/a.cs", "Hosts/h.cs", "tests/a.cs"]
    plan = core.gate_plan(many, paths, ["K"])
    tests = [c for kind, c in plan if kind == "tests"]
    assert len(tests) > 1 and all(len(c) <= core.TEST_CMD_LIMIT for c in tests), [len(c) for c in tests]
    named = [p for c in tests for p in re.findall(r"--changed (\S+)", c)]
    assert named == paths, "every changed path reaches a test command"
    assert sum("--class K" in c for c in tests) == 1 and "--class K" in tests[-1]
    assert ("boot", "boot") in plan and plan.index(("boot", "boot")) < plan.index(("tests", tests[0]))
    assert core.gate_plan(many, ["a b.cs"], ["K"]) == [("tests", "t --changed 'a b.cs' --class K")]
    assert core.gate_plan(many, [])[-1] == ("tests", "t ")


def test_agent_process(td):
    """The timeout is a hard limit: the tree dies and no inherited pipe holds the driver, also when the
    agent itself exits first; credentials and settings files that bill elsewhere stay out."""
    base = os.path.join(td, "agentproc").replace("\\", "/")
    os.makedirs(os.path.join(base, ".claude"))
    fake = os.path.join(base, "agent.py").replace("\\", "/")
    with open(fake, "w", encoding="utf-8") as f:
        f.write("import json, os, subprocess, sys, time\n"
                "role = os.environ['WF2_ROLE']\n"
                "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)'], close_fds=False)\n"
                "open(%r + '/' + role + '.pid', 'w').write(str(g.pid))\n"
                "open(%r + '/' + role + '.env', 'w').write(' '.join(os.environ))\n"
                "print(sys.stdin.read()[:5] if role == 'review' else '', flush=True)\n"
                "if role == 'build':\n    time.sleep(25)\n" % (base, base))
    cfg = core.merged(core.DEFAULTS, {"claude_cmd": "%s %s" % (shlex.quote(sys.executable.replace("\\", "/")), shlex.quote(fake)), "agent_timeout_s": 2})

    def pid_of(role):
        with open(os.path.join(base, role + ".pid"), encoding="ascii") as f:
            return int(f.read())
    t0 = time.monotonic()
    saved = {k: os.environ.get(k) for k in core.BILLING_ENV}
    os.environ.update({k: "x" for k in core.BILLING_ENV})
    try:
        res = core.run_agent(cfg, base, "build", "the prompt", cwd=base)
    finally:
        for k, v in saved.items():
            if v is None:
                del os.environ[k]
            else:
                os.environ[k] = v
    assert time.monotonic() - t0 < 15, "the limit did not hold: %.0fs" % (time.monotonic() - t0)
    assert res["capped"] and res["exit"] == -1 and res["stderr"] == "timeout", res
    assert wf_verify.proc_stamp(pid_of("build")) is None, "a grandchild outlived the limit"
    env_seen = open(os.path.join(base, "build.env"), encoding="utf-8").read().split()
    assert not [k for k in core.BILLING_ENV if k in env_seen], env_seen

    t0 = time.monotonic()
    res = core.run_agent(cfg, base, "review", "hello there", cwd=base)
    assert time.monotonic() - t0 < 15, "a grandchild's pipe held the driver"
    assert res["exit"] == 0 and not res["capped"], res
    with open(os.path.join(base, "agent-review-1.json"), encoding="utf-8") as f:
        assert f.read().strip() == "hello", "the prompt arrived on stdin"
    wf_verify._kill_tree(pid_of("review"))

    assert core.setting_sources(base) in (None, "user,project,local") or "local" in core.setting_sources(base)
    with open(os.path.join(base, ".claude", "settings.local.json"), "w", encoding="utf-8") as f:
        json.dump({"apiKeyHelper": "print-a-key"}, f)
    assert "local" not in core.setting_sources(base), "a helper's settings file stays out"
    with open(os.path.join(base, ".claude", "settings.json"), "w", encoding="utf-8") as f:
        json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": "x"}}, f)
    assert "project" not in core.setting_sources(base)


def test_slot_add(td):
    """Seeding is config-driven: copies, own database and port, a warm build under build.lock."""
    repo = Repo(td, "slot", {}, slots=2)
    a, b = repo.slot_paths
    assert os.path.isfile(os.path.join(a, "fixtures/deep/a.xml")) and os.path.isfile(os.path.join(a, ".claude/wf/test-durations.json"))
    env_a = json.load(open(os.path.join(a, ".smoke-env.json"), encoding="utf-8"))
    env_b = json.load(open(os.path.join(b, ".smoke-env.json"), encoding="utf-8"))
    assert env_a["url"] == "http://localhost:5100/" and env_a["connectionString"] == "Database=db_slot_a;"
    assert env_b["url"] == "http://localhost:5102/", "the skipped port and the taken one are passed over: " + env_b["url"]
    assert env_b["connectionString"] == "Database=db_slot_b;"
    assert open(os.path.join(a, ".claude/wf/warm.txt")).read().strip() == "warm", "the warm build ran under build.lock"
    assert batch.dirty_paths(a) == []
    assert repo.git("rev-parse", "--abbrev-ref", "HEAD", cwd=a) == "wt/slot-a"
    assert repo.driver("slot", "add", a, "--no-build").returncode == 0
    assert json.load(open(os.path.join(a, ".smoke-env.json"), encoding="utf-8"))["url"].endswith(":5100/")
    third = os.path.join(repo.td, "slot-x").replace("\\", "/")
    r = repo.driver("slot", "add", third, "--no-build", "--database", "db_slot_a", "--branch", "wt/x")
    assert r.returncode != 0 and "already uses database" in r.stderr + r.stdout, r.stdout + r.stderr
    r = repo.driver("slot", "add", os.path.join(repo.td, "not-worktree-here"), "--no-build", "--port", "5100", "--branch", "wt/y")
    assert r.returncode != 0 and "already uses port" in r.stderr + r.stdout, r.stdout + r.stderr


def repo_config_touch(repo):
    """The batch's transition also drops a marker file the fake agents can wait on."""
    path = os.path.join(repo.root, ".claude/wf/config.json")
    config = json.load(open(path, encoding="utf-8"))
    config["wf2"]["ticket"]["transition"] = 'echo "ticket {id} $(git rev-parse main)" >> "%s"; touch "%s/{id}.merged"' % (repo.events, repo.td.replace("\\", "/"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "transition with a marker")
    for s in repo.slot_paths:
        repo.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)


def orders(*plans):
    """Fake order agents, one per call to `order`: the n-th writes the n-th plan."""
    return {"order-%d" % (n + 1): {"order": [{"write": {"{run}/plan.json": json.dumps(p)}, "result": "ORDERED"}]}
            for n, p in enumerate(plans)}


def task_plan(*rows):
    """A plan of tasks: (ticket, [tickets it comes after])."""
    return {"specs": [{"spec": ".claude/wf/specs/%s.md" % t, "kind": "task", "after": [".claude/wf/specs/%s.md" % a for a in after]}
                      for t, after in rows]}


def mtime(repo, name):
    return os.path.getmtime(os.path.join(repo.td, name))


def kill_driver(proc):
    proc.kill()
    proc.wait()
    proc.stdout.close()


def core_held_in(repo, name):
    code = "import sys; sys.path.insert(0, %r); import wf2; print(wf2.held(%r))" % (SCRIPTS, name)
    return subprocess.run([sys.executable, "-c", code], cwd=repo.root, capture_output=True, text=True).stdout.strip() == "True"


def conflict_script(merge=None, **extra):
    """HER-1 (slot-a) and HER-2 (slot-b) both rewrite line two of shared.txt: the wave merge of slot-b
    conflicts. `merge` is slot-b's merge agent."""
    script = {"HER-1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a")]},
              "HER-2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b")]}}
    if merge is not None:
        script["merge-slot-b-w1"] = {"merge": merge}
    script.update(extra)
    return script


def test_two_slot_queue(td):
    """Two slots, three tasks in one wave, from spec files and from an agent's spec. The wave merges
    each slot branch once: a fast-forward and one merge commit (the tracked lessons union-resolved, no
    agent), one build of that merged tree in the orchestrator checkout, then each ticket once."""
    script = {
        "HER-1": {"build": [build({"a.txt": "a\n", core.LESSONS: '{"from": "a"}\n'}, "Add a")]},
        "HER-2": {"build": [build({"b.txt": "b\n", core.LESSONS: '{"from": "b"}\n'}, "Add b", gaps="- half of b | needs a user decision")]},
        "spec-HER-3": {"spec": [{"write": {".claude/wf/specs/HER-3.md": "# Task\n\n**Ticket:** HER-3\n## Issue\ni\n## Success criteria\n- c\n"}, "result": "DONE"}]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]},
    }
    repo = Repo(td, "queue", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", ".claude/wf/specs/HER-2.md", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Outcome: done, batch" in r.stdout and "Wave 1: 3 done" in r.stdout, r.stdout
    log = repo.log()
    for subject in ("[HER-1] Add a", "[HER-2] Add b", "[HER-3] Add c"):
        assert log.count(subject) == 1, log
    merges = repo.merges()
    assert len(merges) == 1 and merges[0].startswith("Merge slot-b: wave 1 (HER-2"), "one fast-forward, one merge commit: %s" % log
    lessons = repo.git("show", "main:" + core.LESSONS)
    assert '"from": "a"' in lessons and '"from": "b"' in lessons, lessons
    assert not [p for p in os.listdir(os.path.join(repo.td, "prompts")) if p.startswith("merge-")], "a union path needs no agent"
    m = repo.manifest()
    assert m["status"] == "done" and all(s["status"] == "closed" for s in m["subtasks"])
    tip = repo.work_tip()
    assert repo.wave_builds() == [tip], "one build of the merged tree: %s" % repo.event_lines()
    build_line = next(ln for ln in repo.event_lines() if ln.startswith("build %s root" % tip))
    assert "orchestrator" in build_line and "gate" in build_line and "build" in build_line.split("root")[1], build_line
    events = repo.event_lines()
    for tid in ("HER-1", "HER-2", "HER-3"):
        ticket_after_land(repo, repo.item(m, tid), tid)
        assert events.index(next(ln for ln in events if ln.startswith("ticket %s " % tid))) > events.index(build_line), "a ticket moved before the build"
    assert "archive/HER-2/gaps.md" in repo.prompt("HER-2.close.comment"), "the gap comment runs on the landed record"
    assert "commented" in " ".join(repo.sub(m, "HER-2")["tracker"])
    assert "HER-1.close.comment" not in os.listdir(os.path.join(repo.td, "prompts")), "no gaps, no comment"
    assert [s["name"] for s in m["batch"]["slots"]] == ["slot-a", "slot-b"]
    assert repo.slot_head(0) == tip and repo.slot_head(1) == tip, "every slot followed to the integration tip"
    assert repo.has("archive/HER-1/manifest.json") and repo.has("archive/HER-2/gaps.md")
    assert all("run_gate_wait_s" in s for s in m["batch"]["slots"]), "the runs' own gate waits are on the manifest"
    assert [p for p in m["phases"] if p["phase"] == "wave-build" and p["status"] == "pass"]
    repo.clean_root()


def test_slot_stacks(td):
    """One slot, two tasks: the second run starts from the first one's commit, the wave lands both in
    one fast-forward, and a fast-forward-only wave runs no build."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "stacks", script, slots=1)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    one, two = repo.sub(m, "HER-1"), repo.sub(m, "HER-2")
    assert two["base"] == one["commit"], "the second spec stacked on the first"
    assert repo.log()[:2] == ["[HER-2] Add b", "[HER-1] Add a"] and not repo.merges(), repo.log()
    assert repo.item(m, "HER-2")["tip"] == repo.work_tip()
    assert repo.wave_builds() == [], "a fast-forward tree is the one the last run built"
    assert repo.tickets() == ["HER-1", "HER-2"]


def test_wave_barrier(td):
    """A wave-2 spec does not start while wave 1 runs, free slot or not; it starts on the tree wave 1
    merged, after wave 1's tickets moved."""
    plan = task_plan(("HER-1", []), ("HER-2", ["HER-1"]))
    script = dict(orders(plan), **{
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="HER-1.started", wait=["go-1"])]},
        "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", mark="HER-2.started")]}})
    repo = Repo(td, "barrier", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    driver = repo.spawn("batch", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "HER-1.started")), "HER-1 running")
    time.sleep(1.5)
    assert not os.path.exists(os.path.join(repo.td, "HER-2.started")), "wave 2 started while wave 1 ran"
    repo.touch("go-1")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0, output
    assert "HER-2 (task, wave 2): done" in output, output
    assert mtime(repo, "HER-2.started") >= mtime(repo, "HER-1.merged"), "HER-2 started before wave 1 closed"
    m = repo.manifest()
    assert check_ancestor(repo, repo.item(m, "HER-1")["tip"], repo.sub(m, "HER-2")["base"])


def test_integration_unchecked(td):
    """The waves merge in the checkout that has the integration branch: with none, the batch refuses
    to start and runs nothing."""
    repo = Repo(td, "unchecked", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo.git("branch", "release", "main")
    repo.spec("HER-1")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple", "--integration", "release")
    assert r.returncode == 2 and "checked out in no worktree" in r.stdout, r.stdout + r.stderr
    assert not os.path.exists(os.path.join(repo.root, ".claude/wf/runs")) or not [
        d for d in os.listdir(os.path.join(repo.root, ".claude/wf/runs")) if d.startswith("batch-")], "nothing is started"
    assert not repo.has("a.txt", "release")


def test_conflict_parks(td):
    """A conflict at the wave merge gets one merge agent with the two branch diffs; its resolution lands
    as the merge commit and the build runs on it. An agent that returns BLOCKED parks the branch, the
    dependent is skipped, no ticket moves; `--retry` gives the parked branch another try in a later wave
    and the dependent runs after it."""
    plan = task_plan(("HER-1", []), ("HER-2", []), ("HER-3", ["HER-2"]))
    resolve = {"write": {"shared.txt": "one\nA\nB\nthree\n"}, "result": "DONE\nkept both"}
    script = dict(orders(plan), **conflict_script([resolve], **{"HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}))
    repo = Repo(td, "conflict", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("batch", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert repo.merges() == ["Merge slot-b: wave 1 (HER-2)"], repo.log()
    assert "stopped on conflicts in: shared.txt" in repo.prompt("merge-slot-b-w1.merge")
    diffs = os.path.join(repo.batch_dir(), "merge-slot-b-w1")
    assert "+B" in open(os.path.join(diffs, "run.diff"), encoding="utf-8").read()
    assert "+A" in open(os.path.join(diffs, "integration.diff"), encoding="utf-8").read(), "both diffs reach the agent"
    merged = repo.git("log", "--merges", "-1", "--format=%H", "main")
    assert merged in repo.wave_builds(), "the agent's resolution was built: %s" % repo.event_lines()
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3"] and "HER-3 (task, wave 2): done" in r.stdout, r.stdout
    repo.clean_root()

    blocked = {"write": {"agent-scratch.txt": "x\n"}, "result": "BLOCKED: A and B cannot both be line two"}
    script = dict(orders(plan), **conflict_script([blocked], **{"HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}))
    repo = Repo(td, "conflictpark", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("batch", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    two = repo.item(m, "HER-2")
    assert two["parked"] == "parked/slot-b-w1" and "conflict in shared.txt" in two["stop"] and "A and B" in two["stop"], two
    assert repo.sub(m, "HER-2")["status"] == "parked" and repo.item(m, "HER-3")["status"] == "skipped"
    assert repo.tickets() == ["HER-1"], repo.tickets()
    assert repo.git("show", "main:shared.txt").splitlines()[1] == "A"
    assert repo.git("show", "parked/slot-b-w1:shared.txt").splitlines()[1] == "B", "the parked branch keeps the work"
    assert "parked/slot-b-w1" in r.stdout and "ticket untouched" in r.stdout, r.stdout
    assert not os.path.exists(os.path.join(repo.root, "agent-scratch.txt")), "what the agent created stays in the checkout"
    repo.clean_root()
    script["merge-parked_slot-b-w1-w2"] = {"merge": [resolve]}
    repo.write_script(script)
    r = repo.driver("resume", os.path.relpath(repo.batch_dir(), repo.root).replace("\\", "/"), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3"] and repo.log().count("[HER-2] Change b") == 1
    m = repo.manifest()
    assert m["status"] == "done" and repo.item(m, "HER-2")["wave"] == 2 and repo.item(m, "HER-3")["wave"] == 3, m["items"]
    assert "parked/slot-b-w1" not in repo.git("branch", "--list", "parked/*"), "a landed parked branch is deleted"
    ticket_after_land(repo, repo.item(m, "HER-2"), "HER-2")


def test_abort_keeps_user_files(td):
    """An aborted merge undoes only what the merge and its agent did: the user's untracked file and the
    batch's run dir stay, the agent's new file goes, and a rescue ref keeps the tree it threw away."""
    script = conflict_script([{"write": {"agent-scratch.txt": "scratch\n", "shared.txt": "one\nhalf\nthree\n"}, "result": "BLOCKED: no"}])
    repo = Repo(td, "abortkeeps", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    repo.write("user-notes.txt", "mine\n")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    assert open(os.path.join(repo.root, "user-notes.txt"), encoding="utf-8").read() == "mine\n", "the user's file went"
    assert not os.path.exists(os.path.join(repo.root, "agent-scratch.txt"))
    assert os.path.isdir(repo.batch_dir()) and os.path.exists(os.path.join(repo.batch_dir(), "manifest.json"))
    rescue = repo.git("for-each-ref", "--format=%(refname)", "refs/wf2/rescue/").splitlines()
    assert len(rescue) == 1 and "orchestrator" in rescue[0], rescue
    assert repo.git("show", rescue[0] + ":agent-scratch.txt") == "scratch"
    assert repo.git("show", "main:shared.txt").splitlines()[1] == "A"
    repo.clean_root()


def test_unresolved_conflicts(td):
    """DONE proves nothing: markers left staged, or a modify/delete conflict left as it stopped, are not
    committed; the branch parks."""
    markers = {"write": {"shared.txt": "<<<<<<< ours\nA\n=======\nB\n>>>>>>> theirs\n"}, "result": "DONE\nresolved"}
    repo = Repo(td, "unresolved", conflict_script([markers]), slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-2")["status"] == "parked" and "markers" in repo.item(m, "HER-2")["stop"], m["items"]
    assert "[HER-2] Change b" not in repo.log() and repo.tickets() == ["HER-1"]
    repo.clean_root()

    script = {"HER-3": {"build": [dict(build({"c.txt": "c\n"}, "Remove seed"), delete=["seed.txt"])]},
              "HER-4": {"build": [build({"seed.txt": "changed\n"}, "Change seed")]},
              "merge-slot-b-w1": {"merge": [{"result": "DONE\nresolved"}]}}
    repo = Repo(td, "unresolvedmd", script, slots=2)
    repo.spec("HER-3")
    repo.spec("HER-4")
    r = repo.driver("batch", "--kind", "task", "HER-3", "HER-4", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-4")["status"] == "parked" and "as it stopped" in repo.item(m, "HER-4")["stop"], m["items"]
    assert not repo.has("seed.txt") and "[HER-4] Change seed" not in repo.log()
    repo.clean_root()


def test_agent_edits_outside(td):
    """A merge agent that also changes a file neither side touched is someone else's edit: the merge is
    not committed, the fallback parks the branch and the file is as it was."""
    resolve = {"write": {"shared.txt": "one\nA\nB\nthree\n", "seed.txt": "the agent was here\n"}, "result": "DONE\nkept both"}
    repo = Repo(td, "edits", conflict_script([resolve]), slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    item = repo.item(repo.manifest(), "HER-2")
    assert item["parked"] and "seed.txt, which neither side touched" in item["stop"], item
    assert repo.git("show", "main:seed.txt") == "seed" and open(os.path.join(repo.root, "seed.txt")).read() == "seed\n"
    repo.clean_root()


def test_agent_moves_head(td):
    """A merge agent that commits moves HEAD: no resolution. The checkout goes back with `reset --keep`,
    the branch parks, the agent's commit is on no branch the batch keeps."""
    resolve = {"write": {"shared.txt": "one\nA\nB\nthree\n"}, "git": [["add", "-A"], ["commit", "-qm", "the agent committed"]],
               "result": "DONE\nfixed"}
    repo = Repo(td, "agentmoves", conflict_script([resolve]), slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-2")["status"] == "parked" and "moved HEAD" in repo.item(m, "HER-2")["stop"], m["items"]
    assert "the agent committed" not in repo.log() and repo.work_tip() == repo.item(m, "HER-1")["tip"]
    assert repo.git("symbolic-ref", "--short", "HEAD") == "main" and repo.tickets() == ["HER-1"]
    repo.clean_root()


def test_partial_park(td):
    """Three specs stacked on one slot, the third conflicts and its agent fails: the first two land
    through a merge of their prefix, the third parks."""
    script = {"HER-0": {"build": [build({"shared.txt": "one\nX\nthree\n"}, "Change x", wait=["HER-3.started"])]},
              "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"shared.txt": "one\nY\nthree\n"}, "Change y", mark="HER-3.started")]},
              "merge-slot-b-w1": {"merge": [{"result": "BLOCKED: X or Y"}]}}
    repo = Repo(td, "partial", script, slots=2)
    for t in ("HER-0", "HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("batch", "--kind", "task", "HER-0", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert [repo.item(m, t)["slot"] for t in ("HER-1", "HER-2")] == ["slot-b", "slot-b"], m["items"]
    assert all(repo.sub(m, t)["status"] == "closed" for t in ("HER-0", "HER-1", "HER-2")), m["subtasks"]
    assert repo.sub(m, "HER-3")["status"] == "parked" and repo.item(m, "HER-3")["parked"] == "parked/slot-b-w1"
    assert repo.has("a.txt") and repo.has("b.txt") and repo.git("show", "main:shared.txt").splitlines()[1] == "X"
    assert repo.merges() == ["Merge slot-b: wave 1 (HER-1, HER-2)"], repo.log()
    assert sorted(repo.tickets()) == ["HER-0", "HER-1", "HER-2"]
    assert repo.git("show", "parked/slot-b-w1:shared.txt").splitlines()[1] == "Y"
    repo.clean_root()


def test_wave_build_red(td):
    """Each alone builds, the merged tree does not: the batch halts after the merge, before the tickets
    and before wave 2. A plain resume builds again; with the tree fixed it goes on."""
    plan = task_plan(("HER-1", []), ("HER-2", []), ("HER-3", ["HER-1"]))
    script = dict(orders(plan), **{"HER-1": {"build": [build({"red-a.txt": "a\n"}, "Add a")]},
                                   "HER-2": {"build": [build({"red-b.txt": "b\n"}, "Add b")]},
                                   "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="HER-3.started")]}})
    repo = Repo(td, "buildred", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("batch", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2 and "Halted: wave 1 does not build after its merge" in r.stdout, r.stdout + r.stderr
    m = repo.manifest()
    assert m["batch"]["wave_stage"] == "building" and repo.tickets() == [], m["batch"]
    assert not os.path.exists(os.path.join(repo.td, "HER-3.started")), "wave 2 opened on a red build"
    assert repo.has("red-a.txt") and repo.has("red-b.txt") and len(repo.wave_builds()) == 1
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and len(repo.wave_builds()) == 2, "a plain resume builds again: " + r.stdout
    repo.git("rm", "-q", "red-a.txt")
    repo.git("commit", "-qm", "fix the build")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3"] and repo.has("c.txt")


def test_resume_mid_build(td):
    """Killed during the post-wave build, after the merge commit, with the manifest not yet saying so:
    resume marks the specs landed by ancestry, merges nothing again and still builds."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "midbuild", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    open(os.path.join(repo.root, "hold-build"), "w").close()
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    wait_for(lambda: repo.wave_builds(), "the wave build")
    kill_driver(driver)
    os.remove(os.path.join(repo.root, "hold-build"))
    wait_for(lambda: not repo.held_lock("build"), "the orphan build")
    merge = repo.work_tip()

    def unsaved(m):
        m["batch"].update(wave_stage="merging", built_at=None)
        for s in m["subtasks"]:
            s["status"] = "built"
    repo.set_manifest(unsaved)
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.work_tip() == merge and len(repo.merges()) == 1, "nothing merged twice"
    assert repo.wave_builds() == [merge, merge], "the merged tree was built again"
    assert sorted(repo.tickets()) == ["HER-1", "HER-2"]


def test_resume_mid_merge(td):
    """Killed under the merge agent: resume waits for the orphan agent (it holds the orchestrator
    lock), undoes its merge with a rescue ref, merges again and lands once."""
    first = {"mark": "agent-on", "wait": ["go-agent"], "write": {"orphan.txt": "edit\n"}, "result": "DONE\nfixed"}
    second = {"write": {"shared.txt": "one\nA\nB\nthree\n"}, "result": "DONE\nkept both"}
    repo = Repo(td, "midmerge", conflict_script([first, second]), slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "agent-on")), "the merge agent")
    assert repo.manifest()["batch"]["merging"]["slot"] == "slot-b"
    kill_driver(driver)
    tip = repo.work_tip()
    resumed = repo.spawn("resume", repo.batch_dir())
    time.sleep(1.5)
    assert resumed.poll() is None and repo.held_lock("orchestrator"), "resume runs under a live merge agent"
    assert repo.work_tip() == tip and repo.prompt("merge-slot-b-w1.merge").count("=====") == 1
    repo.touch("go-agent")
    output = resumed.communicate(timeout=180)[0]
    resumed.stdout.close()
    assert resumed.returncode == 0, output
    assert repo.prompt("merge-slot-b-w1.merge").count("=====") == 2, "the merge ran again with a fresh agent"
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert repo.log().count("[HER-2] Change b") == 1 and len(repo.merges()) == 1
    assert not repo.has("orphan.txt") and not os.path.exists(os.path.join(repo.root, "orphan.txt")), "the orphan's edit survived"
    rescue = repo.git("for-each-ref", "--format=%(refname)", "refs/wf2/rescue/").splitlines()
    assert len(rescue) == 1 and repo.git("show", rescue[0] + ":orphan.txt") == "edit", rescue
    assert sorted(repo.tickets()) == ["HER-1", "HER-2"]
    repo.clean_root()


def test_merge_refused(td):
    """A merge git refuses to start (an untracked file it would overwrite) is no conflict: the batch
    halts with git's message, nothing parks, and a resume once the file is gone lands it."""
    repo = Repo(td, "refused", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo.spec("HER-1")
    repo.write("a.txt", "the user's own\n")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2 and "was refused" in r.stdout and "a.txt" in r.stdout, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "built" and repo.item(m, "HER-1")["tip"] and not repo.item(m, "HER-1").get("parked"), m["items"]
    assert m["batch"]["wave_stage"] == "merging" and not repo.git("branch", "--list", "parked/*")
    assert open(os.path.join(repo.root, "a.txt"), encoding="utf-8").read() == "the user's own\n"
    os.remove(os.path.join(repo.root, "a.txt"))
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("a.txt") and repo.tickets() == ["HER-1"]


def test_dirty_checkout_at_close(td):
    """A tracked edit in the orchestrator checkout at wave close halts the batch before the merge; a
    resume once it is clean merges."""
    repo = Repo(td, "dirtyclose", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="started", wait=["go"])]}}, slots=1)
    repo.spec("HER-1")
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started")), "the run")
    repo.write("seed.txt", "edited by the user\n")
    repo.touch("go")
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "has changes: seed.txt" in output, output
    assert not repo.has("a.txt") and repo.manifest()["batch"]["wave_stage"] == "merging"
    assert open(os.path.join(repo.root, "seed.txt"), encoding="utf-8").read() == "edited by the user\n"
    repo.git("checkout", "--", "seed.txt")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("a.txt") and repo.tickets() == ["HER-1"]


def test_dirty_slot_leaves_pool(td):
    """A dirty slot stays out of the pool and the batch runs on the others; with no slot left nothing
    runs. Dirt showing up mid-batch takes the slot out at its next move, and with it the last one: the
    batch halts naming what is stranded, and a resume with the slot clean finishes it."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    script.update(orders(task_plan(("HER-2", []), ("HER-3", ["HER-2"]))))
    repo = Repo(td, "dirty", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    with open(os.path.join(repo.slot_paths[0], "stray.txt"), "w") as f:
        f.write("x")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0 and "slot slot-a stays out of the pool: is dirty: stray.txt" in r.stdout, r.stdout
    assert repo.item(repo.manifest(), "HER-1")["slot"] == "slot-b" and repo.tickets() == ["HER-1"]
    assert os.path.exists(os.path.join(repo.slot_paths[0], "stray.txt")), "the dirt is left as it was"
    with open(os.path.join(repo.slot_paths[1], "stray.txt"), "w") as f:
        f.write("x")
    r = repo.driver("batch", "--kind", "task", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2 and "No slot can join the pool" in r.stdout, r.stdout
    assert not repo.has("b.txt"), "nothing ran"
    os.remove(os.path.join(repo.slot_paths[0], "stray.txt"))
    td_fwd = repo.td.replace("\\", "/")
    repo.reconfigure(transition='touch "%s/started-{id}"; while test -f "%s/hold-ticket"; do sleep 0.05; done; echo "ticket {id} x" >> "%s"'
                     % (td_fwd, td_fwd, repo.events))
    repo.git("worktree", "remove", "--force", repo.slot_paths[1])
    repo.touch("hold-ticket")
    driver = repo.spawn("batch", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-HER-2")), "HER-2's ticket call")
    with open(os.path.join(repo.slot_paths[0], "stray.txt"), "w") as f:
        f.write("x")
    repo.remove("hold-ticket")
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "Halted: no slot can take HER-3" in output and "stray.txt" in output, output
    assert "slot slot-b stays out of the pool: is no worktree" in output, output
    m = repo.manifest()
    assert repo.sub(m, "HER-2")["status"] == "closed" and repo.sub(m, "HER-3")["status"] == "pending", m["subtasks"]
    assert "Continue with: wf2.py resume" in output
    os.remove(os.path.join(repo.slot_paths[0], "stray.txt"))
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1", "HER-2", "HER-3"]


def test_stopped_run(td):
    """A capped run keeps its slot and diff, the other slot carries on, the ticket stays; a plain resume
    leaves it stopped, `--retry` resumes the run in its slot and it lands."""
    script = {"HER-1": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, {"result": "DONE\nsubject: Half\nA.\n"}]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "stopped", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "stopped" and repo.sub(m, "HER-1")["run_status"] == "capped"
    assert sorted(repo.tickets()) == ["HER-2", "HER-3"]
    assert os.path.isfile(os.path.join(repo.slot_paths[0], "half.txt")), "the diff stays for resume"
    assert m["batch"]["slots"][0]["lease"] == "i1"
    assert "wf2.py resume .claude/wf/runs/HER-1" in r.stdout, r.stdout
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and repo.sub(repo.manifest(), "HER-1")["status"] == "stopped"
    script["HER-1"]["build"].append(build({"half.txt": "whole\n"}, "Finish half"))
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("half.txt") and "HER-1" in repo.tickets() and repo.git("show", "main:half.txt") == "whole"


def test_stopped_keeps_slot(td):
    """One slot: a stopped spec pins it, and the finished spec below it in the stack still lands."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}]}}
    repo = Repo(td, "stoppedkeeps", script, slots=1)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "closed" and repo.has("a.txt") and repo.tickets() == ["HER-1"]
    assert repo.sub(m, "HER-2")["status"] == "stopped" and m["batch"]["slots"][0]["lease"] == "i2", m["batch"]["slots"]
    assert os.path.isfile(os.path.join(repo.slot_paths[0], "half.txt"))


def chain_graph(n, tier="simple"):
    graph = {"subtasks": [{"n": i, "title": "Part %d" % i, "spec": "subtasks/%d/spec.md" % i, "deps": [i - 1] if i > 1 else [], "tier": tier}
                          for i in range(1, n + 1)]}
    write = {"{run}/subtasks/%d/spec.md" % i: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % i for i in range(1, n + 1)}
    write["{run}/graph.json"] = json.dumps(graph)
    return write


def test_half_epic_stays(td):
    """One slot: a task, then an epic that stops at subtask 2 of 3. The task lands, no epic subtask
    does, the slot stays pinned; `resume --retry` finishes the epic in that slot and it lands in a
    later wave."""
    plan = {"specs": [{"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []}, {"spec": "epic.md", "kind": "epic", "after": []}]}
    script = dict(orders(plan), **{
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
        "HER-9": {"decompose": [{"write": chain_graph(3), "result": "DECOMPOSED"}]},
        "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1")]},
        "HER-9-s2": {"build": [{"write": {"f2.txt": "half\n"}, "subtype": "error_max_turns"}, build({"f2.txt": "2\n"}, "Add part 2")]},
        "HER-9-s3": {"build": [build({"f3.txt": "3\n"}, "Add part 3")]}})
    repo = Repo(td, "halfepic", script, slots=1)
    repo.spec("HER-1")
    write_epic_spec(repo)
    r = repo.driver("batch", "HER-1", "epic.md", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.has("a.txt") and repo.tickets() == ["HER-1"]
    assert not repo.has("f1.txt"), "a half-done epic landed"
    assert m["batch"]["slots"][0]["lease"] == "i2" and repo.item(m, "HER-9")["slot"] == "slot-a", m["batch"]["slots"]
    assert repo.sub(m, "HER-9-s1")["status"] == "built" and repo.sub(m, "HER-9-s2")["status"] == "stopped"
    assert repo.sub(m, "HER-9-s3")["status"] == "pending", "a later subtask ran after a stop"
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert all(repo.has("f%d.txt" % n) for n in (1, 2, 3)) and sorted(repo.tickets()) == ["HER-1", "HER-9"]
    m = repo.manifest()
    assert repo.item(m, "HER-9")["wave"] == 2, m["items"]
    assert repo.log()[0] == "[HER-9] Record the epic HER-9"


def test_retry_rewaves(td):
    """A wave-1 spec stops and its dependent is skipped while wave 2 runs on; `resume --retry` reruns it
    in the next wave, 3, and its dependent in wave 4."""
    plan = task_plan(("HER-1", []), ("HER-2", ["HER-1"]), ("HER-3", []), ("HER-4", ["HER-3"]))
    script = dict(orders(plan), **{
        "HER-1": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, build({"half.txt": "whole\n"}, "Finish half")]},
        "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]},
        "HER-4": {"build": [build({"d.txt": "d\n"}, "Add d")]}})
    repo = Repo(td, "rewave", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3", "HER-4"):
        repo.spec(t)
    r = repo.driver("batch", "HER-1", "HER-2", "HER-3", "HER-4", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.item(m, "HER-2")["status"] == "skipped" and repo.has("d.txt") and m["batch"]["wave"] == 2
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.item(m, "HER-1")["wave"] == 3 and repo.item(m, "HER-2")["wave"] == 4, m["items"]
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3", "HER-4"]


def test_behind_slot_waits(td):
    """A retried stopped spec finishes mid-wave in its pinned slot, which is behind the wave: that slot
    takes no other spec until the next wave opens."""
    script = {"HER-1": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, build({"half.txt": "whole\n"}, "Finish half")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="HER-3.started", wait=["go-3"])]},
              "HER-4": {"build": [build({"d.txt": "d\n"}, "Add d", mark="HER-4.started")]}}
    repo = Repo(td, "behind", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3", "HER-4"):
        repo.spec(t)
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2 and repo.has("b.txt"), r.stdout + r.stderr
    batch.write_inbox(repo.batch_dir(), {"specs": ["HER-3", "HER-4"], "kind": "task"})
    driver = repo.spawn("resume", repo.batch_dir(), "--retry")
    wait_for(lambda: repo.sub(repo.manifest(), "HER-1")["status"] == "built", "the retried run")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "HER-3.started")), "HER-3 in the other slot")
    time.sleep(1.5)
    assert not os.path.exists(os.path.join(repo.td, "HER-4.started")), "a slot behind the wave took new work"
    repo.touch("go-3")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0, output
    m = repo.manifest()
    assert repo.item(m, "HER-1")["slot"] == "slot-a" and repo.item(m, "HER-4")["slot"] == "slot-b", m["items"]
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3", "HER-4"]


def fan_script(extra=None):
    """1 -> {2, 3, 4} -> 5, written by the fake decompose agent."""
    graph = {"subtasks": [{"n": 1, "title": "Base", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "Two", "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"},
                          {"n": 3, "title": "Three", "spec": "subtasks/3/spec.md", "deps": [1], "tier": "simple"},
                          {"n": 4, "title": "Four", "spec": "subtasks/4/spec.md", "deps": [1], "tier": "simple"},
                          {"n": 5, "title": "Five", "spec": "subtasks/5/spec.md", "deps": [2, 3, 4], "tier": "simple"}]}
    specs = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n%s\n## Issue\ni\n## Success criteria\n- c\n" % (n, "gate-extra: Cls%d" % n if n in (2, 5) else "")
             for n in range(1, 6)}
    write = dict(specs)
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"epic": {"decompose": [{"write": write, "result": "DECOMPOSED\n5 subtasks"}]}}
    for n in range(1, 6):
        script["epic-s%d" % n] = {"build": [build({"f%d.txt" % n: "%d\n" % n}, "Add part %d" % n, "Shipped part %d as PART%dX." % (n, n))]}
    for key, value in (extra or {}).items():
        script[key] = value
    return script


def write_epic_spec(repo, name="epic.md", ticket=True, body="## Issue\ni\n\n## Success criteria\n- c\n"):
    repo.write(name, "# Epic\n\n%s\n%s" % ("**Ticket:** HER-9" if ticket else "", body))
    repo.git("add", "-A")
    repo.git("commit", "-qm", "epic spec")
    for s in repo.slot_paths:
        repo.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)


def test_fan_epic(td):
    """An epic's subtasks run one after another in its one slot, in topological order, each on the
    previous one's commit; then the record commit, and one fast-forward lands all of it. Upstream
    notes come from the slot's own tree."""
    script = {k.replace("epic", "HER-9"): v for k, v in fan_script().items()}
    repo = Repo(td, "fan", script, slots=3)
    write_epic_spec(repo)
    r = repo.driver("batch", "--kind", "epic", "epic.md", "--slots", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Outcome: done, batch" in r.stdout and "Record: archive/HER-9" in r.stdout, r.stdout
    log = repo.log()
    assert log[:6] == ["[HER-9] Record the epic HER-9"] + ["[HER-9] Add part %d" % n for n in (5, 4, 3, 2, 1)], log
    assert not repo.merges() and repo.wave_builds() == []
    m = repo.manifest()
    subs = sorted((s for s in m["subtasks"]), key=lambda s: s["local"])
    assert len({s["slot"] for s in subs}) == 1, "one slot ran the whole epic"
    for prev, nxt in zip(subs, subs[1:]):
        assert nxt["base"] == prev["commit"], "subtask %d did not start on %d's commit" % (nxt["local"], prev["local"])
    for n in range(1, 6):
        assert repo.has("f%d.txt" % n) and repo.has("archive/HER-9-s%d/manifest.json" % n)
    assert repo.has("archive/HER-9/manifest.json") and repo.has("archive/HER-9/graph.json")
    rec = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    assert rec["status"] == "done" and [s["n"] for s in rec["subtasks"]] == [1, 2, 3, 4, 5], rec["subtasks"]
    assert {s["n"]: s for s in rec["subtasks"]}[5]["deps"] == [2, 3, 4], "the record keeps the epic's own numbering"
    assert repo.tickets() == ["HER-9"]
    notes = repo.prompt("HER-9-s5.retrieve")
    assert "Upstream delivery notes" in notes and "Shipped part 2 as PART2X." in notes and "Shipped part 4 as PART4X." in notes, notes
    shipped = [ln for ln in notes.splitlines() if ln.startswith("Files it changed: ")]
    assert len(shipped) == 3 and "f2.txt" in shipped[0] and "f4.txt" in shipped[2], shipped
    assert not any("archive/" in ln for ln in shipped), "a subtask's own record is not what it shipped"
    assert "Never switch, rebase, reset, merge or push" in notes and "merges your branch when the wave ends" in notes
    assert "Upstream delivery notes" not in repo.prompt("HER-9-s1.retrieve"), "no deps, no notes"
    tip = repo.work_tip()
    assert [repo.slot_head(i) for i in range(3)] == [tip] * 3
    metrics = subprocess.run([sys.executable, os.path.join(SCRIPTS, "wf_metrics.py"), "--runs-dir", "archive", "--no-transcripts"],
                             cwd=repo.root, capture_output=True, text=True)
    assert metrics.returncode == 0, metrics.stderr
    assert len(repo.prompt("HER-9.decompose")) <= 3328, len(repo.prompt("HER-9.decompose"))


def test_linear_epic(td):
    """A chain in one slot alongside a task in the other: the epic's branch and the task's meet at the
    wave merge as one merge commit, which the wave builds once."""
    plan = {"specs": [{"spec": "epic.md", "kind": "epic", "after": []}, {"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []}]}
    script = dict(orders(plan), **{"HER-9": {"decompose": [{"write": chain_graph(3), "result": "DECOMPOSED"}]},
                                   "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}})
    for n in range(1, 4):
        script["HER-9-s%d" % n] = {"build": [build({"f%d.txt" % n: "%d\n" % n}, "Add part %d" % n)]}
    repo = Repo(td, "linear", script, slots=2)
    repo.spec("HER-1")
    write_epic_spec(repo)
    r = repo.driver("batch", "epic.md", "HER-1", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    assert all(s["slot"] == repo.item(m, "HER-9")["slot"] for s in m["subtasks"] if s.get("epic")), m["subtasks"]
    assert len(repo.merges()) == 1 and repo.wave_builds() == [repo.work_tip()], repo.log()
    assert sorted(repo.tickets()) == ["HER-1", "HER-9"]
    assert "Browser drive" not in repo.prompt("HER-9-s1.retrieve") and "Drive:" not in r.stdout, "no epic.drive, no drive"


def test_epic_conflict(td):
    """The epic's branch conflicts with a sibling task's branch at the wave merge: one merge agent
    resolves it. A decompose graph with a cycle runs nothing."""
    plan = {"specs": [{"spec": "epic.md", "kind": "epic", "after": []}, {"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []}]}
    graph = chain_graph(2)
    script = dict(orders(plan), **{"HER-9": {"decompose": [{"write": graph, "result": "DECOMPOSED"}]},
                                   "HER-9-s1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a")]},
                                   "HER-9-s2": {"build": [build({"d.txt": "d\n"}, "Add d")]},
                                   "HER-1": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b", mark="HER-1.started")]}})
    # The task is ready at once and takes slot-a while the epic decomposes; the epic's branch merges second.
    script["merge-slot-b-w1"] = {"merge": [{"result": "DONE\nkept both", "write": {"shared.txt": "one\nA\nB\nthree\n"}}]}
    repo2 = Repo(td, "epicconflict", script, slots=2)
    repo2.spec("HER-1")
    write_epic_spec(repo2)
    r = repo2.driver("batch", "epic.md", "HER-1", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo2.manifest()
    assert repo2.item(m, "HER-1")["slot"] == "slot-a" and repo2.item(m, "HER-9")["slot"] == "slot-b", m["items"]
    assert repo2.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert repo2.has("d.txt") and sorted(repo2.tickets()) == ["HER-1", "HER-9"]
    agents = [p for p in os.listdir(os.path.join(repo2.td, "prompts")) if p.startswith("merge-")]
    assert len(agents) == 1 and "stopped on conflicts in: shared.txt" in repo2.prompt(agents[0]), agents

    bad = json.loads(graph["{run}/graph.json"])
    bad["subtasks"][0]["deps"] = [2]
    write_bad = dict(graph, **{"{run}/graph.json": json.dumps(bad)})
    repo3 = Repo(td, "epicbad", {"HER-9": {"decompose": [{"write": write_bad, "result": "DECOMPOSED"}]}}, slots=1)
    write_epic_spec(repo3)
    r = repo3.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    assert r.returncode == 2 and "cycle" in r.stdout, r.stdout
    assert not [ln for ln in repo3.event_lines() if ln.startswith("gate ")]


def test_epic_drive(td):
    """With epic.drive the subtasks are told to leave their browser checks, and one drive agent takes
    them all on the epic's tree in its slot, before the merge: its report is recorded, what it edited
    is not."""
    graph = chain_graph(2)
    script = {"HER-9": {"decompose": [{"write": graph, "result": "DECOMPOSED"}]},
              "drive": {"drive": [{"write": {"seed.txt": "the drive agent was here\n", ".claude/wf/runs/HER-9-drive/a.png": "png"},
                                   "result": "```\nDONE\nshown:\n- grid one shows it | a.png\nfailed:\n- tab two is hidden | an empty strip\nmanual:\n```\n"}]}}
    for n, check in ((1, "grid one shows it"), (2, "tab two is hidden")):
        script["HER-9-s%d" % n] = {"build": [dict(build({"f%d.txt" % n: "%d\n" % n}, "Add part %d" % n),
                                                  result=done("Add part %d" % n) + "manual:\n- %s\n" % check)]}
    repo = Repo(td, "drive", script, slots=1, cfg={"epic": {"drive": True, "drive_docs": ["kb/drive.md"]},
                                                   "gate": {"drive": "capture {run}/drive-spec.json"}})
    write_epic_spec(repo)
    r = repo.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Drive: 1 shown, 1 failed, 0 left manual; evidence in " in r.stdout, r.stdout
    assert "Drive failed: tab two is hidden | an empty strip" in r.stdout, r.stdout
    assert "Run no browser drive in this subtask" in repo.prompt("HER-9-s1.retrieve")
    prompt = repo.prompt("drive.drive")
    assert "- grid one shows it" in prompt and "- tab two is hidden" in prompt and "### 2: Part 2" in prompt, prompt
    assert "capture .claude/wf/runs/HER-9-drive/drive-spec.json" in prompt and "Read `kb/drive.md` in full" in prompt, prompt
    assert repo.git("show", "main:seed.txt") == "seed", "what the drive agent edited is not merged"
    assert repo.git("status", "--porcelain", "--untracked-files=no", cwd=repo.slot_paths[0]) == "", "nor left in the slot"
    assert not os.path.exists(os.path.join(repo.slot_paths[0], ".claude/wf/runs/HER-9-drive")), "the evidence leaves the slot"
    batch = glob.glob(os.path.join(repo.root, ".claude/wf/runs/batch-*"))[0]
    assert os.path.exists(os.path.join(batch, "drive-HER-9/a.png")), "the evidence is kept in the batch dir"
    shown = repo.git("show", "--name-only", "--format=%s", "main")
    assert shown.startswith("Record the batch "), shown
    assert "manifest.json" in shown and "drive-HER-9" not in shown, "the batch commit holds the record, not the evidence: " + shown
    assert "tab two is hidden | an empty strip" in repo.git("show", "main:archive/HER-9/drive.md"), "the drive ran before the record"
    rec = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    assert [p["status"] for p in rec["phases"] if p["phase"] == "epic-drive"] == ["pass"], rec["phases"]
    assert repo.tickets() == ["HER-9"]


def test_tree_review(td):
    """With review.tree a batch that ends done is read once as a whole in the orchestrator checkout:
    the range runs from the batch's start, the drafts it wrote are listed, what it left outside them
    is named and not undone, and the next batch's review starts where this one ended."""
    report = ("```\nDONE\ndrafts:\n- .claude/wf/specs/d-one-home.md | one home for the lookup\n"
              "user:\n- anyone may run the export | a.txt:1\n```\n")
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "tree-review": {"tree_review": [{"write": {".claude/wf/specs/d-one-home.md": "# One home\n", "stray.txt": "x\n",
                                                         ".claude/wf/specs/old.md": "# Changed\n"},
                                               "result": report}]}}
    repo = Repo(td, "tree", script, slots=1, cfg={"review": {"tree": {"enabled": True, "docs": ["kb/structure.md"]}},
                                                  "decide": {"docs": ["kb/grants.md"]}})
    repo.spec("HER-1")
    repo.spec("HER-2")
    repo.write(".claude/wf/specs/old.md", "# Old\n")
    start = repo.git("rev-parse", "main")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    first = repo.git("rev-parse", "refs/wf2/tree-reviewed/main")
    assert first == repo.work_tip(), "the review ended on the tip the batch landed"
    assert "Tree review (%s..%s): 1 draft specs, 1 left to the user" % (start[:8], first[:8]) in r.stdout, r.stdout
    assert "Draft spec: .claude/wf/specs/d-one-home.md" in r.stdout and "Draft: .claude/wf/specs/d-one-home.md | one home" in r.stdout, r.stdout
    assert "For the user: anyone may run the export | a.txt:1" in r.stdout, r.stdout
    # A spec the agent changed is named too, though git cannot see it in the ignored drafts dir.
    assert "Left in the checkout by the review, not undone: stray.txt, .claude/wf/specs/old.md (edited)" in r.stdout, r.stdout
    assert os.path.exists(os.path.join(repo.root, "stray.txt")), "the user's checkout is never wiped"
    prompt = repo.prompt("tree-review.tree_review")
    assert "`%s..%s`" % (start, first) in prompt and "A batch has landed on `main`" in prompt, prompt
    assert "Read `kb/structure.md` first" in prompt and "Read `kb/grants.md`" in prompt, prompt
    assert "':(exclude).claude/wf' ':(exclude)archive'" in prompt and "At most 5" in prompt, prompt
    m = repo.manifest()
    assert [(x["phase"], x["status"], x["artifact"]) for x in m["phases"] if x["phase"] == "tree-review"] == [
        ("tree-review", "pass", "tree-review.md")], m["phases"]
    shown = repo.git("show", "--name-only", "--format=%s", "main")
    assert shown.startswith("Record the batch ") and "tree-review.md" in shown, "the report rides in the batch record: " + shown
    # The drafts dir is run bookkeeping, never dirt: the next batch starts, and reads on from `first`.
    os.remove(os.path.join(repo.root, "stray.txt"))
    r = repo.driver("batch", "--kind", "task", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    second = repo.git("rev-parse", "refs/wf2/tree-reviewed/main")
    assert second != first and "Tree review (%s..%s): 0 draft specs, 1 left to the user" % (first[:8], second[:8]) in r.stdout, r.stdout
    assert "`%s..%s`" % (first, second) in repo.prompt("tree-review.tree_review").split("=====")[1]
    # --no-review: nobody reads the tree either.
    repo.spec("HER-3")
    script["HER-3"] = {"build": [build({"c.txt": "c\n"}, "Add c")]}
    repo.write_script(script)
    r = repo.driver("batch", "--kind", "task", "HER-3", "--slots", "1", "--tier", "simple", "--no-review")
    assert r.returncode == 0 and "Tree review" not in r.stdout, r.stdout + r.stderr
    assert repo.git("rev-parse", "refs/wf2/tree-reviewed/main") == second


def test_tree_review_edges(td):
    """A tree review that returns no report costs the batch nothing: it ends done and recorded, says
    so, and leaves its range to the next review. Specs that join while the tree is read run when
    the review ends, and the tree is read again from where that review ended."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]},
              "tree-review": {"tree_review": [{"result": "I looked around."}]}}
    repo = Repo(td, "treeedge", script, slots=1, cfg={"review": {"tree": {"enabled": True}}})
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    start = repo.git("rev-parse", "main")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0 and "Outcome: done" in r.stdout, r.stdout + r.stderr
    assert "Tree review (%s..%s): no report, see tree-review.md" % (start[:8], repo.work_tip()[:8]) in r.stdout, r.stdout
    assert repo.git("rev-parse", "refs/wf2/tree-reviewed/main") == start, "a review with no report leaves its range to the next"
    assert repo.git("log", "-1", "--format=%s", "main").startswith("Record the batch "), "the batch is recorded all the same"
    assert [x["status"] for x in repo.manifest()["phases"] if x["phase"] == "tree-review"] == ["fail"]
    ok = "```\nDONE\ndrafts:\nuser:\n```\n"
    draft = ".claude/wf/specs/%s-first.md" % time.strftime("%Y-%m-%d")
    first = "```\nDONE\ndrafts:\n- %s | one home for the lookup\nuser:\n- anyone may run the export | a.txt:1\n```\n" % draft
    script["tree-review"] = {"tree_review": [{"mark": "reading", "wait": ["read-on"], "result": first, "write": {draft: "# First\n"}},
                                             {"result": ok}]}
    repo.write_script(script)
    driver = repo.spawn("batch", "--kind", "task", "HER-2", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "reading")), "the tree review running")
    r = repo.driver("batch", "add", "HER-3", "--kind", "task")
    assert r.returncode == 0, r.stdout + r.stderr
    repo.touch("read-on")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0 and "Outcome: done" in output, output
    assert "[HER-3] Add c" in repo.log(), "what joined while the tree was read still ran: " + output
    after_b, after_c = repo.git("rev-parse", "main^{/Add b}"), repo.work_tip()
    prompts = [x for x in repo.prompt("tree-review.tree_review").split("=====") if x.strip()]
    assert "`%s..%s`" % (start, after_b) in prompts[-2], "the failed review's range is read with the next batch's"
    assert "`%s..%s`" % (after_b, after_c) in prompts[-1], "the second read starts where the first ended"
    assert repo.git("rev-parse", "refs/wf2/tree-reviewed/main") == after_c
    assert [x["status"] for x in repo.manifest()["phases"] if x["phase"] == "tree-review"] == ["pass", "pass"]
    # Both reviews reach the report and the review file: the second does not replace the first.
    assert "Tree review (%s..%s): 1 draft specs, 1 left to the user" % (start[:8], after_b[:8]) in output, output
    assert "Draft spec: %s" % draft in output, output
    assert "For the user: anyone may run the export | a.txt:1" in output, output
    assert "Tree review (%s..%s): 0 draft specs, 0 left to the user" % (after_b[:8], after_c[:8]) in output, output
    body = open(os.path.join(repo.batch_dir(), "tree-review.md"), encoding="utf-8").read()
    assert body.count("# Tree review, ") == 2 and "anyone may run the export" in body, body
    # The second review's fence admits a new draft dated as its prompt says and nothing else: no
    # other spec of the dir, and not the first review's draft, which the dir held when it started.
    with open(os.path.join(repo.td, "prompts", "tree-review.tree_review.fence"), encoding="utf-8") as f:
        fence = {"WF2_ROLE": "tree_review", "WF2_EDIT_ONLY": f.read()}
    day = re.search(r"specs/(\d{4}-\d\d-\d\d)-<short-slug>", prompts[-1]).group(1)

    def edit(rel, env=fence):
        return wf2_hooks.denial({"tool_name": "Edit", "cwd": repo.root, "tool_input": {"file_path": os.path.join(repo.root, rel)}}, env)
    assert edit(".claude/wf/specs/%s-one-home.md" % day) is None, fence
    assert edit(draft), "an earlier review's draft is out of the next one's reach: %s" % fence
    assert edit(".claude/wf/specs/HER-1.md"), "a user's spec is out of the reviewer's reach"
    assert edit("a.txt")
    # A spec the user wrote the same day has a draft's name: refused by name, whatever its case.
    held = {"WF2_ROLE": "tree_review", "WF2_EDIT_ONLY": batch.draft_fence(".claude/wf/specs", "2026-01-02", {"2026-01-02-mine.md", "HER-1.md"})}
    assert edit(".claude/wf/specs/2026-01-02-mine.md", held) and edit(".claude/wf/specs/2026-01-02-Mine.md", held), held
    assert edit(".claude/wf/specs/2026-01-02-mine-too.md", held) is None and edit(".claude/wf/specs/2026-01-03-new.md", held), held
    bare = {"WF2_ROLE": "tree_review", "WF2_EDIT_ONLY": batch.draft_fence(".claude/wf/specs", "2026-01-02", {"HER-1.md"})}
    assert edit(".claude/wf/specs/2026-01-02-new.md", bare) is None and edit(".claude/wf/specs/HER-1.md", bare), bare


def test_review_always(td):
    """review.always reaches a simple run end to end: one that touched a listed path is reviewed and
    one that did not is closed without a review, in the same batch."""
    script = {"HER-1": {"build": [build({"sec/grant.txt": "g\n"}, "Add grant")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "always", script, slots=1, cfg={"review": {"always": ["sec/**"]}})
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0 and "Outcome: done" in r.stdout, r.stdout + r.stderr
    assert os.path.exists(os.path.join(repo.td, "prompts", "HER-1.review")), "a simple run on a review.always path is reviewed"
    assert not os.path.exists(os.path.join(repo.td, "prompts", "HER-2.review")), "a simple run elsewhere is not"
    assert repo.has("sec/grant.txt") and repo.has("b.txt")


EPIC_NOTES = ["Note %d: one long line of the epic-wide technical notes, the same for every part." % i for i in range(1, 11)]
EPIC_CRITERIA = ["- criterion %d of the epic, which subtask %d owns and must carry word for word" % (n, n) for n in (1, 2)]
TRIM_CFG = {"epic": {"spec_check": {"min_epic_bytes": 300, "max_shared": 0.5}}}
SIZING = {"areas": {"data": "entities", "logic": "rules", "screen": "views"}, "max_areas": 2, "max_seams": 2}
SPLIT_CFG = {"epic": {"sizing": SIZING}}


def trim_specs(n, notes, criteria=EPIC_CRITERIA):
    """The decompose agent's subtask specs for an epic of EPIC_NOTES: each carries `notes` and its own criterion."""
    return {"{run}/subtasks/%d/spec.md" % i: "# Part %d\n## Issue\ni\n## Technical notes\n%s\n## Success criteria\n%s\n"
            % (i, "\n".join(notes), criteria[i - 1]) for i in range(1, n + 1)}


def trim_repo(td, name, second, n=2, cfg=TRIM_CFG):
    """An epic whose decompose first copies every note into each of `n` subtask specs; `second` is
    what its session does when the driver asks it to trim. Returns the repo and the batch's result."""
    first = dict(chain_graph(n), **trim_specs(n, EPIC_NOTES))
    script = {"HER-9": {"decompose": [{"write": first, "result": "DECOMPOSED"}, second]}}
    for i in range(1, n + 1):
        script["HER-9-s%d" % i] = {"build": [build({"f%d.txt" % i: "%d\n" % i}, "Add part %d" % i)]}
    repo = Repo(td, name, script, slots=1, cfg=cfg)
    write_epic_spec(repo, body="## Issue\ni\n\n## Technical notes\n%s\n\n## Success criteria\n%s\n"
                    % ("\n".join(EPIC_NOTES), "\n".join(EPIC_CRITERIA[:n])))
    r = repo.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    return repo, r


def spec_check(repo):
    return json.loads(repo.git("show", "main:archive/HER-9/decompose-check.json"))


def test_spec_report(td):
    """The report over an epic and its subtask specs: the ratio, a section most subtasks copied whole,
    a criterion none carries, a re-wrapped and a twice-carried criterion that are not lost, and a
    seam path the checkout lacks."""
    rd = os.path.join(td, "specreport")
    notes = ["Note %d: a long line of the epic-wide notes that the subtasks were given whole." % i for i in range(1, 7)]
    own = ["Own %d: a long line that only the first subtask needs for its criteria." % i for i in range(1, 4)]
    files = {
        "spec.md": "# Epic\n\n## Issue\ni\n\n## Technical notes\n%s\n### Part one\n%s\n## Success criteria\n"
                   "- criterion one, wrapped over\n  two lines of the epic spec\n- criterion two is carried by two subtasks\n"
                   "- criterion three went missing\n" % ("\n".join(notes), "\n".join(own)),
        "subtasks/1/spec.md": "# One\n## Expected behaviour\n### Technical notes\n%s\n%s\n## Success criteria\n"
                              "- criterion one, wrapped over two lines\n  of the epic spec\n- criterion two is carried by two subtasks\n"
                              "## Seams\n- `src/here.cs`: `Here`\n- `src/gone.cs`: `Gone.Member`\n- the helper, by name only\n"
                              % ("\n".join(notes), "\n".join(own)),
        "subtasks/2/spec.md": "# Two\n### Technical notes\n%s\n## Success criteria\n- criterion two is carried by two subtasks\n"
                              "## Seams\n- src/here.cs: Here\n- reuse `src/here.cs`: `Helper`\n" % "\n".join(notes[:5]),
        "subtasks/3/spec.md": "# Three\n## Success criteria\n- a criterion of its own\n",
        "src/here.cs": "x"}
    for rel, body in files.items():
        os.makedirs(os.path.dirname(os.path.join(rd, rel)), exist_ok=True)
        with open(os.path.join(rd, rel), "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
    graph = {"subtasks": [{"n": n, "spec": "subtasks/%d/spec.md" % n, "deps": []} for n in (1, 2, 3)]}
    graph["subtasks"][0]["areas"] = ["screen", "data", "logic", "data"]
    graph["subtasks"][1]["areas"] = ["logic"]
    r = batch.spec_report(graph, rd, root=rd)
    sizes = [os.path.getsize(os.path.join(rd, "subtasks/%d/spec.md" % n)) for n in (1, 2, 3)]
    assert r["subtask_bytes"] == sum(sizes) and r["epic_bytes"] == os.path.getsize(os.path.join(rd, "spec.md")), r
    assert r["ratio"] == round(sum(sizes) / r["epic_bytes"], 2), r
    assert r["shared_share"] == round((sum(sizes) / r["epic_bytes"] - 1) / 2, 2), r
    assert r["sizes"] == {"1": {"bytes": sizes[0], "areas": ["data", "logic", "screen"], "seams": 3, "reuse": 0},
                          "2": {"bytes": sizes[1], "areas": ["logic"], "seams": 1, "reuse": 1},
                          "3": {"bytes": sizes[2], "areas": [], "seams": 0, "reuse": 0}}, r["sizes"]
    assert batch.oversized(r, SIZING) == [{"n": 1, "why": "3 areas (data, logic, screen), over 2; 3 `extend` seams, over 2"}]
    assert batch.oversized(r, dict(SIZING, areas={})) == [{"n": 1, "why": "3 `extend` seams, over 2"}], "no areas: seams alone"
    assert batch.oversized(r, core.DEFAULTS["epic"]["sizing"]) == []
    assert batch.sizing_text(core.DEFAULTS["epic"]["sizing"]) == "A subtask has at most 10 `extend` seams."
    assert "at most 2 of these areas" in batch.sizing_text(SIZING) and "`data` (entities); `logic`" in batch.sizing_text(SIZING)
    assert batch.graph_errors(dict(graph, subtasks=[dict(graph["subtasks"][0], areas="data")]), rd) == ["subtask 1 has areas data"]
    ask = batch.split_prompt(r, rd, batch.oversized(r, SIZING), SIZING, fat=True)
    assert "- subtask 1: 3 areas" in ask and "While you rewrite" in ask and "`## Technical notes`: epic lines 6-12" in ask, ask
    assert "at most 2 of these areas" in ask and "criterion three went missing" in ask and "{" not in ask, ask
    assert "While you rewrite" not in batch.split_prompt(r, rd, batch.oversized(r, SIZING), SIZING, fat=False)
    assert [(x["heading"], x["lines"]) for x in r["shared"]] == [("## Technical notes", "6-12")], r["shared"]
    assert r["lost"] == ["- criterion three went missing"], r["lost"]
    assert r["seams_missing"] == {"1": ["src/gone.cs"]}, r["seams_missing"]
    with open(os.path.join(rd, "graph.json"), "w", encoding="utf-8") as f:
        json.dump(graph, f)
    assert batch.load_graph(rd) == (graph, []) and batch.load_graph(os.path.join(rd, "src"))[0] is None
    ask = batch.trim_prompt(r, rd, 0.2)
    assert "The 3 subtask specs" in ask and "this\nproject allows 20%" in ask, ask
    assert "- `## Technical notes`: epic lines 6-12" in ask and "\n- criterion three went missing\n" in ask, ask
    assert "- subtask 1: src/gone.cs" in ask and "{" not in ask, ask
    assert "do not exist" not in batch.trim_prompt(dict(r, seams_missing={}, lost=[]), rd, 0.2)


def test_decompose_trim(td):
    """Subtask specs over the ratio: the decompose session is asked once to trim them, told which epic
    section they share, and its second result is what the subtasks build from. A trim that drops a
    criterion, and one that is capped, put the first specs back. An epic under the size floor is left alone."""
    thin = trim_specs(2, EPIC_NOTES[:1])
    repo, r = trim_repo(td, "trim", {"write": thin, "result": "DECOMPOSED\n1 0\n2 0"})
    asked = repo.prompt("HER-9.decompose").split("=====")
    assert len(asked) == 3 and "`## Technical notes`: epic lines" in asked[1] and "graph.json` as it is" in asked[1], asked[1:]
    assert repo.git("show", "main:archive/HER-9/subtasks/2/spec.md") == thin["{run}/subtasks/2/spec.md"].strip()
    check = spec_check(repo)
    assert check["trim"] == "kept" and check["first_ratio"] > 1.5 > check["ratio"] and not check["lost"], check
    assert check["shared_share"] < 0.5 and check["oversized"] == [] and "split" not in check, check
    rec = [p for p in wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))["phases"] if p["phase"] == "decompose"]
    assert len(rec) == 1 and rec[0]["spec_ratio"] == check["ratio"] and len(rec[0]["sessions"]) == 2, rec
    assert rec[0]["spec_shared"] == check["shared_share"] and rec[0]["subtasks"] == 2 and rec[0]["oversized"] == 0, rec
    assert "asking the decompose to trim" in r.stdout and "after the trim" not in r.stdout, r.stdout
    notes = repo.prompt("HER-9-s1.retrieve")
    assert "## Epic spec" in notes and "/HER-9/spec.md` is the epic this subtask was cut from" in notes, notes
    assert not repo.has("archive/HER-9/decompose-first/graph.json"), "the copy set aside is gone"

    fat = trim_specs(2, EPIC_NOTES)["{run}/subtasks/2/spec.md"].strip()
    dropped = trim_specs(2, EPIC_NOTES[:1], [EPIC_CRITERIA[0], "- reworded beyond recognition"])
    repo, r = trim_repo(td, "trimlost", {"write": dropped, "result": "DECOMPOSED"})
    assert repo.git("show", "main:archive/HER-9/subtasks/2/spec.md") == fat, "a trim that cost a criterion is undone"
    check = spec_check(repo)
    assert check["trim"] == "restored: the trim lost 1 criteria" and check["ratio"] > 1.5, check
    assert "after the trim (restored" in r.stdout, r.stdout

    repo, r = trim_repo(td, "trimcapped", {"write": thin, "subtype": "error_max_turns"})
    assert repo.git("show", "main:archive/HER-9/subtasks/2/spec.md") == fat, "a trim that was cut short is undone"
    assert spec_check(repo)["trim"] == "restored: the trim did not finish", spec_check(repo)

    repo, r = trim_repo(td, "trimsmall", {"result": "DECOMPOSED"}, cfg=None)
    assert len(repo.prompt("HER-9.decompose").split("=====")) == 2, "a small epic's decompose is not asked again"
    check = spec_check(repo)
    assert "trim" not in check and check["ratio"] > 1.5, check


def split_graph(areas, n=2):
    """A chain of `n` subtasks; subtask i works in `areas[i - 1]`."""
    subs = [{"n": i, "title": "Part %d" % i, "spec": "subtasks/%d/spec.md" % i, "deps": [i - 1] if i > 1 else [],
             "tier": "simple", "areas": areas[i - 1]} for i in range(1, n + 1)]
    return json.dumps({"subtasks": subs})


def split_specs(criteria):
    """One subtask spec per entry of `criteria`, each a list of that subtask's criteria."""
    return {"{run}/subtasks/%d/spec.md" % i: "# Part %d\n## Issue\ni\n## Success criteria\n%s\n## Seams\n- extend `f.txt`: `F`\n"
            % (i, "\n".join(c)) for i, c in enumerate(criteria, 1)}


def split_repo(td, name, second, built=2, cfg=SPLIT_CFG, notes=()):
    """An epic whose decompose first puts three areas into subtask 1 of 2; `second` is what its
    session does when the driver asks it to split, `built` how many subtasks then run."""
    first = dict(split_specs([EPIC_CRITERIA[:1], EPIC_CRITERIA[1:]]),
                 **{"{run}/graph.json": split_graph([["data", "logic", "screen"], ["screen"]])})
    if notes:
        first.update(trim_specs(2, list(notes)))
    script = {"HER-9": {"decompose": [{"write": first, "result": "DECOMPOSED"}, second]}}
    for i in range(1, built + 1):
        script["HER-9-s%d" % i] = {"build": [build({"f%d.txt" % i: "%d\n" % i}, "Add part %d" % i)]}
    repo = Repo(td, name, script, slots=1, cfg=cfg)
    write_epic_spec(repo, body="## Issue\ni\n\n## Technical notes\n%s\n\n## Success criteria\n%s\n"
                    % ("\n".join(EPIC_NOTES), "\n".join(EPIC_CRITERIA)))
    r = repo.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    return repo, r


def test_decompose_split(td):
    """A subtask over the size limits: the decompose session is asked once to split it and the
    subtasks of its second graph are what runs. A split that leaves a graph that cannot run, one
    that drops a criterion, and one that is capped put the first subtasks back. An epic both too
    wide and too fat gets the one follow-up, the split, with the trim in it."""
    three = dict(split_specs([EPIC_CRITERIA[:1], ["- a criterion the split added"], EPIC_CRITERIA[1:]]),
                 **{"{run}/graph.json": split_graph([["data", "logic"], ["screen"], ["screen"]], 3)})
    repo, r = split_repo(td, "split", {"write": three, "result": "DECOMPOSED"}, built=3)
    asked = repo.prompt("HER-9.decompose").split("=====")
    assert "at most 2 of these areas" in asked[0] and "`data` (entities)" in asked[0] and "{sizing}" not in asked[0], asked[0]
    assert len(asked) == 3 and "- subtask 1: 3 areas (data, logic, screen), over 2" in asked[1], asked[1:]
    assert "While you rewrite" not in asked[1], asked[1]
    check = spec_check(repo)
    assert check["split"] == "kept" and check["first_subtasks"] == 2 and check["oversized"] == [] and "trim" not in check, check
    assert sorted(check["sizes"]) == ["1", "2", "3"] and check["sizes"]["1"]["areas"] == ["data", "logic"], check["sizes"]
    rec = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    dec = [p for p in rec["phases"] if p["phase"] == "decompose"]
    assert len(dec) == 1 and dec[0]["subtasks"] == 3 and dec[0]["oversized"] == 0 and len(dec[0]["sessions"]) == 2, dec
    subs = {s["n"]: s for s in rec["subtasks"]}
    assert [subs[n]["areas"] for n in (1, 2, 3)] == [["data", "logic"], ["screen"], ["screen"]], subs
    assert [(subs[n]["seams"], subs[n]["files"], subs[n]["lines"]) for n in (1, 2, 3)] == [(1, 1, 1)] * 3, subs
    assert "asking the decompose to split" in r.stdout and "after the split" not in r.stdout, r.stdout
    assert repo.git("show", "main:f3.txt") == "3", "the third subtask of the split ran"

    cyclic = dict(three, **{"{run}/graph.json": json.dumps({"subtasks": [
        {"n": 1, "spec": "subtasks/1/spec.md", "deps": [2]}, {"n": 2, "spec": "subtasks/2/spec.md", "deps": [1]}]})})
    repo, r = split_repo(td, "splitbad", {"write": cyclic, "result": "DECOMPOSED"})
    check = spec_check(repo)
    assert check["split"].startswith("restored: the split left a graph that cannot run"), check
    assert [x["n"] for x in check["oversized"]] == [1] and sorted(check["sizes"]) == ["1", "2"], check
    assert not repo.has("archive/HER-9/subtasks/3/spec.md"), "the specs of the refused split are gone"
    assert "after the split (restored" in r.stdout, r.stdout

    lost = dict(split_specs([EPIC_CRITERIA[:1], ["- reworded"], ["- beyond recognition"]]), **{"{run}/graph.json": three["{run}/graph.json"]})
    repo, r = split_repo(td, "splitlost", {"write": lost, "result": "DECOMPOSED"})
    assert spec_check(repo)["split"] == "restored: the split lost 1 criteria", spec_check(repo)

    repo, r = split_repo(td, "splitcapped", {"write": three, "subtype": "error_max_turns"})
    assert spec_check(repo)["split"] == "restored: the split did not finish", spec_check(repo)
    assert len(wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))["subtasks"]) == 2

    both = {"epic": {"sizing": SIZING, "spec_check": TRIM_CFG["epic"]["spec_check"]}}
    wide = dict(trim_specs(3, EPIC_NOTES[:1], [EPIC_CRITERIA[0], "- a criterion the split added", EPIC_CRITERIA[1]]),
                **{"{run}/graph.json": three["{run}/graph.json"]})
    repo, r = split_repo(td, "splitfat", {"write": wide, "result": "DECOMPOSED"}, built=3, cfg=both, notes=EPIC_NOTES)
    asked = repo.prompt("HER-9.decompose").split("=====")
    assert len(asked) == 3 and "- subtask 1: 3 areas" in asked[1] and "While you rewrite" in asked[1], asked[1:]
    assert "`## Technical notes`: epic lines" in asked[1], asked[1]
    check = spec_check(repo)
    assert check["split"] == "kept" and "trim" not in check and check["shared_share"] < 0.5, check


def test_plan_errors(td):
    """The order agent's plan: every spec once, a known kind, `after` naming a spec or a batch id, no cycle."""
    ok = {"specs": [{"spec": "a.md", "kind": "task", "after": []}, {"spec": "b.md", "kind": "epic", "after": ["a.md", "OLD-1"]}]}
    assert batch.plan_errors(ok, ["a.md", "b.md"], ["OLD-1"]) == []
    assert "each of" in batch.plan_errors({"specs": ok["specs"][:1]}, ["a.md", "b.md"], [])[0]
    bad = {"specs": [{"spec": "a.md", "kind": "big", "after": ["x"]}]}
    assert len(batch.plan_errors(bad, ["a.md"], [])) == 2
    loop = {"specs": [{"spec": "a.md", "kind": "task", "after": ["b.md"]}, {"spec": "b.md", "kind": "task", "after": ["a.md"]}]}
    assert "cycle" in batch.plan_errors(loop, ["a.md", "b.md"], [])[0]
    assert batch.plan_errors([], ["a.md"], []) == ["no specs list"]


def test_mixed_batch(td):
    """Tasks and an epic ordered by the order agent: the epic follows a task, so it is in wave 2 and
    decomposes only once wave 1 closed; the other task runs in wave 1; every ticket moves once."""
    plan = {"specs": [{"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []},
                      {"spec": "epic.md", "kind": "epic", "after": [".claude/wf/specs/HER-1.md"]},
                      {"spec": ".claude/wf/specs/HER-2.md", "kind": "task", "after": []}]}
    script = dict(orders(plan), **{
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
        "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
        "HER-9": {"decompose": [{"write": chain_graph(2), "result": "DECOMPOSED", "mark": "decomposing"}]},
        "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1")]},
        "HER-9-s2": {"build": [build({"f2.txt": "2\n"}, "Add part 2")]}})
    repo = Repo(td, "mixed", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    write_epic_spec(repo)
    r = repo.driver("batch", "HER-1", "epic.md", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "HER-9 (epic, wave 2): done" in r.stdout and "HER-2 (task, wave 1): done" in r.stdout, r.stdout
    assert "Slots (driver ran " in r.stdout and ", idle " in r.stdout, r.stdout
    order = repo.prompt("order-1.order")
    assert "`epic.md`" in order and "`.claude/wf/specs/HER-2.md`" in order, order
    m = repo.manifest()
    item = {i["id"]: i for i in m["items"]}
    assert item["HER-9"]["after"] == [item["HER-1"]["k"]] and item["HER-9"]["wave"] == 2
    assert mtime(repo, "decomposing") >= mtime(repo, "HER-1.merged"), "the epic decomposed before wave 1 closed"
    assert check_ancestor(repo, item["HER-1"]["tip"], repo.sub(m, "HER-9-s1")["base"]), "the epic did not start from its prerequisite"
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-9"]
    assert all(repo.has(f) for f in ("a.txt", "b.txt", "f1.txt", "f2.txt")) and repo.has("archive/HER-9/manifest.json")


def test_priority(td):
    """One slot: a task ready at once takes it while the epic decomposes, the epic stacks on it, and a
    spec of wave 2 waits for wave 1 to close, slot or no slot."""
    plan = {"specs": [{"spec": "epic.md", "kind": "epic", "after": []},
                      {"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []},
                      {"spec": ".claude/wf/specs/HER-2.md", "kind": "task", "after": [".claude/wf/specs/HER-1.md"]}]}
    script = dict(orders(plan), **{
        "HER-9": {"decompose": [{"write": chain_graph(2), "result": "DECOMPOSED"}]},
        "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1")]},
        "HER-9-s2": {"build": [build({"f2.txt": "2\n"}, "Add part 2", mark="s2-started")]},
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="HER-1.started")]},
        "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", mark="HER-2.started")]}})
    repo = Repo(td, "priority", script, slots=1)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    write_epic_spec(repo)
    r = repo.driver("batch", "epic.md", "HER-1", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-9-s1")["base"] == repo.item(m, "HER-1")["tip"], "the epic stacked on the task"
    assert mtime(repo, "HER-2.started") > mtime(repo, "HER-1.merged") and mtime(repo, "HER-2.started") > mtime(repo, "s2-started")
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-9"]


def test_batch_add(td):
    """Specs join a running batch through the order agent, which sees what the batch holds. One with no
    unlanded prerequisite joins the running wave, and `--first` puts it ahead of the wave's waiting
    specs; nothing running is interrupted. A second driver is refused and pointed at `batch add`."""
    plan1 = task_plan(("HER-1", []), ("HER-4", []), ("HER-2", ["HER-1"]))
    plan2 = task_plan(("HER-3", []))
    script = dict(orders(plan1, plan2), **{
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="HER-1.started", wait=["go-1"])]},
        "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", mark="HER-2.started")]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="HER-3.started")]},
        "HER-4": {"build": [build({"e.txt": "e\n"}, "Add e", mark="HER-4.started")]}})
    repo = Repo(td, "batchadd", script, slots=1)
    for t in ("HER-1", "HER-2", "HER-3", "HER-4"):
        repo.spec(t)
    driver = repo.spawn("batch", "HER-1", "HER-4", "HER-2", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "HER-1.started")), "HER-1 running")
    r = repo.driver("batch", "HER-3", "--slots", "1")
    assert r.returncode == 2 and "batch add" in r.stdout, r.stdout
    r = repo.driver("batch", "add", "HER-3", "--first")
    assert r.returncode == 0 and "the running driver orders them in" in r.stdout, r.stdout + r.stderr
    wait_for(lambda: any(i["id"] == "HER-3" for i in repo.manifest()["items"]), "HER-3 joined")
    assert "`HER-1` (task, active)" in repo.prompt("order-2.order"), "the order agent sees the batch"
    repo.touch("go-1")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0 and "HER-3 joins: task, wave 1" in output, output
    assert mtime(repo, "HER-1.started") < mtime(repo, "HER-3.started") < mtime(repo, "HER-4.started") < mtime(repo, "HER-2.started"), \
        "--first went ahead of the wave's waiting spec, and wave 2 after both"
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3", "HER-4"]


def test_late_epic(td):
    """An epic added by `batch add` while wave 1 runs joins that wave: it decomposes, takes the free
    slot and lands with the wave."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="HER-1.started", wait=["go-1"])]},
              "HER-9": {"decompose": [{"write": chain_graph(2), "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1")]},
              "HER-9-s2": {"build": [build({"f2.txt": "2\n"}, "Add part 2", mark="s2-done")]}}
    repo = Repo(td, "lateepic", script, slots=2)
    repo.spec("HER-1")
    write_epic_spec(repo)
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "--slots", "2", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "HER-1.started")), "HER-1 running")
    r = repo.driver("batch", "add", "epic.md", "--kind", "epic")
    assert r.returncode == 0, r.stdout + r.stderr
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "s2-done")), "the epic's last subtask", 180)
    repo.touch("go-1")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0 and "HER-9 joins: epic, wave 1" in output, output
    assert "HER-9 (epic, wave 1): done" in output and sorted(repo.tickets()) == ["HER-1", "HER-9"], output


def test_resume_queue(td):
    """A killed driver: an orphaned run that finishes is taken as built, a dead one mid-build is
    resumed, a live driver refuses a second one; nothing runs twice, each ticket moves once."""
    script = {"HER-1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), mark="started-a", wait=["go-a"]), build({"a.txt": "a2\n"}, "Add a again")]},
              "HER-2": {"build": [dict(build({"b.txt": "b\n"}, "Add b"), mark="started-b", wait=["go-b"])]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "resume", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-a")) and os.path.exists(os.path.join(repo.td, "started-b")), "both builds")
    wait_for(lambda: all(repo.sub(repo.manifest(), t).get("pid") for t in ("HER-1", "HER-2")), "the run pids")
    m = repo.manifest()
    kill_driver(driver)
    wf_verify._kill_tree(repo.sub(m, "HER-1")["pid"])
    wait_for(lambda: not wf_verify._alive(repo.sub(m, "HER-1")["pid"]), "the dead run")
    b_slot = repo.slot_paths[[s["name"] for s in m["batch"]["slots"]].index(repo.sub(m, "HER-2")["slot"])]
    b_head = repo.git("rev-parse", "HEAD", cwd=b_slot)
    repo.touch("go-b")
    wait_for(lambda: repo.git("rev-parse", "HEAD", cwd=b_slot) != b_head, "the orphan's commit")
    wait_for(lambda: not wf_verify._alive(repo.sub(m, "HER-2")["pid"]), "the orphan's exit")
    assert not repo.tickets() and repo.log()[0] == "seed", "nothing merged while the driver was dead"
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3"], repo.tickets()
    assert repo.git("show", "main:a.txt") == "a2", "the dead run was resumed, not reused"
    assert repo.log().count("[HER-2] Add b") == 1
    assert repo.prompt("HER-2.build").count("=====") == 1, "the finished run was not run again"
    assert repo.prompt("HER-1.build").count("=====") == 2
    assert repo.manifest()["status"] == "done"
    repo2 = Repo(td, "resume-live", {"HER-1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), mark="started-a", wait=["go-a"])]}}, slots=1)
    repo2.spec("HER-1")
    driver = repo2.spawn("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo2.td, "started-a")), "the build")
    wait_for(lambda: core_held_in(repo2, batch.DRIVER_LOCK), "the driver lock")
    r = repo2.driver("resume", repo2.batch_dir())
    assert r.returncode == 2 and "already running" in r.stdout, r.stdout + r.stderr
    repo2.touch("go-a")
    assert driver.wait(timeout=120) == 0
    driver.stdout.close()


def test_resume_epic(td):
    """Killed mid-epic: the finished subtask stays, the killed one resumes in the epic's slot, the rest
    follow in order, and the epic lands once."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [1, 2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in range(1, 4)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-9-s2": {"build": [dict(build({"b.txt": "b\n"}, "Add b"), mark="started-2", wait=["go-2"]), build({"b.txt": "b2\n"}, "Add b again")]},
              "HER-9-s3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "resumeepic", script, slots=2)
    write_epic_spec(repo)
    driver = repo.spawn("batch", "--kind", "epic", "epic.md", "--slots", "2")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-2")), "subtask 2")
    wait_for(lambda: repo.sub(repo.manifest(), "HER-9-s2").get("pid"), "the run pid")
    m = repo.manifest()
    kill_driver(driver)
    wf_verify._kill_tree(repo.sub(m, "HER-9-s2")["pid"])
    wait_for(lambda: not repo.held_lock("slot-" + repo.item(m, "HER-9")["slot"]), "the dead run")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    log = repo.log()
    assert log[:4] == ["[HER-9] Record the epic HER-9", "[HER-9] Add c", "[HER-9] Add b again", "[HER-9] Add a"], log
    assert repo.tickets() == ["HER-9"] and repo.prompt("HER-9-s1.build").count("=====") == 1


def test_epic_dirty_resume(td):
    """Killed while an epic runs in one slot: dirt in the other, idle slot keeps that slot out, untouched,
    and the epic finishes in its own slot under the lease it kept."""
    script = {"HER-9": {"decompose": [{"write": chain_graph(2), "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), mark="started-1", wait=["go-1"])]},
              "HER-9-s2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "epicdirty", script, slots=2)
    write_epic_spec(repo)
    driver = repo.spawn("batch", "--kind", "epic", "epic.md", "--slots", "2")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-1")), "subtask 1")
    kill_driver(driver)
    m = repo.manifest()
    own = repo.item(m, "HER-9")["slot"]
    other = next(s for s in m["batch"]["slots"] if s["name"] != own)
    stray = os.path.join(other["path"], "sibling-stray.txt")
    with open(stray, "w") as f:
        f.write("x")
    repo.touch("go-1")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert "sibling-stray.txt" in r.stdout and os.path.exists(stray), "resume wiped the other slot"
    assert repo.has("a.txt") and repo.has("b.txt") and repo.tickets() == ["HER-9"]
    assert all(s.get("lease") is None for s in repo.manifest()["batch"]["slots"])


def test_unmerged_tip_refused(td):
    """Commits on a slot branch that neither the integration branch nor a parked branch holds: refused
    by a new batch and by `slot add`, naming the commit; every commit stays on its branch. One a parked
    branch holds is safe to move off."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo = Repo(td, "unmerged", script, slots=1)
    repo.spec("HER-1")
    slot = repo.slot_paths[0]
    repo.git("commit", "-q", "--allow-empty", "-m", "a human's work", cwd=slot)
    human = repo.git("rev-parse", "HEAD", cwd=slot)
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2 and "No slot can join" in r.stdout and human[:8] in r.stdout and "wt/slot-a" in r.stdout, r.stdout + r.stderr
    assert repo.git("rev-parse", "wt/slot-a") == human and repo.log()[0] == "seed"
    repo.git("branch", "wt/other", human)
    fresh = os.path.join(repo.td, "slot-fresh").replace("\\", "/")
    r = repo.driver("slot", "add", fresh, "--no-build", "--branch", "wt/other", "--database", "db_f", "--port", "5999")
    assert r.returncode != 0 and human[:8] in r.stdout + r.stderr, r.stdout + r.stderr
    assert repo.git("rev-parse", "wt/other") == human and not os.path.exists(fresh)
    repo.git("branch", "parked/kept-by-hand", human)
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("rev-parse", "parked/kept-by-hand") == human and repo.has("a.txt")


def test_parked_kept(td):
    """A parked branch from before is not overwritten; a human's fix committed on this batch's parked
    branch lands through `--retry` with no second merge agent, and the parked branch then goes."""
    script = conflict_script([{"result": "BLOCKED: A or B"}])
    repo = Repo(td, "parked", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    repo.git("branch", "parked/slot-b-w1", "main")
    older = repo.git("rev-parse", "parked/slot-b-w1")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    item = repo.item(repo.manifest(), "HER-2")
    assert repo.git("rev-parse", "parked/slot-b-w1") == older, "an existing parked branch was overwritten"
    assert item["parked"] == "parked/slot-b-w1-2" and repo.git("show", "parked/slot-b-w1-2:shared.txt").splitlines()[1] == "B"
    assert "parked/slot-b-w1-2" in r.stdout

    fix = os.path.join(repo.td, "fix").replace("\\", "/")
    repo.git("worktree", "add", "-q", fix, "parked/slot-b-w1-2")
    subprocess.run(["git", "merge", "-q", "main"], cwd=fix, capture_output=True)
    with open(os.path.join(fix, "shared.txt"), "w", newline="\n") as f:
        f.write("one\nA\nB by hand\nthree\n")
    with open(os.path.join(fix, "human.txt"), "w", newline="\n") as f:
        f.write("h\n")
    repo.git("add", "-A", cwd=fix)
    repo.git("commit", "-qm", "the fix by hand", cwd=fix)
    repo.git("worktree", "remove", "--force", fix)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B by hand", "three"] and repo.has("human.txt")
    assert repo.log().count("[HER-2] Change b") == 1, repo.log()
    # Wave 1's merge agent ran twice: its question, then the fallback ruling it could not merge on either.
    assert repo.prompt("merge-slot-b-w1.merge").count("=====") == 2 and "merge-parked_slot-b-w1-2-w2.merge" not in os.listdir(
        os.path.join(repo.td, "prompts")), "the human's fix needs no agent"
    assert "narrowest option" in repo.prompt("merge-slot-b-w1.merge") and "A or B" in repo.prompt("merge-slot-b-w1.decide")
    assert "parked/slot-b-w1-2" not in repo.git("branch", "--list", "parked/*") and repo.git("rev-parse", "parked/slot-b-w1") == older
    ticket_after_land(repo, repo.item(repo.manifest(), "HER-2"), "HER-2")


def test_agent_commit_not_merged(td):
    """An agent's commit followed by a capped run never lands at the wave close: only the run's green
    close finishes a spec."""
    commit = [["add", "-A"], ["commit", "-qm", "the agent committed"]]
    script = {"HER-1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), git=commit, subtype="error_max_turns"), {"result": "DONE\nsubject: A\nA.\n"}]}}
    repo = Repo(td, "agentcommit", script, slots=1)
    repo.spec("HER-1")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    sub = repo.sub(m, "HER-1")
    assert sub["status"] == "stopped" and "did not close" in sub["stop"], sub
    assert not repo.has("a.txt") and not repo.tickets() and m["batch"]["slots"][0]["lease"] == "i1"
    assert "the agent committed" in repo.log("wt/slot-a") and "did not close" in r.stdout, r.stdout


def test_ticket_once(td):
    """Across a kill a ticket call neither repeats nor overlaps: an orphaned call holds the orchestrator
    lock until it ends, a journal skips what ran, a repeat after a closed spec moves nothing. With the
    call killed too and no tracker to ask, it is not repeated and says so; with `state`, a call that
    landed is not repeated and a ticket a human advanced stays. A retried comment is told to look
    before it posts."""
    gapped = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", gaps="- half | needs a user decision")]},
              "HER-1.close": {"comment": [{"result": "commented"}]}}
    repo = Repo(td, "ticketorphan", gapped, slots=1)
    td_fwd = repo.td.replace("\\", "/")
    holding = 'touch "%s/started-{id}"; while test -f "%s/hold-ticket"; do sleep 0.05; done; ' % (td_fwd, td_fwd)
    repo.reconfigure(transition=holding + 'echo "ticket {id} x" >> "%s"' % repo.events)
    repo.spec("HER-1")
    repo.touch("hold-ticket")
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-HER-1")), "the transition")
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "landed"
    kill_driver(driver)
    resumed = repo.spawn("resume", repo.batch_dir())
    time.sleep(1.5)
    assert resumed.poll() is None and repo.tickets() == [], "resume runs alongside the orphaned ticket call"
    repo.remove("hold-ticket")
    output = resumed.communicate(timeout=120)[0]
    resumed.stdout.close()
    assert resumed.returncode == 0, output
    assert repo.tickets() == ["HER-1"], repo.tickets()
    assert repo.prompt("HER-1.close.comment").count("=====") == 1, "one comment"
    repo.set_manifest(lambda m: m["subtasks"][0].update(status="landed"))
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1"] and repo.prompt("HER-1.close.comment").count("=====") == 1, "a journal skips what ran"

    repo2 = Repo(td, "ticketkilled", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    td2 = repo2.td.replace("\\", "/")
    repo2.reconfigure(transition='touch "%s/started-{id}"; while test -f "%s/hold-ticket"; do sleep 0.05; done; echo "ticket {id} x" >> "%s"' % (td2, td2, repo2.events))
    repo2.spec("HER-1")
    repo2.touch("hold-ticket")
    driver = repo2.spawn("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo2.td, "started-HER-1")), "the transition")
    pids = repo2.pids("orchestrator")
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo2.held_lock("orchestrator"), "the ticket call's death")
    repo2.remove("hold-ticket")
    r = repo2.driver("resume", repo2.batch_dir())
    assert r.returncode == 0 and "not repeated" in r.stdout, r.stdout + r.stderr
    m = repo2.manifest()
    assert repo2.tickets() == [] and repo2.sub(m, "HER-1")["status"] == "closed", "the killed close finishes without a second call"

    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo3 = Repo(td, "ticketstate", script, slots=1)
    td3 = repo3.td.replace("\\", "/")
    repo3.reconfigure(state='cat "%s/state-{id}.txt"' % td3, move_from="^Open$",
                      transition='echo "ticket {id} x" >> "%s"; echo Moved > "%s/state-{id}.txt"; touch "%s/started-{id}"; '
                                 'while test -f "%s/hold-{id}"; do sleep 0.05; done' % (repo3.events, td3, td3, td3))
    for t, state in (("HER-1", "Open"), ("HER-2", "Done"), ("HER-3", "Open")):
        repo3.spec(t)
        with open(os.path.join(repo3.td, "state-%s.txt" % t), "w") as f:
            f.write(state + "\n")
    repo3.touch("hold-HER-1")
    driver = repo3.spawn("batch", "--kind", "task", "HER-1", "HER-2", "HER-3", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo3.td, "started-HER-1")), "the transition")
    pids = repo3.pids("orchestrator")
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo3.held_lock("orchestrator"), "the ticket call's death")
    repo3.remove("hold-HER-1")
    r = repo3.driver("resume", repo3.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo3.tickets() == ["HER-1", "HER-3"], repo3.tickets()
    assert "HER-1: left at Moved" in r.stdout and "HER-2: left at Done" in r.stdout, r.stdout

    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", gaps="- half | needs a user decision")]},
              "HER-1.close": {"comment": [{"mark": "commenting", "wait": ["never"], "result": "x"}, {"result": "commented"}]}}
    repo4 = Repo(td, "ticketcomment", script, slots=1)
    repo4.spec("HER-1")
    driver = repo4.spawn("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    wait_for(lambda: os.path.exists(os.path.join(repo4.td, "commenting")), "the comment agent")
    pids = repo4.pids("orchestrator")
    assert len(pids) >= 2, "the agent is recorded on the orchestrator lock: %s" % pids
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo4.held_lock("orchestrator"), "the ticket call's death")
    r = repo4.driver("resume", repo4.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    prompts = repo4.prompt("HER-1.close.comment").split("=====")
    assert "cut off" not in prompts[0] and "cut off" in prompts[1], prompts
    assert repo4.tickets() == ["HER-1"], "the transition ran before the kill and is not repeated"


def test_ticket_failed(td):
    """A failed ticket call is no close: not done, exit 2, named in the report, retried by a plain resume
    with no second merge or build."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "ticketfail", script, slots=2)
    td_fwd = repo.td.replace("\\", "/")
    repo.reconfigure(state="echo Open", move_from="^Open$",
                     transition='if test {id} = HER-2 && ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"'
                                % (td_fwd, repo.events))
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2 and "not done" in r.stdout and "FAILED: HER-2 transition: tracker down" in r.stdout, r.stdout + r.stderr
    m = repo.manifest()
    sub = repo.sub(m, "HER-2")
    assert sub["status"] == "ticket_failed" and m["status"] != "done" and repo.has("b.txt"), sub
    assert "Continue with: wf2.py resume" in r.stdout
    builds, log = len(repo.wave_builds()), repo.log()
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and repo.sub(repo.manifest(), "HER-2")["status"] == "ticket_failed", "still down, still visible: " + r.stdout
    repo.touch("tracker-up")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0 and "Outcome: done" in r.stdout, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1", "HER-2"] and repo.sub(repo.manifest(), "HER-2")["status"] == "closed"
    assert len(repo.wave_builds()) == builds and repo.log() == log, "a landed spec is not merged or built again"

    script = {"HER-9": {"decompose": [{"write": chain_graph(1), "result": "DECOMPOSED"}]}, "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo2 = Repo(td, "ticketfailepic", script, slots=1)
    repo2.reconfigure(state="echo Open", move_from="^Open$",
                      transition='if ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"' % (repo2.td.replace("\\", "/"), repo2.events))
    write_epic_spec(repo2)
    r = repo2.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    m = repo2.manifest()
    assert r.returncode == 2 and "FAILED" in r.stdout and m["items"][0]["stage"] == "landed" and m["status"] != "done", r.stdout + r.stderr
    assert repo2.has("archive/HER-9/manifest.json"), "the record lands with the wave, before the ticket"
    repo2.touch("tracker-up")
    r = repo2.driver("resume", repo2.batch_dir())
    assert r.returncode == 0 and repo2.tickets() == ["HER-9"], r.stdout + r.stderr

    # Without `state` there is no telling whether the failed call moved the ticket: a retry reports it.
    repo3 = Repo(td, "ticketfailblind", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo3.reconfigure(transition='if ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"' % (repo3.td.replace("\\", "/"), repo3.events))
    repo3.spec("HER-1")
    r = repo3.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2 and "FAILED: HER-1 transition: tracker down" in r.stdout, r.stdout + r.stderr
    repo3.touch("tracker-up")
    r = repo3.driver("resume", repo3.batch_dir())
    assert r.returncode == 0 and "check it by hand" in r.stdout and repo3.tickets() == [], r.stdout + r.stderr


def test_ticket_shell(td):
    """A ticket command that hangs is killed with its tree at the timeout; one whose backgrounded child
    outlives it returns at once, with its output."""
    t0 = time.time()
    code, out, err = core.ticket_shell("sleep 60", 1)
    assert code != 0 and "timed out" in err and time.time() - t0 < 30, (code, err, time.time() - t0)
    t0 = time.time()
    code, out, err = core.ticket_shell("(sleep 8 &); echo hi", 60)
    assert code == 0 and out.strip() == "hi" and time.time() - t0 < 5, (code, out, time.time() - t0)


def test_archive_locked(td):
    """A file a straggler holds open does not fail the archive: the delete is retried, then the run dir
    is left with a line saying what stayed; an agent's output is read up to its first JSON value."""
    run = os.path.join(td, "lockedrun")
    os.makedirs(run)
    with open(os.path.join(run, "agent-build-1.json"), "w") as f:
        f.write("{}")
    real = wf_manifest.shutil.rmtree
    calls = []

    def locked(path, ignore_errors=False):
        calls.append(path)
        if not ignore_errors:
            raise PermissionError("in use")

    try:
        wf_manifest.shutil.rmtree = locked
        left = wf_manifest.remove_tree(run, tries=3, pause=0)
    finally:
        wf_manifest.shutil.rmtree = real
    assert len(calls) == 4 and [os.path.basename(p) for p in left] == ["agent-build-1.json"], (calls, left)
    flaky = []

    def once(path, ignore_errors=False):
        flaky.append(path)
        if len(flaky) == 1:
            raise PermissionError("in use")
        real(path)

    try:
        wf_manifest.shutil.rmtree = once
        assert wf_manifest.remove_tree(run, tries=3, pause=0) == [] and not os.path.exists(run)
    finally:
        wf_manifest.shutil.rmtree = real
    cwd = os.getcwd()
    os.chdir(td)
    try:
        run = "lockedarchive"
        os.makedirs(run)
        with open(os.path.join(run, "spec.md"), "w") as f:
            f.write("s")
        wf_manifest.main(["create", "--run-dir", run, "--id", "HER-501", "--workflow", "task", "--spec", "spec.md"])
        wf_manifest.main(["set-status", "--run-dir", run, "--status", "done"])
        buf = io.StringIO()
        try:
            wf_manifest.shutil.rmtree = locked
            with contextlib.redirect_stdout(buf):
                wf_manifest.main(["archive", "--run-dir", run, "--archive-dir", "arch"])
        finally:
            wf_manifest.shutil.rmtree = real
        res = json.loads(buf.getvalue())
        assert res["left"] and os.path.exists(os.path.join("arch", "lockedarchive", "manifest.json")), res
    finally:
        os.chdir(cwd)
    assert core.agent_json('{"result": "DONE", "session_id": "s"}\n{"late": 1}')["result"] == "DONE"
    assert core.agent_json("not json") == {} and core.agent_json("[1]") == {}


def test_dirty_exempt(td):
    """Dirt is any path git reports, except run bookkeeping and the globs `gate.dirty_exempt` names."""
    root = os.path.join(td, "exempt")
    os.makedirs(os.path.join(root, "coverage"))
    subprocess.run(["git", "init", "-q", root], check=True)
    for rel in ("coverage/c.xml", "stray.txt"):
        with open(os.path.join(root, rel), "w") as f:
            f.write("x")
    try:
        batch.exempt_dirt(core.DEFAULTS)
        assert sorted(batch.dirty_paths(root)) == ["coverage/c.xml", "stray.txt"]
        batch.exempt_dirt(core.merged(core.DEFAULTS, {"gate": {"dirty_exempt": ["coverage/**"]}}))
        assert batch.dirty_paths(root) == ["stray.txt"]
    finally:
        batch.exempt_dirt(core.DEFAULTS)


RULING = ("RULING\nquestion: which?\noptions:\n- (a) wide\n- (b) narrow\nchoice: (b) narrow\nreason: the spec allows it\n"
          "switch: widen it\ngaps:\n- the wide part\ninstruction: Build the narrow one.\n")
# A build that hits its ceiling with half a file written, then gives its account when asked.
CAPPED = [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, {"result": "DONE\nsubject: Half\nA.\n"}]


def test_auto_retry(td):
    """A run that stopped on something a second try gets past is resumed by the driver itself: the
    batch ends done, and nobody had to resume it."""
    script = {"HER-1": {"build": [{"result": "noise"}, {"result": "noise"}, build({"a.txt": "a\n"}, "Add a")]}}
    repo = Repo(td, "autoretry", script, slots=1, cfg={"batch": {"auto_retries": 1}})
    repo.spec("HER-1")
    r = repo.driver("batch", "--kind", "task", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("a.txt") and repo.tickets() == ["HER-1"] and "the driver resumes it, try 1 of 1" in r.stdout, r.stdout
    assert repo.sub(repo.manifest(), "HER-1")["auto_retries"] == 1


def test_yield_task(td):
    """A stopped task holds its slot only while nothing waits for one. With a spec waiting it is
    shelved, its tree on a rescue ref and its run dir aside, the waiting spec runs in the slot, and
    `--retry` starts the shelved task again as a new run, on the tree its stopped run left."""
    script = {"HER-1": {"build": CAPPED}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "yieldtask", script, slots=1, cfg={"batch": {"yield": True}})
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    item = repo.item(m, "HER-1")
    assert repo.has("b.txt") and repo.tickets() == ["HER-2"] and "HER-1 is shelved" in r.stdout, r.stdout
    assert m["batch"]["slots"][0]["lease"] is None and item["slot"] is None and repo.sub(m, "HER-1")["status"] == "stopped"
    assert not os.path.exists(os.path.join(repo.slot_paths[0], "half.txt")), "the stopped run's tree stayed in the slot"
    assert repo.git("show", "%s:half.txt" % item["shelved"]["rescue"]) == "half", "the stopped run's tree was not kept"
    assert os.path.isdir(item["shelved"]["runs"][0]) and not os.path.isdir(os.path.join(repo.slot_paths[0], ".claude/wf/runs/HER-1"))
    # The new run's agent writes nothing: what lands is the file the stopped run left, and the brief says where it came from.
    repo.write_script({"HER-1": {"build": [{"result": done("Finish half")}]}})
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:half.txt") == "half" and sorted(repo.tickets()) == ["HER-1", "HER-2"]
    brief = repo.git("show", "main:archive/HER-1/brief.md")
    assert "## Earlier attempt" in brief and "Its diff is in this tree" in brief and "hit its budget" in brief, brief[-600:]


def test_yield_epic(td):
    """An epic that stops after a built subtask gives its slot to a spec that joins while the other
    slot is busy: what it built waits on a parked branch and lands nowhere, and `--retry` goes on
    from there in the next wave, in a slot that has moved on."""
    plan = {"specs": [{"spec": ".claude/wf/specs/HER-1.md", "kind": "task", "after": []}, {"spec": "epic.md", "kind": "epic", "after": []}]}
    script = dict(orders(plan), **{
        "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", wait=["go"])]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="go")]},
        "HER-9": {"decompose": [{"write": chain_graph(3), "result": "DECOMPOSED"}]},
        "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1")]},
        "HER-9-s2": {"build": [{"write": {"f2.txt": "half\n"}, "subtype": "error_max_turns"}, {"result": "DONE\nsubject: Half\nA.\n"}]},
        "HER-9-s3": {"build": [build({"f3.txt": "3\n"}, "Add part 3")]}})
    repo = Repo(td, "yieldepic", script, slots=2, cfg={"batch": {"yield": True}})
    repo.spec("HER-1")
    repo.spec("HER-3")
    write_epic_spec(repo)
    driver = repo.spawn("batch", "HER-1", "epic.md", "--slots", "2", "--tier", "simple")
    wait_for(lambda: repo.sub(repo.manifest(), "HER-9-s2")["status"] == "stopped", "the epic stopped at subtask 2")
    r = repo.driver("batch", "add", "HER-3", "--kind", "task")
    assert r.returncode == 0, r.stdout + r.stderr
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "HER-9 is shelved" in output, output
    m = repo.manifest()
    epic = repo.item(m, "HER-9")
    assert sorted(repo.tickets()) == ["HER-1", "HER-3"] and all(s["lease"] is None for s in m["batch"]["slots"]), m["batch"]["slots"]
    assert epic["parked"] == "parked/HER-9" and epic["slot"] is None and repo.sub(m, "HER-9-s1")["status"] == "parked"
    assert repo.has("f1.txt", "parked/HER-9") and not repo.has("f1.txt"), "a half-done epic landed"
    assert repo.git("show", "%s:f2.txt" % epic["shelved"]["rescue"]) == "half"
    script["HER-9-s2"] = {"build": [build({"f2.txt": "2\n"}, "Add part 2")]}
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0 and "HER-9 goes on in" in r.stdout, r.stdout + r.stderr
    assert all(repo.has("f%d.txt" % n) for n in (1, 2, 3)) and sorted(repo.tickets()) == ["HER-1", "HER-3", "HER-9"]
    assert repo.git("branch", "--list", "parked/*") == "", "the parked branch outlived the epic"
    assert repo.git("show", "main:f2.txt") == "2"


def test_live_retry(td):
    """`batch retry` reaches the running driver: a stopped run resumes in the slot it kept, and the
    driver and the other slot's run go on untouched."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", wait=["go"])]},
              "HER-2": {"build": CAPPED + [build({"half.txt": "whole\n"}, "Finish half")]}}
    repo = Repo(td, "liveretry", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    driver = repo.spawn("batch", "--kind", "task", "HER-1", "HER-2", "--slots", "2", "--tier", "simple")
    wait_for(lambda: repo.sub(repo.manifest(), "HER-2")["status"] == "stopped", "HER-2 stopped")
    r = repo.driver("batch", "retry", "HER-2")
    assert r.returncode == 0 and "Asked the running driver" in r.stdout, r.stdout + r.stderr
    wait_for(lambda: repo.sub(repo.manifest(), "HER-2")["status"] == "built", "HER-2 resumed and built")
    repo.touch("go")
    output = driver.communicate(timeout=240)[0]
    driver.stdout.close()
    assert driver.returncode == 0 and "HER-2 is retried in slot-b" in output, output
    assert repo.git("show", "main:half.txt") == "whole" and sorted(repo.tickets()) == ["HER-1", "HER-2"]
    r = repo.driver("batch", "retry")
    assert "No driver runs" in r.stdout and r.returncode == 0, r.stdout + r.stderr


def test_decisions(td):
    """A question asked inside a batch is ruled on and the unit goes on. The batch reports the
    ruling and keeps it in one file, the unit's record carries it to the integration branch, and the
    epic's next subtask is told of it."""
    script = {"HER-9": {"decompose": [{"write": chain_graph(2), "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [{"result": "BLOCKED: wide or narrow?"}, build({"f1.txt": "1\n"}, "Add part 1")],
                           "decide": [{"result": RULING}]},
              "HER-9-s2": {"build": [build({"f2.txt": "2\n"}, "Add part 2")]}}
    repo = Repo(td, "decisions", script, slots=1)
    write_epic_spec(repo)
    r = repo.driver("batch", "--kind", "epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Decisions made without the user: 1" in r.stdout and "wide or narrow? -> (b) narrow" in r.stdout, r.stdout
    with open(os.path.join(repo.batch_dir(), "decisions.md"), encoding="utf-8") as f:
        text = f.read()
    assert "# HER-9-s1" in text and "**Question.** wide or narrow?" in text and "**Switch back.** widen it" in text, text
    with open(os.path.join(repo.batch_dir(), "notes-HER-9-s2.txt"), encoding="utf-8") as f:
        notes = f.read()
    assert "## Rulings made earlier in this epic" in notes and "(b) narrow" in notes and "Build the narrow one." in notes, notes
    assert repo.has("archive/HER-9-s1/decisions.md") and "Ruling: (b) narrow" in repo.prompt("HER-9-s1.build")


def main():
    assert batch.section_items("DONE\nfailed:\n- (none)\nmanual:\n- x | y", "failed", heading="%s:") == [], "a placeholder counted as a check"
    for name in ("decompose.md", "decompose-trim.md", "decompose-split.md", "merge.md", "spec-ticket.md", "order.md"):
        assert os.path.getsize(os.path.join(PROMPTS, name)) <= 3072, name
    assert batch.graph_errors({"subtasks": [{"n": 1, "deps": [1], "spec": "x"}]}, ".") == ["subtask 1 has no spec at x"]
    if os.name == "nt":
        real = wf_verify.shutil.which
        try:
            for alias in (r"C:\Windows\system32\bash.exe", r"C:\Users\u\AppData\Local\Microsoft\WindowsApps\bash.exe"):
                wf_verify.shutil.which = lambda name, found=alias: found
                assert wf_verify.find_bash().lower() != alias.lower(), "the WSL launcher runs no configured command"
        finally:
            wf_verify.shutil.which = real
    wf2_hooks.selftest()
    tests = [test_locks, test_gate_plan, test_agent_process, test_slot_add, test_plan_errors, test_spec_report, test_two_slot_queue, test_slot_stacks,
             test_wave_barrier, test_integration_unchecked, test_conflict_parks, test_abort_keeps_user_files, test_unresolved_conflicts,
             test_agent_edits_outside, test_agent_moves_head, test_partial_park, test_wave_build_red, test_resume_mid_build,
             test_resume_mid_merge, test_merge_refused, test_dirty_checkout_at_close, test_dirty_slot_leaves_pool, test_stopped_run,
             test_stopped_keeps_slot, test_half_epic_stays, test_retry_rewaves, test_behind_slot_waits, test_fan_epic, test_linear_epic,
             test_epic_conflict, test_epic_drive, test_tree_review, test_tree_review_edges, test_review_always, test_decompose_trim, test_decompose_split, test_mixed_batch, test_priority, test_batch_add, test_late_epic, test_resume_queue,
             test_resume_epic, test_epic_dirty_resume, test_unmerged_tip_refused, test_parked_kept, test_agent_commit_not_merged,
             test_ticket_once, test_ticket_failed, test_ticket_shell, test_archive_locked, test_dirty_exempt,
             test_auto_retry, test_yield_task, test_yield_epic, test_live_retry, test_decisions]
    only = os.environ.get("WF2_SELFTEST_ONLY")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        results = []
        for test in tests:
            if not only or re.search(only, test.__name__):
                t0 = time.time()
                test(td)
                results.append("%s %.0fs" % (test.__name__[5:], time.time() - t0))
        print("wf2 batch selftest OK: %s" % ", ".join(results))


if __name__ == "__main__":
    main()
