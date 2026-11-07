#!/usr/bin/env python3
"""`wf2.py --selftest`, the parallel half: real git worktrees in temp dirs, the real driver as a
process, a fake `claude` and shell gates. Nothing here needs an agent, dotnet or the network."""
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
import wf_verify  # noqa: E402

WF2 = os.path.join(SCRIPTS, "wf2.py")
PROMPTS = os.path.join(os.path.dirname(SCRIPTS), "prompts")

# Keyed by the basename of WF2_RUN and the role; each call takes the next action, the last repeats.
FAKE_CLAUDE = r'''
import json, os, sys, time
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
out = {"session_id": "s-%s-%s-%d" % (run, role, step), "subtype": action.get("subtype", "success"), "num_turns": 1, "total_cost_usd": 0.01}
if "result" in action:
    out["result"] = action["result"]
print(json.dumps(out))
sys.exit(1 if out["subtype"] != "success" else 0)
'''

GATE = r'''#!/bin/sh
common=$(git rev-parse --git-common-dir)
sweep=0; test -s "$common/wf2-locks/sweep.lock" && sweep=1
gate=0; test -s "$common/wf2-locks/gate.lock" && gate=1
branches=$(git for-each-ref --format='%%(objectname)' refs/heads/wt/ | tr '\n' ,)
echo "gate $(git rev-parse HEAD) sweep=$sweep gate=$gate branches=$branches args=$*" >> "%(events)s"
# Holds only a merged gate: the smoke fires there, and it ran just before this.
if grep -q "smoke $(git rev-parse HEAD)" "%(events)s" 2>/dev/null; then
    while test -f "%(root)s/hold-gate"; do sleep 0.05; done
fi
test -f red-a.txt && test -f red-b.txt && { echo "red: the two do not get along"; exit 1; }
exit 0
'''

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
        with open(os.path.join(self.td, "gate.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(GATE % {"events": self.events, "root": self.root})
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
                               "build": 'test -s "$(git rev-parse --git-common-dir)/wf2-locks/build.lock" && echo warm > .claude/wf/warm.txt',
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
        except (OSError, IndexError, StopIteration):
            pass
        assert time.time() - t0 < seconds, "timed out waiting for " + what
        time.sleep(0.05)


def check_ancestor(repo, sha, ref):
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, ref], cwd=repo.root).returncode == 0


def test_locks(td):
    """Across worktrees, a killed holder clears at once, contention over a stale file never doubles."""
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

        # A killed waiter's marker does not read as a queue.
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

        # Many takers of a lock whose file names a dead pid: at most one inside at any time.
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

        # A sweep holds back while a gate is queued, and takes gate.lock for itself.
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
    finally:
        os.chdir(cwd)
    assert core.in_quiet_hours([22, 7], 23) and core.in_quiet_hours([22, 7], 3) and not core.in_quiet_hours([22, 7], 12)
    assert core.in_quiet_hours([1, 5], 2) and not core.in_quiet_hours([1, 5], 5) and not core.in_quiet_hours(None, 3)
    many = core.merged(core.DEFAULTS, {"gate": {"tests": "t {args}"}})
    plan = core.gate_plan(many, ["src/%04d-a-quite-long-file-name-to-pass-the-limit.cs" % i for i in range(600)] + ["tests/a.cs"])
    assert plan[-1][1] == "t --changed tests/a.cs", "an over-long changed list narrows to test sources"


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
    # Seeded files survive a re-run; a database another worktree owns is refused.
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
    sweep = 'test -s "$(git rev-parse --git-common-dir)/wf2-locks/sweep.lock" && echo "sweep $(git rev-parse HEAD)" >> "%s"'
    repo = Repo(td, "queue", script, slots=2, cfg={})
    config = json.load(open(os.path.join(repo.root, ".claude/wf/config.json"), encoding="utf-8"))
    config["wf2"]["gate"]["sweep"] = [sweep % repo.events]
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
    # Two slots appended to the tracked lessons: union, no agent.
    lessons = repo.git("show", "main:" + core.LESSONS)
    assert '"from": "a"' in lessons and '"from": "b"' in lessons, lessons
    assert not os.path.exists(os.path.join(repo.td, "prompts", "merge-HER-2.merge"))
    m = repo.manifest()
    assert m["status"] == "done" and all(s["status"] == "closed" for s in m["subtasks"])
    # Every ticket moved after a merged gate on a tree holding its commit.
    events = repo.event_lines()
    for tid in ("HER-1", "HER-2", "HER-3"):
        sub = repo.sub(m, tid)
        i = next(n for n, ln in enumerate(events) if ln.startswith("ticket %s " % tid))
        tip_then = events[i].split()[2]
        assert check_ancestor(repo, sub["merged"], tip_then), "the ticket moved before its merge"
        assert any(ln == "smoke %s" % sub["merged"] for ln in events[:i]), "no smoke on the merged commit before the ticket"
        assert any(ln.startswith("gate %s " % sub["merged"]) and "gate=1" in ln for ln in events[:i]), "no merged gate under gate.lock"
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
    # Retried: the agent resolves this time, and the commit lands with its own subject.
    script["merge-HER-2"]["merge"] = [{}, {"write": {"shared.txt": "one\nA\nB\nthree\n"}, "result": "DONE\nkept both"}]
    repo.write_script(script)
    r = repo.driver("resume", os.path.relpath(repo.batch_dir(), repo.root).replace("\\", "/"), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]
    assert "HER-2" in repo.tickets() and repo.log().count("[HER-2] Change b") == 1
    assert repo.manifest()["status"] == "done"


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
    # A fix agent that does change the tree: re-gated, published, ticket moves.
    script["merge-HER-2"]["merge"] = [{}, {"delete": ["red-a.txt"], "result": "DONE\nremoved the clash"}]
    repo.write_script(script)
    r = repo.driver("resume", repo.batch_dir(), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo.has("red-b.txt") and not repo.has("red-a.txt") and repo.tickets() == ["HER-1", "HER-2"]
    assert repo.log().count("[HER-2] Add b") == 1, "the fix folds into the run's one commit"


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
    # Dirt during the batch: the transition runs in the slot, and litters it.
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
    # Cleaned up, the same batch continues.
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
    # A plain resume leaves it alone; --retry finishes it and merges.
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
    # Part 5's own gate is the first thing after wave 2: every branch was on the merged commit by then.
    own5 = [ln for ln in gates if ln.startswith("gate " + subs[4]["merged"])][-1]
    assert ("branches=" + ",".join([subs[4]["merged"]] * 3) + ",") in own5, own5
    finals = [ln for ln in gates if "sweep=1" in ln]
    assert len(finals) == 1 and "gate=1" in finals[0] and "--class Cls2" in finals[0] and "--class Cls5" in finals[0], finals
    assert gates[-1] == finals[0], "the final gate is the last gate"
    events = repo.event_lines()
    assert [ln for ln in events if ln.startswith("ticket ")] and events.index(next(ln for ln in events if ln.startswith("ticket "))) > events.index(finals[0]), "the ticket follows the final gate"
    assert repo.tickets() == ["HER-9"]
    # The wave gates saw the wave's files only.
    wave2 = [ln for ln in gates if "gate=1" in ln and subs[4]["merged"] in ln]
    assert wave2 and all("--changed f%d.txt" % n in wave2[0] for n in (2, 3, 4)) and "f1.txt" not in wave2[0], wave2
    brief = repo.prompt("HER-9-s5.build")
    assert "brief.md" in brief
    # The retrieve agent gets the brief verbatim: the notes reached it.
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
    # Retried with a resolving agent: the parked subtask lands, its dependent runs, the ticket moves.
    script["merge-HER-9-s2"] = {"merge": [{}, {"result": "DONE\nkept both", "write": {"shared.txt": "one\nA\nB\nthree\n"}}]}
    repo2.write_script(script)
    r = repo2.driver("resume", repo2.batch_dir("HER-9"), "--retry")
    assert r.returncode == 0, r.stdout + r.stderr
    assert repo2.has("d.txt") and repo2.tickets() == ["HER-9"]
    assert repo2.git("show", "main:shared.txt").splitlines() == ["one", "A", "B", "three"]

    # A graph that cannot run stops before any slot moves.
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
    # HER-1 dies with the driver; HER-2's process outlives it and finishes alone.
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
    # The one-shot rule: a resume over a live driver refuses.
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
    # The gate process outlived the driver and still holds the slot.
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


def main():
    for name in ("decompose.md", "merge.md", "spec-ticket.md"):
        assert os.path.getsize(os.path.join(PROMPTS, name)) <= 3072, name
    assert batch.graph_errors({"subtasks": [{"n": 1, "deps": [1], "spec": "x"}]}, ".") == ["subtask 1 has no spec at x"]
    if os.name == "nt":
        real = wf_verify.shutil.which
        wf_verify.shutil.which = lambda name: r"C:\Windows\system32\bash.exe"
        try:
            assert "system32" not in wf_verify.find_bash().lower(), "the WSL launcher runs no configured command"
        finally:
            wf_verify.shutil.which = real
    tests = [test_locks, test_slot_add, test_two_slot_queue, test_integration_unchecked, test_conflict_parks, test_red_merged_gate, test_halt_on_dirty,
             test_stopped_run, test_fan_epic, test_epic_conflict, test_linear_epic, test_resume_queue, test_resume_mid_gate, test_resume_epic]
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
