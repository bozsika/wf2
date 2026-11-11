#!/usr/bin/env python3
"""`wf2.py --selftest`, the parallel half: real git worktrees in temp dirs, the real driver as a
process, a fake `claude` and shell gates. Nothing here needs an agent, dotnet or the network."""
import contextlib
import io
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
sys.exit(1 if out["subtype"] != "success" else 0)
'''

GATE = r'''#!/bin/sh
sweep=0; %(held)s sweep && sweep=1
gate=0; %(held)s gate && gate=1
branches=$(git for-each-ref --format='%%(objectname)' refs/heads/wt/ | tr '\n' ,)
echo "gate $(git rev-parse HEAD) sweep=$sweep gate=$gate branches=$branches args=$*" >> "%(events)s"
# Holds only a merged gate: the smoke fires there, and it ran just before this.
if grep -q "smoke $(git rev-parse HEAD)" "%(events)s" 2>/dev/null; then
    while test -f "%(root)s/hold-gate"; do sleep 0.05; done
fi
if test "$sweep" = 1; then while test -f "%(root)s/hold-final"; do sleep 0.05; done; fi
test -f red-a.txt && test -f red-b.txt && { echo "red: the two do not get along"; exit 1; }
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
        td_fwd = self.td.replace("\\", "/")
        config = {"kb_dir": "kb", "archive_dir": "archive", "wf2": core.merged({
            "claude_cmd": "%s %s" % (shlex.quote(sys.executable.replace("\\", "/")), shlex.quote(fake.replace("\\", "/"))),
            "gate": {"always": [], "tests": 'sh "%s/gate.sh" {args}' % td_fwd,
                     "by_path": [{"globs": ["Hosts/**"], "commands": ['sh "%s/smoke.sh"' % td_fwd]}]},
            "ticket": {"transition": ('echo "ticket {id} $(git rev-parse main)" >> "%s"' % self.events) if ticket else None,
                       "comment_instruction": "comment"},
            "slots": {"defs": [{"path": p, "branch": "wt/%s" % os.path.basename(p)} for p in self.slot_paths],
                      "seed": {"copy": ["fixtures/deep", ".claude/wf/test-durations.json"],
                               "files": {".smoke-env.json": {"url": "http://localhost:{port}/", "connectionString": "Database={database};"}},
                               "build": self.held + ' build && echo warm > .claude/wf/warm.txt',
                               "database": "db_{name}", "port_base": 5100, "port_skip": [5101]}},
        }, cfg or {})}
        with open(os.path.join(self.root, ".claude/wf/config.json"), "w", encoding="utf-8") as f:
            json.dump(config, f, indent=1)
        self.write("kb/failure-modes/impl.md", "---\nname: impl\ndescription: Doc\nphases: [implement, review]\n---\nBody.\n")
        self.write(".gitignore", ".claude/wf/runs/\n.claude/wf/*.log\n.claude/wf/*.txt\n.claude/wf/specs/\n.claude/wf/test-durations.json\n"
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

    def set_manifest(self, change, prefix="queue-"):
        m = self.manifest(prefix)
        change(m)
        wf_manifest.save(self.batch_dir(prefix), m)

    def log(self, ref="main"):
        return self.git("log", "--format=%s", ref).splitlines()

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

    def batch_dir(self, prefix="queue-"):
        runs = os.path.join(self.root, ".claude/wf/runs")
        hits = [d for d in os.listdir(runs) if d.startswith(prefix)]
        return os.path.join(runs, sorted(hits)[-1]).replace("\\", "/")

    def manifest(self, prefix="queue-"):
        return wf_manifest.load(self.batch_dir(prefix))

    def sub(self, m, key):
        return next(s for s in m["subtasks"] if s.get("id") == key or s.get("token") == key)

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


def ticket_follows_gate(repo, sub, tid):
    """The ticket moved once, after the smoke and the merged gate on the commit it closed."""
    events = repo.event_lines()
    moved = [n for n, ln in enumerate(events) if ln.startswith("ticket %s " % tid)]
    assert len(moved) == 1, events
    assert any(ln == "smoke %s" % sub["merged"] for ln in events[:moved[0]]), "no smoke on the merged commit before the ticket"
    assert any(ln.startswith("gate %s " % sub["merged"]) and "gate=1" in ln for ln in events[:moved[0]]), "no merged gate under gate.lock"
    assert check_ancestor(repo, sub["merged"], events[moved[0]].split()[2]), "the ticket moved before its merge"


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
    assert len(tests) > 1 and all(len(c) <= core.CHANGED_ARGS_LIMIT + 40 for c in tests), [len(c) for c in tests]
    named = [p for c in tests for p in re.findall(r"--changed (\S+)", c)]
    assert named == paths, "every changed path reaches a test command"
    assert sum("--class K" in c for c in tests) == 1 and "--class K" in tests[-1]
    assert ("boot", "boot") in plan and plan.index(("boot", "boot")) < plan.index(("tests", tests[0]))
    assert core.gate_plan(many, ["a b.cs"], ["K"]) == [("tests", "t --changed 'a b.cs' --class K")]
    assert core.gate_plan(many, [])[-1] == ("tests", "t ")
    last = core.merged(many, {"gate": {"final": ["smoke"]}})
    assert core.gate_plan(last, [], final=True) == [("final", "smoke")], "a final gate with nothing to name runs no tests"
    assert core.gate_plan(last, [], ["K"], final=True) == [("tests", "t --class K"), ("final", "smoke")]
    assert ("final", "smoke") not in core.gate_plan(last, ["a.cs"]), "only the final gate runs gate.final"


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


def test_two_slot_queue(td):
    """Clean merges, from a spec file and from an agent's spec; union of the tracked lessons; the
    ticket moves after the merged gate, the comment too; the slots follow; the batch ends with a sweep."""
    script = {
        "HER-1": {"build": [build({"a.txt": "a\n", core.LESSONS: '{"from": "a"}\n'}, "Add a")]},
        "HER-2": {"build": [build({"b.txt": "b\n", core.LESSONS: '{"from": "b"}\n'}, "Add b", gaps="- half of b | needs a user decision", wait=["HER-1.merged"])]},
        "spec-HER-3": {"spec": [{"write": {".claude/wf/specs/HER-3.md": "# Task\n\n**Ticket:** HER-3\n## Issue\ni\n## Success criteria\n- c\n"}, "result": "DONE"}]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]},
    }
    repo = Repo(td, "queue", script, slots=2, cfg={})
    config = json.load(open(os.path.join(repo.root, ".claude/wf/config.json"), encoding="utf-8"))
    config["wf2"]["gate"]["sweep"] = [repo.held + ' sweep && echo "sweep $(git rev-parse HEAD)" >> "%s"' % repo.events]
    config["wf2"]["ticket"]["transition"] = ('echo "ticket {id} $(git rev-parse main)" >> "%s"; touch "%s/{id}.merged"' % (repo.events, repo.td.replace("\\", "/")))
    with open(os.path.join(repo.root, ".claude/wf/config.json"), "w", encoding="utf-8") as f:
        json.dump(config, f)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "sweep config")
    for s in repo.slot_paths:
        repo.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", ".claude/wf/specs/HER-2.md", "HER-3", "--slots", "2", "--tier", "simple")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Outcome: done, queue" in r.stdout, r.stdout
    assert sorted(repo.log()[:3]) == ["[HER-1] Add a", "[HER-2] Add b", "[HER-3] Add c"], repo.log()
    for f in ("a.txt", "b.txt", "c.txt"):
        assert repo.has(f)
    lessons = repo.git("show", "main:" + core.LESSONS)
    assert '"from": "a"' in lessons and '"from": "b"' in lessons, lessons
    assert not os.path.exists(os.path.join(repo.td, "prompts", "merge-HER-2.merge"))
    m = repo.manifest()
    assert m["status"] == "done" and all(s["status"] == "closed" for s in m["subtasks"])
    for tid in ("HER-1", "HER-2", "HER-3"):
        ticket_follows_gate(repo, repo.sub(m, tid), tid)
    assert "archive/HER-2/gaps.md" in repo.prompt("HER-2.close.comment"), "the gap comment runs on the merged record"
    assert "commented" in " ".join(repo.sub(m, "HER-2")["tracker"])
    assert "HER-1.close.comment" not in os.listdir(os.path.join(repo.td, "prompts")), "no gaps, no comment"
    assert [s["name"] for s in m["batch"]["slots"]] == ["slot-a", "slot-b"]
    assert all("gate_wait_s" in s for s in m["batch"]["slots"]), "queue wait per slot is on the manifest"
    assert [p for p in m["phases"] if p["phase"] == "merge-gate"] and all("queue_wait_s" in p for p in m["phases"] if p["phase"] == "merge-gate")
    tip = repo.git("rev-parse", "main")
    assert repo.slot_head(0) == tip and repo.slot_head(1) == tip, "every slot followed to the merged commit"
    assert "sweep " + tip in repo.event_lines(), "the batch ends with a sweep on the integration tip"
    assert repo.has("archive/HER-1/manifest.json") and repo.has("archive/HER-2/gaps.md")
    assert repo.git("log", "-1", "--format=%s", repo.sub(m, "HER-2")["merged"]) == "[HER-2] Add b"
    assert all("run_gate_wait_s" in s for s in m["batch"]["slots"]), "the runs' own gate waits too"


def test_integration_unchecked(td):
    """An integration branch no worktree has checked out moves by compare-and-swap."""
    repo = Repo(td, "unchecked", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo.git("branch", "release", "main")
    repo.spec("HER-1")
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--integration", "release", "--no-sweep")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("a.txt", "release") and not repo.has("a.txt", "main")
    assert repo.slot_head() == repo.git("rev-parse", "release")


def test_conflict_parks(td):
    """A conflict parks the branch, the ticket stays, the other slot goes on while the one merge agent
    works; a second batch shows the agent's resolution landing and moving the ticket."""
    script = {
        "HER-1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a", mark="started-1")]},
        "HER-2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b", wait=["HER-1.merged"])]},
        "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c", wait=["HER-1.merged"])]},
        "merge-HER-2": {"merge": [{"wait": ["HER-3.merged"], "result": "BLOCKED: A and B cannot both be line two"}]},
        "HER-4": {"build": [build({"d.txt": "d\n"}, "Add d")]},
    }
    repo = Repo(td, "conflict", script, slots=2)
    repo_config_touch(repo)
    for t in ("HER-1", "HER-2", "HER-3", "HER-4"):
        repo.spec(t)
    r = repo.driver("queue", "HER-1", "HER-2", "HER-3", "HER-4", "--slots", "2", "--tier", "simple")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    parked = repo.sub(m, "HER-2")
    assert parked["status"] == "parked", parked
    assert "conflict in shared.txt" in parked["stop"], parked
    assert "HER-2" not in repo.tickets(), "the ticket stays untouched"
    assert sorted(repo.tickets()) == ["HER-1", "HER-3", "HER-4"], repo.tickets()
    assert not repo.has("archive/HER-2/manifest.json")
    assert repo.git("show", "main:shared.txt").splitlines()[1] == "A"
    assert repo.git("show", "parked/HER-2:shared.txt").splitlines()[1] == "B", "the parked branch keeps the work"
    prompt = repo.prompt("merge-HER-2.merge")
    assert "stopped on conflicts in: shared.txt" in prompt
    diff_dir = os.path.join(repo.batch_dir(), "merge-HER-2")
    assert "+B" in open(os.path.join(diff_dir, "run.diff"), encoding="utf-8").read()
    assert "+A" in open(os.path.join(diff_dir, "integration.diff"), encoding="utf-8").read(), "both diffs reach the agent"
    assert "parked/HER-2" in r.stdout and "ticket untouched" in r.stdout, r.stdout
    assert batch.dirty_paths(repo.slot_paths[1]) == [] and batch.dirty_paths(repo.slot_paths[0]) == []
    script["merge-HER-2"]["merge"] = [{}, {"write": {"shared.txt": "one\nA\nB\nthree\n"}, "result": "DONE\nkept both"}]
    repo.write_script(script)
    r = repo.driver("resume", os.path.relpath(repo.batch_dir(), repo.root).replace("\\", "/"), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert "HER-2" in repo.tickets() and repo.log().count("[HER-2] Change b") == 1
    assert repo.manifest()["status"] == "done"
    ticket_follows_gate(repo, repo.sub(repo.manifest(), "HER-2"), "HER-2")


def repo_config_touch(repo):
    """The queue's transition also drops a marker file the fake agents can wait on."""
    path = os.path.join(repo.root, ".claude/wf/config.json")
    config = json.load(open(path, encoding="utf-8"))
    config["wf2"]["ticket"]["transition"] = 'echo "ticket {id} $(git rev-parse main)" >> "%s"; touch "%s/{id}.merged"' % (repo.events, repo.td.replace("\\", "/"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "transition with a marker")
    for s in repo.slot_paths:
        repo.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)


def test_red_merged_gate(td):
    """Each alone is green, the merge is red: parked, ticket untouched, integration tip unmoved; then
    an agent that fixes the merged tree gets it through."""
    script = {
        "HER-1": {"build": [build({"red-a.txt": "a\n"}, "Add a")]},
        "HER-2": {"build": [build({"red-b.txt": "b\n"}, "Add b", wait=["HER-1.merged"])]},
        "merge-HER-2": {"merge": [{"result": "DONE\nnothing to change"}]},
    }
    repo = Repo(td, "red", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    sub = repo.sub(m, "HER-2")
    assert sub["status"] == "parked" and "merged gate is red" in sub["stop"], sub
    assert repo.tickets() == ["HER-1"], repo.tickets()
    assert not repo.has("red-b.txt"), "a red merged tree never reaches the integration branch"
    assert repo.has("red-b.txt", "parked/HER-2")
    assert repo.has("red-a.txt")
    assert repo.slot_head(0) == repo.git("rev-parse", "main") and repo.slot_head(1) == repo.git("rev-parse", "main")
    fail = [p for p in m["phases"] if p["phase"] == "merge-gate" and p["status"] == "fail"]
    assert fail and fail[0]["failed"] == "tests", m["phases"]
    landed = open(os.path.join(repo.batch_dir(), "merge-HER-2", "integration.diff"), encoding="utf-8").read()
    assert "red-a.txt" in landed and "red-b.txt" not in landed, "what else landed leaves out the run's own commit: " + landed
    script["merge-HER-2"]["merge"] = [{}, {"delete": ["red-a.txt"], "result": "DONE\nremoved the clash"}]
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("red-b.txt") and not repo.has("red-a.txt") and repo.tickets() == ["HER-1", "HER-2"]
    assert repo.log().count("[HER-2] Add b") == 1, "the fix folds into the run's one commit"
    ticket_follows_gate(repo, repo.sub(repo.manifest(), "HER-2"), "HER-2")


def test_halt_on_dirty(td):
    """A dirty slot refuses a batch; dirt showing up mid-batch stops dispatch and names what remains."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "dirty", script, slots=1)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    with open(os.path.join(repo.slot_paths[0], "stray.txt"), "w") as f:
        f.write("x")
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple")
    assert r.returncode == 2 and "halted before any ticket" in r.stdout and "stray.txt" in r.stdout, r.stdout
    assert repo.log() == ["seed"], "nothing ran"
    os.remove(os.path.join(repo.slot_paths[0], "stray.txt"))
    path = os.path.join(repo.root, ".claude/wf/config.json")
    config = json.load(open(path, encoding="utf-8"))
    config["wf2"]["ticket"]["transition"] = 'echo "ticket {id} x" >> "%s"; echo x > stray.txt' % repo.events
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "littering transition")
    repo.git("checkout", "-q", "-B", "wt/slot-a", "main", cwd=repo.slot_paths[0])
    r = repo.driver("queue", "HER-1", "HER-2", "HER-3", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "Halted: slot slot-a is dirty" in r.stdout, r.stdout
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "closed"
    assert repo.sub(m, "HER-2")["status"] == "pending" and repo.sub(m, "HER-3")["status"] == "pending"
    assert "Continue with: wf2.py resume" in r.stdout
    os.remove(os.path.join(repo.slot_paths[0], "stray.txt"))
    config["wf2"]["ticket"]["transition"] = 'echo "ticket {id} x" >> "%s"' % repo.events
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f)
    repo.git("add", "-A")
    repo.git("commit", "-qm", "quiet transition")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1", "HER-2", "HER-3"]


def test_stopped_run(td):
    """A capped run keeps its slot and diff, the other slot carries on, the ticket stays."""
    script = {"HER-1": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, {"result": "DONE\nsubject: Half\nA.\n"}]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "stopped", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    r = repo.driver("queue", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "stopped" and repo.sub(m, "HER-1")["run_status"] == "capped"
    assert sorted(repo.tickets()) == ["HER-2", "HER-3"]
    assert os.path.isfile(os.path.join(repo.slot_paths[0], "half.txt")), "the diff stays for resume"
    assert m["batch"]["slots"][0]["held"] == 1
    assert "wf2.py resume .claude/wf/runs/HER-1" in r.stdout, r.stdout
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and repo.sub(repo.manifest(), "HER-1")["status"] == "stopped"
    script["HER-1"]["build"].append(build({"half.txt": "whole\n"}, "Finish half"))
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("half.txt") and "HER-1" in repo.tickets() and repo.git("show", "main:half.txt") == "whole"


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


def write_epic_spec(repo, name="epic.md", ticket=True):
    repo.write(name, "# Epic\n\n%s\n## Issue\ni\n\n## Success criteria\n- c\n" % ("**Ticket:** HER-9" if ticket else ""))
    repo.git("add", "-A")
    repo.git("commit", "-qm", "epic spec")
    for s in repo.slot_paths:
        repo.git("checkout", "-q", "-B", "wt/%s" % os.path.basename(s), "main", cwd=s)


def test_fan_epic(td):
    """Three waves, one cherry-picked; every slot moved; one smoke per wave; final gate under sweep.lock
    with every subtask's classes; ticket after that; upstream notes in the brief."""
    script = fan_script()
    script = {k.replace("epic", "HER-9"): v for k, v in script.items()}
    repo = Repo(td, "fan", script, slots=3)
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Outcome: done, epic HER-9" in r.stdout and "Record:" in r.stdout, r.stdout
    log = repo.log()
    assert log[:5] == ["[HER-9] Record the epic HER-9", "[HER-9] Add part 5", "[HER-9] Add part 4", "[HER-9] Add part 3", "[HER-9] Add part 2"], log
    assert log[5] == "[HER-9] Add part 1"
    for n in range(1, 6):
        assert repo.has("f%d.txt" % n)
        assert repo.has("archive/HER-9-s%d/manifest.json" % n)
    assert repo.has("archive/HER-9/manifest.json") and repo.has("archive/HER-9/graph.json")
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    assert m["status"] == "done" and m["batch"]["wave"] == 3
    subs = {s["n"]: s for s in m["subtasks"]}
    assert subs[1]["merged"] == subs[1]["commit"], "a one-slot wave fast-forwards"
    assert subs[5]["merged"] == subs[5]["commit"]
    assert subs[3]["merged"] != subs[3]["commit"] and subs[4]["merged"] != subs[4]["commit"], "siblings are cherry-picked"
    assert not check_ancestor(repo, subs[3]["commit"], "main"), "a picked commit is no ancestor, so slots cannot fast-forward"
    assert len({subs[n]["slot"] for n in (2, 3, 4)}) == 3, "the middle three ran at once"
    assert len(repo.smokes()) == 3, repo.smokes()
    assert repo.smokes()[1] == subs[4]["merged"], "the smoke ran once on wave 2's merged tree"
    tip = repo.git("rev-parse", "main")
    assert [repo.slot_head(i) for i in range(3)] == [tip] * 3, "every slot branch moved to the merged commit"
    gates = [ln for ln in repo.event_lines() if ln.startswith("gate ")]
    own5 = [ln for ln in gates if ln.startswith("gate " + subs[4]["merged"])][-1]
    assert ("branches=" + ",".join([subs[4]["merged"]] * 3) + ",") in own5, own5
    finals = [ln for ln in gates if "sweep=1" in ln]
    assert len(finals) == 1 and "gate=1" in finals[0] and "--class Cls2" in finals[0] and "--class Cls5" in finals[0], finals
    assert gates[-1] == finals[0], "the final gate is the last gate"
    events = repo.event_lines()
    assert [ln for ln in events if ln.startswith("ticket ")] and events.index(next(ln for ln in events if ln.startswith("ticket "))) > events.index(finals[0]), "the ticket follows the final gate"
    assert repo.tickets() == ["HER-9"]
    wave2 = [ln for ln in gates if "gate=1" in ln and subs[4]["merged"] in ln]
    assert wave2 and all("--changed f%d.txt" % n in wave2[0] for n in (2, 3, 4)) and "f1.txt" not in wave2[0], wave2
    brief = repo.prompt("HER-9-s5.build")
    assert "brief.md" in brief
    notes = repo.prompt("HER-9-s5.retrieve")
    assert "Upstream delivery notes" in notes and "Shipped part 2 as PART2X." in notes and "Shipped part 4 as PART4X." in notes, notes
    assert "Never switch, rebase, reset, merge or push" in notes
    assert "Upstream delivery notes" not in repo.prompt("HER-9-s1.retrieve"), "no deps, no notes"
    metrics = subprocess.run([sys.executable, os.path.join(SCRIPTS, "wf_metrics.py"), "--runs-dir", "archive", "--no-transcripts"],
                             cwd=repo.root, capture_output=True, text=True)
    assert metrics.returncode == 0, metrics.stderr
    assert len(repo.prompt("HER-9.decompose")) <= 3072


def test_epic_conflict(td):
    """A wave conflict goes to one merge agent with the two diffs; a failed resolution parks the subtask
    and skips its dependents, no ticket moves."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [], "tier": "simple"},
                          {"n": 4, "title": "D", "spec": "subtasks/4/spec.md", "deps": [2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in range(1, 5)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a")]},
              "HER-9-s2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b")]},
              "HER-9-s3": {"build": [build({"c.txt": "c\n"}, "Add c")]},
              "HER-9-s4": {"build": [build({"d.txt": "d\n"}, "Add d")]},
              "merge-HER-9-s2": {"merge": [{"result": "DONE\nkept both", "write": {"shared.txt": "one\nA\nB\nthree\n"}}]}}
    repo = Repo(td, "epicconflict", script, slots=3)
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert repo.has("d.txt") and repo.tickets() == ["HER-9"]
    prompt = repo.prompt("merge-HER-9-s2.merge")
    assert "stopped on conflicts in: shared.txt" in prompt
    assert "[HER-9] Change b" in repo.log(), "the resolution keeps the run's subject"

    script["merge-HER-9-s2"] = {"merge": [{"result": "BLOCKED: A or B"}]}
    repo2 = Repo(td, "epicpark", script, slots=3)
    write_epic_spec(repo2)
    r = repo2.driver("epic", "epic.md", "--slots", "3")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo2.manifest("HER-9")
    subs = {s["n"]: s for s in m["subtasks"]}
    assert subs[1]["status"] == "merged" and subs[2]["status"] == "parked" and subs[3]["status"] == "merged"
    assert subs[4]["status"] == "skipped", "a dependent of a parked subtask does not run"
    assert repo2.tickets() == [], "no ticket without the whole epic"
    assert repo2.has("parked/HER-9-s2:shared.txt".split(":")[1], "parked/HER-9-s2")
    assert m["status"] == "capped" and "parked/HER-9-s2" in r.stdout
    script["merge-HER-9-s2"] = {"merge": [{}, {"result": "DONE\nkept both", "write": {"shared.txt": "one\nA\nB\nthree\n"}}]}
    repo2.write_script(script)
    r = repo2.driver("resume", repo2.batch_dir("HER-9"), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo2.has("d.txt") and repo2.tickets() == ["HER-9"]
    assert repo2.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]

    bad = dict(graph, subtasks=[dict(graph["subtasks"][0], deps=[2]), dict(graph["subtasks"][1], deps=[1])])
    write_bad = dict(write)
    write_bad["{run}/graph.json"] = json.dumps(bad)
    repo3 = Repo(td, "epicbad", {"HER-9": {"decompose": [{"write": write_bad, "result": "DECOMPOSED"}]}}, slots=1)
    write_epic_spec(repo3)
    r = repo3.driver("epic", "epic.md", "--slots", "1")
    assert r.returncode == 2 and "cycle" in r.stdout, r.stdout
    assert not repo3.smokes()


def test_linear_epic(td):
    """A chain runs one slot in sequence, fast-forward all the way, no cherry-pick."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in range(1, 4)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}}
    for n in range(1, 4):
        script["HER-9-s%d" % n] = {"build": [build({"f%d.txt" % n: "%d\n" % n}, "Add part %d" % n)]}
    repo = Repo(td, "linear", script, slots=1)
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    assert m["batch"]["wave"] == 3
    assert all(s["merged"] == s["commit"] and s["slot"] == "slot-a" for s in m["subtasks"]), m["subtasks"]
    assert len(repo.smokes()) == 3
    assert not [ln for ln in repo.event_lines() if "sweep=1" in ln], "no gate-extra classes, nothing for a final gate to add"
    assert repo.tickets() == ["HER-9"]
    assert "Browser drive" not in repo.prompt("HER-9-s1.retrieve") and "Drive:" not in r.stdout, "no epic.drive, no drive"


def test_merge_by_path_only(td):
    """With gate.merge_all_paths off a merged gate fires a by_path rule only when the wave's paths match it."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in range(1, 4)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}}
    for n, path in ((1, "Hosts/h.txt"), (2, "f2.txt"), (3, "f3.txt")):
        script["HER-9-s%d" % n] = {"build": [build({path: "%d\n" % n}, "Add part %d" % n)]}
    repo = Repo(td, "bypath", script, slots=1, cfg={"gate": {"merge_all_paths": False}})
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    tips = [s["merged"] for s in sorted(m["subtasks"], key=lambda s: s["n"])]
    assert m["batch"]["wave"] == 3 and len([p for p in m["phases"] if p["phase"] == "merge-gate"]) == 3, m["phases"]
    smokes = repo.smokes()
    assert tips[0] in smokes, "the wave that touched Hosts/ still boots on its merged tree"
    assert tips[1] not in smokes and tips[2] not in smokes, "no forced boot on a wave whose paths match no rule"
    assert len(smokes) == 2, "one boot in subtask 1's own gate, one on its merged tree: %s" % smokes


def test_epic_drive(td):
    """With epic.drive the subtasks are told to leave their browser checks, and one drive agent takes
    them all on the merged tree: its report is recorded, what it edited is not. gate.final runs once,
    after the last wave, with no tests step when no spec names a class."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in (1, 2)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "drive": {"drive": [{"write": {"seed.txt": "the drive agent was here\n", ".claude/wf/runs/HER-9-drive/a.png": "png"},
                                   "result": "```\nDONE\nshown:\n- grid one shows it | a.png\nfailed:\n- tab two is hidden | an empty strip\nmanual:\n```\n"}]}}
    for n, check in ((1, "grid one shows it"), (2, "tab two is hidden")):
        script["HER-9-s%d" % n] = {"build": [dict(build({"f%d.txt" % n: "%d\n" % n}, "Add part %d" % n),
                                                  result=done("Add part %d" % n) + "manual:\n- %s\n" % check)]}
    final = 'echo "final $(git rev-parse HEAD) $(test -f f2.txt && echo merged)" >> "%s/drive/events.log"' % td.replace("\\", "/")
    repo = Repo(td, "drive", script, slots=1, cfg={"epic": {"drive": True, "drive_docs": ["kb/drive.md"]},
                                                   "gate": {"drive": "capture {run}/drive-spec.json", "final": [final]}})
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Drive: 1 shown, 1 failed, 0 left manual; evidence in " in r.stdout, r.stdout
    assert "Drive failed: tab two is hidden | an empty strip" in r.stdout, r.stdout
    assert "Run no browser drive in this subtask" in repo.prompt("HER-9-s1.retrieve")
    prompt = repo.prompt("drive.drive")
    assert "- grid one shows it" in prompt and "- tab two is hidden" in prompt and "### 2: B" in prompt, prompt
    assert "capture .claude/wf/runs/HER-9-drive/drive-spec.json" in prompt and "Read `kb/drive.md` in full" in prompt, prompt
    assert repo.git("show", "main:seed.txt") == "seed", "what the drive agent edited is not merged"
    assert repo.git("status", "--porcelain", "--untracked-files=no", cwd=repo.slot_paths[0]) == "", "nor left in the slot"
    assert os.path.exists(os.path.join(repo.slot_paths[0], ".claude/wf/runs/HER-9-drive/a.png")), "the evidence stays"
    assert "tab two is hidden | an empty strip" in repo.git("show", "main:archive/HER-9/drive.md")
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    assert [p["status"] for p in m["phases"] if p["phase"] == "epic-drive"] == ["pass"], m["phases"]
    events = repo.event_lines()
    finals = [ln for ln in events if ln.startswith("final ")]
    assert len(finals) == 1 and finals[0].endswith(" merged"), events
    assert not [ln for ln in events if ln.startswith("gate ") and "sweep=1" in ln], "no class named, so the final gate ran no tests"
    assert events.index(finals[0]) < events.index(next(ln for ln in events if ln.startswith("ticket "))), "the ticket follows the final gate"


def kill_driver(proc):
    proc.kill()
    proc.wait()
    proc.stdout.close()


def test_resume_queue(td):
    """A killed driver: an orphaned run that finishes gets merged, a dead one mid-build is resumed,
    a live one is waited for, nothing runs twice, each ticket moves once."""
    script = {"HER-1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), mark="started-a", wait=["go-a"]), build({"a.txt": "a2\n"}, "Add a again")]},
              "HER-2": {"build": [dict(build({"b.txt": "b\n"}, "Add b"), mark="started-b", wait=["go-b"])]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "resume", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    driver = repo.spawn("queue", "HER-1", "HER-2", "HER-3", "--slots", "2", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-a")) and os.path.exists(os.path.join(repo.td, "started-b")), "both builds")
    wait_for(lambda: all(repo.sub(repo.manifest(), t).get("pid") for t in ("HER-1", "HER-2")), "the run pids")
    m = repo.manifest()
    kill_driver(driver)
    wf_verify._kill_tree(repo.sub(m, "HER-1")["pid"])
    wait_for(lambda: not wf_verify._alive(repo.sub(m, "HER-1")["pid"]), "the dead run")
    b_slot = repo.slot_paths[[s["name"] for s in m["batch"]["slots"]].index(repo.sub(m, "HER-2")["slot"])]
    b_head = repo.git("rev-parse", "HEAD", cwd=b_slot)
    open(os.path.join(repo.td, "go-b"), "w").close()
    wait_for(lambda: repo.git("rev-parse", "HEAD", cwd=b_slot) != b_head, "the orphan's commit")
    wait_for(lambda: not wf_verify._alive(repo.sub(m, "HER-2")["pid"]), "the orphan's exit")
    assert not repo.tickets() and repo.log() == ["seed"], "nothing merged while the driver was dead"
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
    driver = repo2.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo2.td, "started-a")), "the build")
    wait_for(lambda: core_held_in(repo2, "batch-" + os.path.basename(repo2.batch_dir())), "the driver's batch lock")
    r = repo2.driver("resume", repo2.batch_dir())
    assert r.returncode == 2 and "still running" in r.stdout, r.stdout + r.stderr
    open(os.path.join(repo2.td, "go-a"), "w").close()
    assert driver.wait(timeout=120) == 0
    driver.stdout.close()


def core_held_in(repo, name):
    code = "import sys; sys.path.insert(0, %r); import wf2; print(wf2.held(%r))" % (SCRIPTS, name)
    return subprocess.run([sys.executable, "-c", code], cwd=repo.root, capture_output=True, text=True).stdout.strip() == "True"


def test_resume_mid_gate(td):
    """Killed during the merged gate: the orphan gate is waited out, the merge redone, one publish."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo = Repo(td, "resumegate", script, slots=1)
    repo.spec("HER-1")
    open(os.path.join(repo.root, "hold-gate"), "w").close()
    driver = repo.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: repo.smokes(), "the merged gate")
    time.sleep(0.2)
    kill_driver(driver)
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "merging"
    assert repo.log() == ["seed"], "nothing published yet"
    sentinel = os.path.join(repo.slot_paths[0], "under-the-gate.txt")
    open(sentinel, "w").close()
    resumed = repo.spawn("resume", repo.batch_dir())
    time.sleep(1.5)
    assert resumed.poll() is None, "resume waits for the orphan gate"
    assert not repo.tickets()
    assert os.path.exists(sentinel), "resume reset the slot under a gate still running there"
    os.remove(sentinel)
    os.remove(os.path.join(repo.root, "hold-gate"))
    output = resumed.communicate(timeout=180)[0]
    assert resumed.returncode == 0, output
    assert repo.tickets() == ["HER-1"]
    assert repo.log().count("[HER-1] Add a") == 1
    assert len(repo.smokes()) == 2, "the merge was redone and gated again"


def test_resume_epic(td):
    """Killed mid-wave: the finished sibling and the resumed one merge in `n` order; the epic goes on."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [1, 2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n%s\n## Issue\ni\n## Success criteria\n- c\n" % (n, "gate-extra: Cls" if n == 3 else "") for n in range(1, 4)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), mark="started-1", wait=["go-1"])]},
              "HER-9-s2": {"build": [dict(build({"b.txt": "b\n"}, "Add b"), mark="started-2", wait=["go-2"]), build({"b.txt": "b2\n"}, "Add b again")]},
              "HER-9-s3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "resumeepic", script, slots=2)
    write_epic_spec(repo)
    driver = repo.spawn("epic", "epic.md", "--slots", "2")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-1")) and os.path.exists(os.path.join(repo.td, "started-2")), "the wave")
    wait_for(lambda: all(s.get("pid") for s in repo.manifest("HER-9")["subtasks"][:2]), "the run pids")
    m = repo.manifest("HER-9")
    kill_driver(driver)
    subs = {s["n"]: s for s in m["subtasks"]}
    wf_verify._kill_tree(subs[2]["pid"])
    open(os.path.join(repo.td, "go-1"), "w").close()
    wait_for(lambda: not wf_verify._alive(subs[1]["pid"]), "the orphan sibling")
    r = repo.driver("resume", repo.batch_dir("HER-9"))
    assert r.returncode == 0, r.stdout + r.stderr
    log = repo.log()
    assert log[:4] == ["[HER-9] Record the epic HER-9", "[HER-9] Add c", "[HER-9] Add b again", "[HER-9] Add a"], log
    assert repo.tickets() == ["HER-9"]
    assert [ln for ln in repo.event_lines() if "sweep=1" in ln and "--class Cls" in ln], "the final gate ran after the resume"


def test_gate_dirt_refused(td):
    """Dirt during the merged gate means the gated tree is not the one to publish: refused, the ticket
    stays, resume refuses with the file intact, and once it is gone the batch finishes in the one slot."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "gatedirt", script, slots=1)
    repo.spec("HER-1")
    repo.spec("HER-2")
    open(os.path.join(repo.root, "hold-gate"), "w").close()
    driver = repo.spawn("queue", "HER-1", "HER-2", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: repo.smokes(), "the merged gate")
    stray = os.path.join(repo.slot_paths[0], "gate-stray.txt")
    with open(stray, "w") as f:
        f.write("from a process nobody tracks")
    os.remove(os.path.join(repo.root, "hold-gate"))
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "Halted: slot slot-a is dirty" in output and "gate-stray.txt" in output, output
    assert not repo.has("a.txt") and repo.tickets() == []
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["status"] == "merging" and m["batch"]["slots"][0]["held"] == 1, m["subtasks"]
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and "gate-stray.txt" in r.stdout, r.stdout + r.stderr
    assert os.path.exists(stray), "resume wiped a file nobody can account for"
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "merging"
    os.remove(stray)
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1", "HER-2"] and repo.has("a.txt") and repo.has("b.txt")
    assert repo.manifest()["batch"]["slots"][0]["held"] is None, "the hold ended with the recovery"


def test_waiting_on_merge(td):
    """A slot whose built run waits its turn to merge is still owned: a second batch cannot move it,
    and dirt there stops the merge and every later resume before any file is touched. An idle slot,
    clean and on the integration branch, is owned too."""
    review = '```json\n{"findings": []}\n```'
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")], "review": [{"mark": "in-review", "wait": ["go-1"], "result": review}]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", wait=["in-review"])]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo = Repo(td, "waiting", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo.spec(t)
    open(os.path.join(repo.root, "hold-gate"), "w").close()
    driver = repo.spawn("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "task", "--no-sweep")
    wait_for(lambda: repo.smokes(), "HER-2's merged gate")
    repo.touch("go-1")
    wait_for(lambda: repo.sub(repo.manifest(), "HER-1")["status"] == "built", "HER-1 built, waiting on the merge")
    m = repo.manifest()
    assert repo.sub(m, "HER-1")["slot"] == "slot-a" and repo.sub(m, "HER-2")["status"] == "merging", m["subtasks"]
    head = repo.slot_head(0)
    r = repo.driver("queue", "HER-3", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and repo.slot_head(0) == head, "a second batch moved a slot the first owns: " + r.stdout
    stray = os.path.join(repo.slot_paths[0], "waiting-stray.txt")
    with open(stray, "w") as f:
        f.write("x")
    os.remove(os.path.join(repo.root, "hold-gate"))
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "waiting-stray.txt" in output, output
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "built" and repo.has("b.txt") and not repo.has("a.txt")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and "nothing resumed" in r.stdout and "waiting-stray.txt" in r.stdout, r.stdout + r.stderr
    assert os.path.exists(stray)
    assert repo.slot_head(0) == head, "the built commit stays where the run left it"
    os.remove(stray)
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(repo.tickets()) == ["HER-1", "HER-2"] and repo.has("a.txt")

    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", wait=["go-2"])]},
              "HER-3": {"build": [build({"c.txt": "c\n"}, "Add c")]}}
    repo2 = Repo(td, "idleowned", script, slots=2)
    for t in ("HER-1", "HER-2", "HER-3"):
        repo2.spec(t)
    driver = repo2.spawn("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    wait_for(lambda: repo2.sub(repo2.manifest(), "HER-1")["status"] == "closed", "HER-1 closed, its slot idle")
    assert repo2.sub(repo2.manifest(), "HER-1")["slot"] == "slot-a"
    r = repo2.driver("queue", "HER-3", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "slot slot-a is in use by another driver" in r.stdout, r.stdout + r.stderr
    assert not repo2.has("c.txt")
    repo2.touch("go-2")
    output = driver.communicate(timeout=120)[0]
    driver.stdout.close()
    assert driver.returncode == 0, output


MERGE_HOLDER = """import os, sys, time
sys.path.insert(0, %r)
import wf2
with wf2.lock(sys.argv[1]):
    open(sys.argv[2], "w").close()
    while not os.path.exists(sys.argv[3]):
        time.sleep(0.05)
""" % SCRIPTS


def test_side_by_side(td):
    """A second batch takes the slots the first does not own and runs beside it; a batch holds
    merge-<integration> from its merge through its gate, and one that finds it taken waits its turn."""
    script = {"HER-%d" % n: {"build": [build({"%s.txt" % c: "%s\n" % c}, "Add %s" % c)]} for n, c in enumerate("abcd", 1)}
    repo = Repo(td, "sidebyside", script, slots=3)
    for t in script:
        repo.spec(t)
    runs = os.path.join(repo.root, ".claude/wf/runs")

    def queues():
        return sorted(d for d in os.listdir(runs) if d.startswith("queue-"))

    def load(name):
        return wf_manifest.load(os.path.join(runs, name))

    hold = os.path.join(repo.root, "hold-gate")
    open(hold, "w").close()
    first = repo.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: repo.smokes(), "the first batch's merged gate")
    a = queues()[0]
    assert repo.held_lock("merge-main"), "the merge turn lasts through the merged gate"
    second = repo.spawn("queue", "HER-2", "HER-3", "--slots", "2", "--tier", "simple", "--no-sweep")
    wait_for(lambda: len(queues()) == 2 and load(queues()[1])["batch"]["slots"], "the second batch")
    b = queues()[1]
    assert [s["name"] for s in load(a)["batch"]["slots"]] == ["slot-a"]
    assert [s["name"] for s in load(b)["batch"]["slots"]] == ["slot-b", "slot-c"], "the second batch takes the free slots"
    os.remove(hold)
    for proc in (first, second):
        output = proc.communicate(timeout=240)[0]
        proc.stdout.close()
        assert proc.returncode == 0, output
    assert all(repo.has(f) for f in ("a.txt", "b.txt", "c.txt")) and sorted(repo.tickets()) == ["HER-1", "HER-2", "HER-3"]
    assert len(repo.log()) == 4, "three commits in a line on the seed: %s" % repo.log()

    holder = os.path.join(repo.td, "merge_holder.py")
    with open(holder, "w", encoding="utf-8") as f:
        f.write(MERGE_HOLDER)
    taken, go = os.path.join(repo.td, "merge-taken"), os.path.join(repo.td, "merge-go")
    other = subprocess.Popen([sys.executable, holder, "merge-main", taken, go], cwd=repo.root)
    wait_for(lambda: os.path.exists(taken), "the merge lock taken elsewhere")
    third = repo.spawn("queue", "HER-4", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: len(queues()) == 3 and repo.sub(load(queues()[2]), "HER-4")["status"] == "built", "HER-4 built")
    time.sleep(1)
    assert repo.sub(load(queues()[2]), "HER-4")["status"] == "built" and not repo.has("d.txt"), "it merged without its turn"
    open(go, "w").close()
    output = third.communicate(timeout=240)[0]
    third.stdout.close()
    other.wait(timeout=60)
    assert third.returncode == 0, output
    assert repo.has("d.txt") and "HER-4" in repo.tickets()
    assert load(queues()[2])["batch"]["slots"][0]["gate_wait_s"] > 0, "the wait for the turn is on the slot"


def test_epic_beside_queue(td):
    """An epic's wave built before another batch published: it is picked onto the new tip, gated and
    published there, and the next subtask starts from both."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [1], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in (1, 2)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [build({"f1.txt": "1\n"}, "Add part 1", mark="s1-started", wait=["HER-1.merged"])]},
              "HER-9-s2": {"build": [build({"f2.txt": "2\n"}, "Add part 2")]},
              "HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo = Repo(td, "epicbeside", script, slots=2)
    repo_config_touch(repo)
    write_epic_spec(repo)
    repo.spec("HER-1")
    epic = repo.spawn("epic", "epic.md", "--slots", "1")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "s1-started")), "the epic's first subtask running")
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [s["name"] for s in repo.manifest()["batch"]["slots"]] == ["slot-b"], "the queue took the slot the epic left"
    queued = repo.sub(repo.manifest(), "HER-1")["merged"]
    output = epic.communicate(timeout=240)[0]
    epic.stdout.close()
    assert epic.returncode == 0, output
    assert all(repo.has(f) for f in ("a.txt", "f1.txt", "f2.txt"))
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    subs = {s["n"]: s for s in m["subtasks"]}
    assert subs[1]["merged"] != subs[1]["commit"], "the wave was picked onto the other batch's commit"
    assert check_ancestor(repo, queued, subs[1]["merged"]) and check_ancestor(repo, subs[1]["merged"], subs[2]["merged"])
    assert sorted(repo.tickets()) == ["HER-1", "HER-9"]


def each_graph():
    """1 and 2 independent, 3 needs only 2."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [], "tier": "simple"},
                          {"n": 3, "title": "C", "spec": "subtasks/3/spec.md", "deps": [2], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in range(1, 4)}
    write["{run}/graph.json"] = json.dumps(graph)
    return {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}}


def test_epic_merge_each(td):
    """With epic.merge "each" a subtask merges while its sibling still runs, and its dependent starts
    at once: subtask 1 finishes only after 3 started, which a wave would never allow. 1's late commit
    is picked onto the moved tip, and its conflict there gets the merge agent."""
    script = each_graph()
    script.update({"HER-9-s1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a", wait=["s3-started"])]},
                   "HER-9-s2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b")]},
                   "HER-9-s3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="s3-started")]},
                   "merge-HER-9-s1": {"merge": [{"result": "DONE\nkept both", "write": {"shared.txt": "one\nB\nA\nthree\n"}}]}})
    repo = Repo(td, "mergeeach", script, slots=2, cfg={"epic": {"merge": "each"}})
    write_epic_spec(repo)
    r = repo.driver("epic", "epic.md", "--slots", "2")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "B", "A", "three"]
    assert repo.has("c.txt") and repo.tickets() == ["HER-9"]
    m = wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))
    subs = {s["n"]: s for s in m["subtasks"]}
    assert check_ancestor(repo, subs[2]["merged"], subs[3]["merged"]), "3 built on 2's merge"
    assert not check_ancestor(repo, subs[1]["merged"], subs[3]["merged"]), "3 did not wait for 1"
    assert m["batch"]["wave"] == 3, "one merge per subtask"
    assert "stopped on conflicts in: shared.txt" in repo.prompt("merge-HER-9-s1.merge")


def test_epic_merge_each_resume(td):
    """Killed while 1 and 3 still run and 2 is merged: the resume merges both and finishes the epic."""
    script = each_graph()
    script.update({"HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a", mark="s1-started", wait=["go"])]},
                   "HER-9-s2": {"build": [build({"b.txt": "b\n"}, "Add b")]},
                   "HER-9-s3": {"build": [build({"c.txt": "c\n"}, "Add c", mark="s3-started", wait=["go"])]}})
    repo = Repo(td, "mergeeachresume", script, slots=2, cfg={"epic": {"merge": "each"}})
    write_epic_spec(repo)
    driver = repo.spawn("epic", "epic.md", "--slots", "2")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "s1-started")) and os.path.exists(os.path.join(repo.td, "s3-started")), "1 and 3 running")
    wait_for(lambda: all(s.get("pid") for n, s in enumerate(repo.manifest("HER-9")["subtasks"]) if n != 1), "the run pids")
    subs = {s["n"]: s for s in repo.manifest("HER-9")["subtasks"]}
    assert subs[2]["status"] == "merged", subs
    kill_driver(driver)
    open(os.path.join(repo.td, "go"), "w").close()
    wait_for(lambda: not wf_verify._alive(subs[1]["pid"]) and not wf_verify._alive(subs[3]["pid"]), "the orphan runs")
    r = repo.driver("resume", repo.batch_dir("HER-9"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert all(repo.has(f) for f in ("a.txt", "b.txt", "c.txt")) and repo.tickets() == ["HER-9"]


def test_epic_dirty_resume(td):
    """Killed during a wave's merged gate: a sibling's slot, untouched by the merge, is not wiped."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"},
                          {"n": 2, "title": "B", "spec": "subtasks/2/spec.md", "deps": [], "tier": "simple"}]}
    write = {"{run}/subtasks/%d/spec.md" % n: "# Part %d\n## Issue\ni\n## Success criteria\n- c\n" % n for n in (1, 2)}
    write["{run}/graph.json"] = json.dumps(graph)
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]},
              "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-9-s2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "epicdirty", script, slots=2)
    write_epic_spec(repo)
    open(os.path.join(repo.root, "hold-gate"), "w").close()
    driver = repo.spawn("epic", "epic.md", "--slots", "2")
    wait_for(lambda: repo.smokes(), "the wave's merged gate")
    kill_driver(driver)
    os.remove(os.path.join(repo.root, "hold-gate"))
    m = repo.manifest("HER-9")
    assert all(s["status"] == "merging" for s in m["subtasks"]), m["subtasks"]
    sibling = m["batch"]["slots"][1]["path"]
    stray = os.path.join(sibling, "sibling-stray.txt")
    with open(stray, "w") as f:
        f.write("x")
    r = repo.driver("resume", repo.batch_dir("HER-9"))
    assert r.returncode == 2 and "sibling-stray.txt" in r.stdout, r.stdout + r.stderr
    assert os.path.exists(stray), "resume wiped a sibling's slot"
    assert not repo.tickets()
    os.remove(stray)
    r = repo.driver("resume", repo.batch_dir("HER-9"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("a.txt") and repo.has("b.txt") and repo.tickets() == ["HER-9"]
    assert all(s["held"] is None for s in wf_manifest.load(os.path.join(repo.root, "archive/HER-9"))["batch"]["slots"])


def test_epic_gate_dirt(td):
    """Dirt during a wave's gate or the final gate: nothing is published, no ticket moves, and the epic
    finishes once the file is gone."""
    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"}]}
    write = {"{run}/subtasks/1/spec.md": "# Part 1\ngate-extra: Cls\n## Issue\ni\n## Success criteria\n- c\n", "{run}/graph.json": json.dumps(graph)}
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}, "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo = Repo(td, "epicgatedirt", script, slots=1)
    write_epic_spec(repo)
    hold = os.path.join(repo.root, "hold-gate")
    stray = os.path.join(repo.slot_paths[0], "epic-stray.txt")
    open(hold, "w").close()
    driver = repo.spawn("epic", "epic.md", "--slots", "1")
    wait_for(lambda: repo.smokes(), "the wave's merged gate")
    open(stray, "w").close()
    os.remove(hold)
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "epic-stray.txt" in output, output
    assert not repo.has("a.txt") and not repo.tickets()
    assert repo.manifest("HER-9")["subtasks"][0]["status"] == "merging"
    assert os.path.exists(stray)
    os.remove(stray)
    final_hold = os.path.join(repo.root, "hold-final")
    open(final_hold, "w").close()
    resumed = repo.spawn("resume", repo.batch_dir("HER-9"))
    wait_for(lambda: [ln for ln in repo.event_lines() if "sweep=1" in ln], "the final gate")
    assert repo.has("a.txt")
    open(stray, "w").close()
    os.remove(final_hold)
    resumed_output = resumed.communicate(timeout=180)[0]
    resumed.stdout.close()
    assert resumed.returncode == 2 and "epic-stray.txt" in resumed_output, resumed_output
    assert repo.tickets() == [] and repo.manifest("HER-9")["batch"]["stage"] == "waves", "a final gate on a tree that is not the tip counted"
    os.remove(stray)
    r = repo.driver("resume", repo.batch_dir("HER-9"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-9"]


def test_gate_litter(td):
    """A red gate that leaves a file behind stops before the merge agent: `git add -A` would commit the
    litter as the agent's fix."""
    script = {"HER-1": {"build": [build({"red-a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"red-b.txt": "b\n"}, "Add b", wait=["HER-1.merged"])]},
              "merge-HER-2": {"merge": [{"result": "DONE\nnothing to change"}]}}
    repo = Repo(td, "gatelitter", script, slots=2)
    gate = os.path.join(repo.td, "gate.sh")
    with open(gate, encoding="utf-8", newline="") as f:
        body = f.read()
    with open(gate, "w", encoding="utf-8", newline="\n") as f:
        f.write(body.replace("test -f red-a.txt && test -f red-b.txt && {", "test -f red-a.txt && test -f red-b.txt && { echo x > gate-litter.txt;"))
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "gate-litter.txt" in r.stdout, r.stdout + r.stderr
    assert "merge-HER-2.merge" not in os.listdir(os.path.join(repo.td, "prompts")), "the agent ran over the gate's litter"
    assert not repo.has("red-b.txt") and repo.tickets() == ["HER-1"]


def test_unmerged_tip_refused(td):
    """Commits on a slot branch that integration does not hold: refused by a new batch, by `slot add`
    and mid-batch, naming the commit; every commit stays on its branch."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "unmerged", script, slots=1)
    repo.spec("HER-1")
    repo.spec("HER-2")
    slot = repo.slot_paths[0]
    repo.git("commit", "-q", "--allow-empty", "-m", "a human's work", cwd=slot)
    human = repo.git("rev-parse", "HEAD", cwd=slot)
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "halted before any ticket" in r.stdout and human[:8] in r.stdout and "wt/slot-a" in r.stdout, r.stdout + r.stderr
    assert repo.git("rev-parse", "wt/slot-a") == human and repo.log() == ["seed"]
    repo.git("branch", "wt/other", human)
    fresh = os.path.join(repo.td, "slot-fresh").replace("\\", "/")
    r = repo.driver("slot", "add", fresh, "--no-build", "--branch", "wt/other", "--database", "db_f", "--port", "5999")
    assert r.returncode != 0 and human[:8] in r.stdout + r.stderr, r.stdout + r.stderr
    assert repo.git("rev-parse", "wt/other") == human and not os.path.exists(fresh)
    repo.git("merge", "-q", "--ff-only", human)
    repo.reconfigure(transition='echo "ticket {id} x" >> "%s"; git commit -q --allow-empty -m "made during the batch"' % repo.events)
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "1", "--tier", "simple", "--no-sweep")
    during = repo.git("rev-parse", "wt/slot-a")
    assert r.returncode == 2 and "Halted: slot slot-a holds %s" % during[:8] in r.stdout, r.stdout + r.stderr
    assert repo.git("log", "-1", "--format=%s", "wt/slot-a") == "made during the batch"
    assert repo.sub(repo.manifest(), "HER-2")["status"] == "pending"


def test_parked_kept(td):
    """A parked branch from before is not overwritten; a human's commits on this batch's parked branch
    land under the run's subject through `--retry`, with no second merge agent."""
    script = {"HER-1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a")]},
              "HER-2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b", wait=["HER-1.merged"])]},
              "merge-HER-2": {"merge": [{"result": "BLOCKED: A or B"}]}}
    repo = Repo(td, "parked", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    repo.git("branch", "parked/HER-2", "main")
    older = repo.git("rev-parse", "parked/HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    sub = repo.sub(repo.manifest(), "HER-2")
    assert repo.git("rev-parse", "parked/HER-2") == older, "an existing parked branch was overwritten"
    assert sub["parked"] == "parked/HER-2-2" and repo.git("show", "parked/HER-2-2:shared.txt").splitlines()[1] == "B"
    assert "parked/HER-2-2" in r.stdout

    fix = os.path.join(repo.td, "fix").replace("\\", "/")
    repo.git("worktree", "add", "-q", "--detach", fix, "main")
    repo.git("checkout", "-q", "parked/HER-2-2", "--", ".", cwd=fix)
    with open(os.path.join(fix, "shared.txt"), "w", newline="\n") as f:
        f.write("one\nA\nB by hand\nthree\n")
    repo.git("add", "-A", cwd=fix)
    repo.git("commit", "-qm", "first half of the fix", cwd=fix)
    with open(os.path.join(fix, "human.txt"), "w", newline="\n") as f:
        f.write("h\n")
    repo.git("add", "-A", cwd=fix)
    repo.git("commit", "-qm", "second half of the fix", cwd=fix)
    fixed = repo.git("rev-parse", "HEAD", cwd=fix)
    repo.git("branch", "-f", "parked/HER-2-2", fixed)
    repo.git("worktree", "remove", "--force", fix)
    repo.set_manifest(lambda m: m["batch"]["slots"][0].update(held=2))
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert all(s["held"] is None for s in repo.manifest()["batch"]["slots"]), "a parked sub's hold ended with a clean slot"
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B by hand", "three"] and repo.has("human.txt")
    assert repo.log().count("[HER-2] Change b") == 1, repo.log()
    assert "first half of the fix" not in repo.log()
    assert repo.prompt("merge-HER-2.merge").count("=====") == 1, "the human's fix needs no agent"
    assert repo.git("rev-parse", "parked/HER-2-2") == fixed and repo.git("rev-parse", "parked/HER-2") == older
    ticket_follows_gate(repo, repo.sub(repo.manifest(), "HER-2"), "HER-2")


def test_agent_commit_not_merged(td):
    """An agent's commit followed by a capped run never merges: only the run's green close does."""
    commit = [["add", "-A"], ["commit", "-qm", "the agent committed"]]
    script = {"HER-1": {"build": [dict(build({"a.txt": "a\n"}, "Add a"), git=commit, subtype="error_max_turns"), {"result": "DONE\nsubject: A\nA.\n"}]},
              "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b")]}}
    repo = Repo(td, "agentcommit", script, slots=2)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    sub = repo.sub(m, "HER-1")
    assert sub["status"] == "stopped" and "did not close" in sub["stop"], sub
    assert not repo.has("a.txt") and not repo.tickets() and m["batch"]["slots"][0]["held"] == 1
    assert "the agent committed" in repo.log("wt/slot-a") and "did not close" in r.stdout, r.stdout


def test_ticket_once(td):
    """Across a kill a ticket call neither repeats nor overlaps: an orphaned call holds the slot until
    it ends, a journal skips what ran, a repeat after a closed sub moves nothing. With the call killed
    too and no tracker to ask, it is not repeated and says so; with `state`, a call that landed is not
    repeated and a ticket a human advanced stays. A retried comment is told to look before it posts."""
    gapped = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", gaps="- half | needs a user decision")]},
              "HER-1.close": {"comment": [{"result": "commented"}]}}
    repo = Repo(td, "ticketorphan", gapped, slots=1)
    td_fwd = repo.td.replace("\\", "/")
    holding = 'touch "%s/started-{id}"; while test -f "%s/hold-ticket"; do sleep 0.05; done; ' % (td_fwd, td_fwd)
    repo.reconfigure(transition=holding + 'echo "ticket {id} x" >> "%s"' % repo.events)
    repo.spec("HER-1")
    repo.touch("hold-ticket")
    driver = repo.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "started-HER-1")), "the transition")
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "merged"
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
    repo.set_manifest(lambda m: m["subtasks"][0].update(status="merged"))
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1"] and repo.prompt("HER-1.close.comment").count("=====") == 1, "a journal skips what ran"

    repo2 = Repo(td, "ticketkilled", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    td2 = repo2.td.replace("\\", "/")
    repo2.reconfigure(transition='touch "%s/started-{id}"; while test -f "%s/hold-ticket"; do sleep 0.05; done; echo "ticket {id} x" >> "%s"' % (td2, td2, repo2.events))
    repo2.spec("HER-1")
    repo2.touch("hold-ticket")
    driver = repo2.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo2.td, "started-HER-1")), "the transition")
    pids = repo2.pids("slot-slot-a")
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo2.held_lock("slot-slot-a"), "the ticket call's death")
    repo2.set_manifest(lambda m: m["batch"]["slots"][0].update(held=1))
    repo2.remove("hold-ticket")
    r = repo2.driver("resume", repo2.batch_dir())
    assert r.returncode == 0 and "not repeated" in r.stdout, r.stdout + r.stderr
    m = repo2.manifest()
    assert repo2.tickets() == [] and repo2.sub(m, "HER-1")["status"] == "closed", "the killed close finishes without a second call"
    assert m["batch"]["slots"][0]["held"] is None, "the hold ended on the merged path"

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
    driver = repo3.spawn("queue", "HER-1", "HER-2", "HER-3", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo3.td, "started-HER-1")), "the transition")
    pids = repo3.pids("slot-slot-a")
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo3.held_lock("slot-slot-a"), "the ticket call's death")
    repo3.remove("hold-HER-1")
    r = repo3.driver("resume", repo3.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo3.tickets() == ["HER-1", "HER-3"], repo3.tickets()
    assert "HER-1: left at Moved" in r.stdout and "HER-2: left at Done" in r.stdout, r.stdout

    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a", gaps="- half | needs a user decision")]},
              "HER-1.close": {"comment": [{"mark": "commenting", "wait": ["never"], "result": "x"}, {"result": "commented"}]}}
    repo4 = Repo(td, "ticketcomment", script, slots=1)
    repo4.spec("HER-1")
    driver = repo4.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo4.td, "commenting")), "the comment agent")
    pids = repo4.pids("slot-slot-a")
    assert len(pids) >= 2, "the agent is recorded on the slot lock: %s" % pids
    kill_driver(driver)
    wf_verify._kill_tree(pids[0])
    wait_for(lambda: not repo4.held_lock("slot-slot-a"), "the ticket call's death")
    r = repo4.driver("resume", repo4.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    prompts = repo4.prompt("HER-1.close.comment").split("=====")
    assert "cut off" not in prompts[0] and "cut off" in prompts[1], prompts
    assert repo4.tickets() == ["HER-1"], "the transition ran before the kill and is not repeated"


def test_ticket_failed(td):
    """A failed ticket call is no close: not done, exit 2, named in the report, retried by a plain resume
    with no second merge or gate, also for a commit that was cherry-picked onto the tip."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}, "HER-2": {"build": [build({"b.txt": "b\n"}, "Add b", wait=["HER-1.merged"])]}}
    repo = Repo(td, "ticketfail", script, slots=2)
    td_fwd = repo.td.replace("\\", "/")
    repo.reconfigure(state="echo Open", move_from="^Open$",
                     transition='if test {id} = HER-2 && ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"; touch "%s/{id}.merged"'
                                % (td_fwd, repo.events, td_fwd))
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "not done" in r.stdout and "FAILED: HER-2 transition: tracker down" in r.stdout, r.stdout + r.stderr
    m = repo.manifest()
    sub = repo.sub(m, "HER-2")
    assert sub["status"] == "ticket_failed" and m["status"] != "done" and repo.has("b.txt"), sub
    assert sub["merged"] != sub["commit"], "the commit was cherry-picked"
    assert "Continue with: wf2.py resume" in r.stdout
    smokes = len(repo.smokes())
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 2 and repo.sub(repo.manifest(), "HER-2")["status"] == "ticket_failed", "still down, still visible: " + r.stdout
    repo.touch("tracker-up")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0 and "Outcome: done" in r.stdout, r.stdout + r.stderr
    assert repo.tickets() == ["HER-1", "HER-2"] and repo.sub(repo.manifest(), "HER-2")["status"] == "closed"
    assert len(repo.smokes()) == smokes and repo.log().count("[HER-2] Add b") == 1, "a merged commit is not merged or gated again"

    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"}]}
    write = {"{run}/subtasks/1/spec.md": "# Part 1\n## Issue\ni\n## Success criteria\n- c\n", "{run}/graph.json": json.dumps(graph)}
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}, "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo2 = Repo(td, "ticketfailepic", script, slots=1)
    repo2.reconfigure(state="echo Open", move_from="^Open$",
                      transition='if ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"' % (repo2.td.replace("\\", "/"), repo2.events))
    write_epic_spec(repo2)
    r = repo2.driver("epic", "epic.md", "--slots", "1")
    m = repo2.manifest("HER-9")
    assert r.returncode == 2 and "FAILED" in r.stdout and m["batch"]["stage"] == "tickets" and m["status"] != "done", r.stdout + r.stderr
    assert not repo2.has("archive/HER-9/manifest.json")
    repo2.touch("tracker-up")
    r = repo2.driver("resume", repo2.batch_dir("HER-9"))
    assert r.returncode == 0 and repo2.tickets() == ["HER-9"] and repo2.has("archive/HER-9/manifest.json"), r.stdout + r.stderr

    # Without `state` there is no telling whether the failed call moved the ticket: a retry reports it.
    repo3 = Repo(td, "ticketfailblind", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo3.reconfigure(transition='if ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"' % (repo3.td.replace("\\", "/"), repo3.events))
    repo3.spec("HER-1")
    r = repo3.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2 and "FAILED: HER-1 transition: tracker down" in r.stdout, r.stdout + r.stderr
    repo3.touch("tracker-up")
    r = repo3.driver("resume", repo3.batch_dir())
    assert r.returncode == 0 and "check it by hand" in r.stdout and repo3.tickets() == [], r.stdout + r.stderr


def test_orphan_merge_agent(td):
    """A driver killed under a merge agent: resume waits for the agent, keeps what it left on a rescue
    ref, gives the commit its one agent again, and publishes only the gated commit."""
    script = {"HER-1": {"build": [build({"red-a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"red-b.txt": "b\n"}, "Add b", wait=["HER-1.merged"])]},
              "merge-HER-2": {"merge": [{"mark": "agent-on", "wait": ["go-agent"], "write": {"orphan.txt": "edit\n"}, "result": "DONE\nfixed"},
                                        {"delete": ["red-a.txt"], "result": "DONE\nremoved the clash"}]}}
    repo = Repo(td, "orphanagent", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    driver = repo.spawn("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    wait_for(lambda: os.path.exists(os.path.join(repo.td, "agent-on")), "the merge agent")
    m = repo.manifest()
    sub = repo.sub(m, "HER-2")
    assert sub["status"] == "fixing", sub
    kill_driver(driver)
    tip = repo.git("rev-parse", "main")
    repo.set_manifest(lambda m: repo.sub(m, "HER-2") and [s.update(held=2) for s in m["batch"]["slots"] if s["name"] == sub["slot"]])
    resumed = repo.spawn("resume", repo.batch_dir())
    time.sleep(1.5)
    assert resumed.poll() is None and repo.held_lock("slot-" + sub["slot"]), "resume runs under a live merge agent"
    assert repo.git("rev-parse", "main") == tip and repo.prompt("merge-HER-2.merge").count("=====") == 1
    repo.touch("go-agent")
    output = resumed.communicate(timeout=180)[0]
    resumed.stdout.close()
    assert resumed.returncode == 0, output
    assert repo.prompt("merge-HER-2.merge").count("=====") == 2, "the agent got its one try again"
    assert repo.has("red-b.txt") and not repo.has("red-a.txt") and not repo.has("orphan.txt"), "the orphan's edit reached the integration branch"
    ticket_follows_gate(repo, repo.sub(repo.manifest(), "HER-2"), "HER-2")
    assert all(s["held"] is None for s in repo.manifest()["batch"]["slots"]), "the hold ended on the fixing path"
    rescue = repo.git("for-each-ref", "--format=%(refname)", "refs/wf2/rescue/").splitlines()
    assert len(rescue) == 1 and repo.git("show", rescue[0] + ":orphan.txt") == "edit", rescue


def test_agent_moves_head(td):
    """A merge agent that switches the slot's branch is no fix: the driver never moves that branch, the
    slot goes back, the commit parks."""
    script = {"HER-1": {"build": [build({"red-a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [build({"red-b.txt": "b\n"}, "Add b", wait=["HER-1.merged"])]},
              "merge-HER-2": {"merge": [{"delete": ["red-a.txt"], "git": [["checkout", "-q", "-b", "elsewhere"]], "result": "DONE\nfixed"}]}}
    repo = Repo(td, "agentmoves", script, slots=2)
    repo_config_touch(repo)
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    sub = repo.sub(repo.manifest(), "HER-2")
    assert sub["status"] == "parked" and "moved HEAD" in sub["stop"], sub
    assert repo.git("log", "-1", "--format=%s", "elsewhere") == "[HER-2] Add b", "the driver moved the branch the agent switched to"
    assert not repo.has("red-b.txt") and repo.tickets() == ["HER-1"]
    for i, s in enumerate(repo.slot_paths):
        assert repo.git("symbolic-ref", "--short", "HEAD", cwd=s) == "wt/%s" % os.path.basename(s) and batch.dirty_paths(s) == []
        assert repo.slot_head(i) == repo.git("rev-parse", "main")


def test_unresolved_conflicts(td):
    """DONE proves nothing: markers left in the tree, or a modify/delete conflict left as it stopped, park."""
    script = {"HER-1": {"build": [build({"shared.txt": "one\nA\nthree\n"}, "Change a")]},
              "HER-2": {"build": [build({"shared.txt": "one\nB\nthree\n"}, "Change b", wait=["HER-1.merged"])]},
              "merge-HER-2": {"merge": [{"write": {"shared.txt": "<<<<<<< ours\nA\n=======\nB\n>>>>>>> theirs\n"}, "result": "DONE\nresolved"}]},
              # HER-4 must start from a tip that still has seed.txt: HER-3 holds back until it has.
              "HER-3": {"build": [dict(build({"c.txt": "c\n"}, "Remove seed", wait=["HER-4.started"]), delete=["seed.txt"])]},
              "HER-4": {"build": [build({"seed.txt": "changed\n"}, "Change seed", mark="HER-4.started", wait=["HER-3.merged"])]},
              "merge-HER-4": {"merge": [{"result": "DONE\nresolved"}]}}
    repo = Repo(td, "unresolved", script, slots=2)
    repo_config_touch(repo)
    for t in ("HER-1", "HER-2", "HER-3", "HER-4"):
        repo.spec(t)
    r = repo.driver("queue", "HER-1", "HER-2", "HER-3", "HER-4", "--slots", "2", "--tier", "simple", "--no-sweep")
    assert r.returncode == 2, r.stdout + r.stderr
    m = repo.manifest()
    assert repo.sub(m, "HER-2")["status"] == "parked" and repo.sub(m, "HER-4")["status"] == "parked", m["subtasks"]
    assert repo.git("show", "main:shared.txt").splitlines()[1] == "A" and not repo.has("seed.txt")
    assert sorted(repo.tickets()) == ["HER-1", "HER-3"], repo.tickets()
    assert "[HER-2] Change b" not in repo.log() and "[HER-4] Change seed" not in repo.log()


def test_empty_pick(td):
    """A commit the integration branch already holds merges as nothing: no gate, no publish, no new ticket."""
    repo = Repo(td, "emptypick", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo.spec("HER-1")
    r = repo.driver("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep")
    assert r.returncode == 0, r.stdout + r.stderr
    tip = repo.git("rev-parse", "main")
    smokes = len(repo.smokes())
    repo.set_manifest(lambda m: m["subtasks"][0].update(status="built", merged=None))
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    sub = repo.sub(repo.manifest(), "HER-1")
    assert sub["status"] == "closed" and sub["merged"] == tip and repo.git("rev-parse", "main") == tip, sub
    assert len(repo.smokes()) == smokes and repo.tickets() == ["HER-1"]
    assert batch.dirty_paths(repo.slot_paths[0]) == []
    assert not os.path.exists(os.path.join(repo.git("rev-parse", "--git-path", "CHERRY_PICK_HEAD", cwd=repo.slot_paths[0])))


def test_publish_refused(td):
    """The integration branch moved under a gate: compare-and-swap or fast-forward refuses, the other
    commit survives, the run stays built, a resume merges it on the new tip. Both shapes of branch."""
    repo = Repo(td, "cas", {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
    repo.spec("HER-1")
    repo.git("branch", "release", "main")
    open(os.path.join(repo.root, "hold-gate"), "w").close()
    driver = repo.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep", "--integration", "release")
    wait_for(lambda: repo.smokes(), "the merged gate")
    other = repo.git("commit-tree", "release^{tree}", "-p", "release", "-m", "landed meanwhile")
    repo.git("update-ref", "refs/heads/release", other)
    os.remove(os.path.join(repo.root, "hold-gate"))
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "did not take HER-1" in output, output
    assert repo.git("rev-parse", "release") == other, "a compare-and-swap overwrote the other commit"
    assert repo.sub(repo.manifest(), "HER-1")["status"] == "built" and not repo.tickets()
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    assert check_ancestor(repo, other, "release") and repo.has("a.txt", "release") and repo.tickets() == ["HER-1"]

    graph = {"subtasks": [{"n": 1, "title": "A", "spec": "subtasks/1/spec.md", "deps": [], "tier": "simple"}]}
    write = {"{run}/subtasks/1/spec.md": "# Part 1\n## Issue\ni\n## Success criteria\n- c\n", "{run}/graph.json": json.dumps(graph)}
    script = {"HER-9": {"decompose": [{"write": write, "result": "DECOMPOSED"}]}, "HER-9-s1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}
    repo2 = Repo(td, "casepic", script, slots=1)
    write_epic_spec(repo2)
    open(os.path.join(repo2.root, "hold-gate"), "w").close()
    driver = repo2.spawn("epic", "epic.md", "--slots", "1")
    wait_for(lambda: repo2.smokes(), "the wave's merged gate")
    repo2.write("meanwhile.txt", "m\n")
    repo2.git("add", "meanwhile.txt")
    repo2.git("commit", "-qm", "landed meanwhile")
    other = repo2.git("rev-parse", "main")
    os.remove(os.path.join(repo2.root, "hold-gate"))
    output = driver.communicate(timeout=180)[0]
    driver.stdout.close()
    assert driver.returncode == 2 and "did not take wave 1" in output, output
    assert repo2.git("rev-parse", "main") == other and repo2.manifest("HER-9")["subtasks"][0]["status"] == "built"
    r = repo2.driver("resume", repo2.batch_dir("HER-9"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert check_ancestor(repo2, other, "main") and repo2.has("a.txt") and repo2.tickets() == ["HER-9"]


def test_settle_publishing(td):
    """A kill around the publish: a tip that took the gated commit closes without a second gate; a tip
    that did not re-merges and gates again. The pending record is gone either way."""
    def killed_in_gate(name):
        repo = Repo(td, name, {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]}}, slots=1)
        repo.spec("HER-1")
        repo.git("branch", "release", "main")
        open(os.path.join(repo.root, "hold-gate"), "w").close()
        driver = repo.spawn("queue", "HER-1", "--slots", "1", "--tier", "simple", "--no-sweep", "--integration", "release")
        wait_for(lambda: repo.smokes(), "the merged gate")
        kill_driver(driver)
        os.remove(os.path.join(repo.root, "hold-gate"))
        wait_for(lambda: not repo.held_lock("slot-slot-a"), "the orphan gate")
        head = repo.slot_head()
        repo.set_manifest(lambda m: m["batch"].update(publishing={"sha": head, "subs": {"1": head}}))
        return repo, head

    repo, head = killed_in_gate("settletook")
    repo.git("update-ref", "refs/heads/release", head)
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    assert m["batch"]["publishing"] is None and repo.sub(m, "HER-1")["merged"] == head
    assert len(repo.smokes()) == 1 and repo.tickets() == ["HER-1"], "a published commit is not gated again"

    repo, head = killed_in_gate("settlemissed")
    r = repo.driver("resume", repo.batch_dir())
    assert r.returncode == 0, r.stdout + r.stderr
    m = repo.manifest()
    assert m["batch"]["publishing"] is None and repo.has("a.txt", "release")
    assert len(repo.smokes()) == 2 and repo.tickets() == ["HER-1"], "an unpublished commit is merged and gated again"


def test_driver_commit_vs_human(td):
    """A commit on a merge slot is the driver's own only when it copies a recorded commit or is a wave's
    reconcile commit; a human's commit there, on the merge base or on top of the driver's, is refused."""
    root = os.path.join(td, "owncommit")
    os.makedirs(root)

    def g(*args):
        r = subprocess.run(("git",) + args, cwd=root, capture_output=True, text=True, encoding="utf-8",
                           env=dict(os.environ, GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL="a@a", GIT_COMMITTER_NAME="c", GIT_COMMITTER_EMAIL="c@c"))
        assert r.returncode == 0, (args, r.stderr)
        return r.stdout.strip()

    g("init", "-q", "-b", "main")
    g("commit", "-q", "--allow-empty", "-m", "seed")
    g("checkout", "-q", "-b", "run")
    with open(os.path.join(root, "a.txt"), "w") as f:
        f.write("a")
    g("add", "a.txt")
    g("commit", "-q", "-m", "[X] Add it")
    run = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    g("commit", "-q", "--allow-empty", "-m", "landed meanwhile")
    tip = g("rev-parse", "HEAD")
    g("branch", "slot/x", tip)
    slot = {"branch": "slot/x", "path": os.path.join(root, "absent"), "merge_from": tip}
    # A copy by author, time and message is what a cherry-pick leaves.
    g("checkout", "-q", "-B", "slot/x", tip)
    g("cherry-pick", run)
    copy = g("rev-parse", "HEAD")
    assert batch.unmerged_tip(slot, ["main"], root, {run}) is None, "the driver's own pick"
    assert batch.unmerged_tip(slot, ["main"], root, set()) == copy, "nothing recorded vouches for it"
    g("commit", "-q", "--allow-empty", "-m", "[X] Reconcile wave 2 after its merge")
    assert batch.unmerged_tip(slot, ["main"], root, {run}) is None, "a wave's reconcile commit"
    g("commit", "-q", "--allow-empty", "-m", "a human's work")
    human = g("rev-parse", "HEAD")
    assert batch.unmerged_tip(slot, ["main"], root, {run}) == human, "a human commit on top of the driver's"
    g("checkout", "-q", "-B", "slot/x", tip)
    g("commit", "-q", "--allow-empty", "-m", "another human's work")
    human = g("rev-parse", "HEAD")
    assert batch.unmerged_tip(slot, ["main"], root, {run}) == human, "a human commit on the merge base"


def test_ticket_retry_shares_slot(td):
    """A ticket retry for a merged sub whose slot a later, capped sub holds starts no second job on it
    and moves nothing: the later sub keeps its hold and its diff, also through `--retry`."""
    script = {"HER-1": {"build": [build({"a.txt": "a\n"}, "Add a")]},
              "HER-2": {"build": [{"write": {"half.txt": "half\n"}, "subtype": "error_max_turns"}, {"result": "DONE\nsubject: Half\nA.\n"}]}}
    repo = Repo(td, "ticketshare", script, slots=1)
    td_fwd = repo.td.replace("\\", "/")
    repo.reconfigure(state="echo Open", move_from="^Open$",
                     transition='if ! test -f "%s/tracker-up"; then echo tracker down >&2; exit 1; fi; echo "ticket {id} x" >> "%s"' % (td_fwd, repo.events))
    repo.spec("HER-1")
    repo.spec("HER-2")
    r = repo.driver("queue", "HER-1", "HER-2", "--slots", "1", "--tier", "simple", "--no-sweep")
    m = repo.manifest()
    assert r.returncode == 2 and repo.sub(m, "HER-1")["status"] == "ticket_failed" and repo.sub(m, "HER-2")["status"] == "stopped", r.stdout + r.stderr
    assert m["batch"]["slots"][0]["held"] == 2 and os.path.isfile(os.path.join(repo.slot_paths[0], "half.txt"))
    repo.touch("tracker-up")
    r = repo.driver("resume", repo.batch_dir())
    m = repo.manifest()
    assert r.returncode == 2 and not m["batch"].get("halted"), r.stdout + r.stderr
    assert repo.sub(m, "HER-1")["status"] == "closed" and repo.tickets() == ["HER-1"]
    assert repo.sub(m, "HER-2")["status"] == "stopped" and m["batch"]["slots"][0]["held"] == 2, "the later sub keeps its hold"
    assert os.path.isfile(os.path.join(repo.slot_paths[0], "half.txt")), "and its diff"
    script["HER-2"]["build"].append(build({"half.txt": "whole\n"}, "Finish half"))
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:half.txt") == "whole" and repo.tickets() == ["HER-1", "HER-2"]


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


def main():
    for name in ("decompose.md", "merge.md", "spec-ticket.md"):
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
    tests = [test_locks, test_gate_plan, test_agent_process, test_slot_add, test_two_slot_queue, test_integration_unchecked, test_conflict_parks,
             test_red_merged_gate, test_halt_on_dirty, test_stopped_run, test_fan_epic, test_epic_conflict, test_linear_epic, test_merge_by_path_only, test_epic_drive, test_resume_queue,
             test_resume_mid_gate, test_resume_epic, test_gate_dirt_refused, test_waiting_on_merge, test_side_by_side, test_epic_beside_queue, test_epic_merge_each, test_epic_merge_each_resume, test_epic_dirty_resume, test_epic_gate_dirt, test_gate_litter,
             test_unmerged_tip_refused,
             test_parked_kept, test_agent_commit_not_merged, test_ticket_once, test_ticket_failed, test_orphan_merge_agent, test_agent_moves_head,
             test_unresolved_conflicts, test_empty_pick, test_publish_refused, test_settle_publishing,
             test_driver_commit_vs_human, test_ticket_retry_shares_slot, test_ticket_shell, test_archive_locked, test_dirty_exempt]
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
