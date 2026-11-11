#!/usr/bin/env python3
"""wf2 parallel work: `slot add`, `queue`, `epic` and their resume.

A slot is a git worktree with its own branch, database and port. One scheduler serves both commands:
a queue is a graph without deps merged per run, an epic is a decomposed graph merged per wave. Each
run is a `wf2 run --no-ticket` process in its slot, so the ticket moves here, after the merged gate.

The merged tree is built in a freed slot, on the slot's own branch, and the integration branch only
moves to it once its gate is green and the tree is still what the gate saw: the integration branch
never holds a red tree and other slots never start from one. A driver owns its slots for its whole
life through `own-<slot>` locks; `slot-<slot>` covers each process working in one, and a killed
process's live child keeps that lock taken. A new batch takes slots no driver owns, so batches run
side by side; `merge-<integration>` gives each its turn to merge, gate and publish.

All state is the batch's manifest (`subtasks` plus `batch`), saved on every transition. A run's own
manifest and the slot's HEAD say how far a run got, which is what makes a killed driver recoverable."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import wf2 as core  # noqa: E402
import wf_manifest  # noqa: E402
import wf_verify  # noqa: E402

WF2 = os.path.join(SCRIPTS, "wf2.py")
HIDDEN = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW
RUN_STOPPED = ("capped", "waiting_user", "skipped")
SUMMARY_NOTE_BYTES = 1500


class GitError(Exception):
    pass


class SlotRefused(Exception):
    """A slot the driver must not move or publish from; `why` reads after "slot <name> "."""

    def __init__(self, slot, why):
        super().__init__("%s %s" % (slot["path"], why))
        self.slot, self.why = slot, why


class DirtySlot(SlotRefused):
    def __init__(self, slot, paths):
        super().__init__(slot, "is dirty: %s" % ", ".join(paths[:8]))
        self.paths = paths


class PublishError(Exception):
    pass


def git(cwd, *args, check=True, env=None):
    r = subprocess.run(("git", "-c", "core.quotePath=false") + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, **HIDDEN)
    if check and r.returncode != 0:
        raise GitError("git %s in %s: %s" % (" ".join(args[:3]), cwd, (r.stderr or r.stdout).strip()[-400:]))
    return r


def out(cwd, *args):
    return git(cwd, *args).stdout.strip()


def out_env(cwd, env, *args):
    return git(cwd, *args, env=env).stdout.strip()


def commit_env():
    return dict(os.environ, WF_AUTO_COMMIT="1")


def child_env():
    return dict(os.environ, PYTHONIOENCODING="utf-8")


def same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def fwd(path):
    return path.replace("\\", "/")


DIRTY_EXEMPT = []


def exempt_dirt(cfg):
    """Compile `gate.dirty_exempt`: globs of paths a slot may carry dirty, for a gate that writes files
    the project cannot ignore."""
    DIRTY_EXEMPT[:] = [core.kb_retrieve.glob_to_re(g) for g in cfg["gate"].get("dirty_exempt") or []]


def dirty_paths(path):
    """The queue's halt rule: anything git reports dirties a slot, run bookkeeping and the configured
    exempt globs excepted. A dirty tree would otherwise ride into the next ticket's gate and commit."""
    lines = git(path, "status", "--porcelain", "-uall").stdout.splitlines()
    return [p for p in core.wf_tree.paths_of(lines)
            if not p.startswith(".claude/wf/") and not any(rx.search(p) for rx in DIRTY_EXEMPT)]


def section_items(text, name, heading="## %s"):
    """The `- ` lines under the line that is `heading % name`, up to the next line that is not one."""
    items, inside = [], False
    for ln in (text or "").splitlines():
        if ln.strip() == heading % name:
            inside = True
        elif inside and ln.startswith("- "):
            items.append(ln.rstrip())
        elif inside and ln.strip():
            break
    return items


def worktrees(root):
    """[(path, branch or None)] of every worktree of the repo."""
    items, path = [], None
    for ln in git(root, "worktree", "list", "--porcelain").stdout.splitlines():
        if ln.startswith("worktree "):
            path = ln[9:]
            items.append([path, None])
        elif ln.startswith("branch refs/heads/") and items:
            items[-1][1] = ln[18:]
    return [tuple(i) for i in items]


def slot_name(path):
    return re.sub(r"[^A-Za-z0-9_-]", "_", os.path.basename(os.path.normpath(path)))


def slot_from_def(d, root):
    path = os.path.abspath(os.path.join(root, d["path"]))
    name = slot_name(path)
    return {"name": name, "path": fwd(path), "branch": d.get("branch") or "slot/" + name,
            "gate_wait_s": 0.0, "held": None}


def slot_lock(slot):
    return "slot-" + slot["name"]


def owner_locks(slots):
    return ["own-" + s["name"] for s in slots]


def merge_lock(integration):
    return "merge-" + re.sub(r"[^A-Za-z0-9_-]", "_", integration)


def contained(root, sha, ref):
    return git(root, "merge-base", "--is-ancestor", sha, ref, check=False).returncode == 0


RECONCILE = re.compile(r"Reconcile wave \d+ after its merge$")


def authored(root, sha):
    """Who wrote a commit, when, and what it says: what a cherry-pick of it carries over."""
    return git(root, "log", "-1", "--format=%an%x00%ae%x00%at%x00%B", sha, check=False).stdout


def made_by_driver(root, since, tip, keep):
    """Whether every commit on `tip` above `since` is one the driver made merging: a copy of a commit
    the batch recorded (same author, time and message), or a wave's reconcile commit. A commit a human
    made there is neither."""
    shas = git(root, "rev-list", since + ".." + tip, check=False).stdout.split()
    if not shas:
        return False
    known = {authored(root, k) for k in keep}
    for sha in shas:
        subject = git(root, "log", "-1", "--format=%s", sha).stdout.strip()
        if sha not in keep and authored(root, sha) not in known and not RECONCILE.search(subject):
            return False
    return True


def unmerged_tip(slot, refs, root, keep=()):
    """A commit a move of this slot would leave on no branch: its branch tip or detached HEAD, when
    none of `refs` contains it. `keep` and what a merge built on `merge_from` from `keep` are the
    driver's own."""
    tips = []
    r = git(root, "rev-parse", "--verify", "-q", "refs/heads/" + slot["branch"], check=False)
    if r.returncode == 0:
        tips.append(r.stdout.strip())
    if os.path.isdir(slot["path"]) and git(slot["path"], "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
        tips.append(out(slot["path"], "rev-parse", "HEAD"))
    since = slot.get("merge_from")
    for tip in tips:
        if tip in keep or any(contained(root, tip, ref) for ref in refs):
            continue
        if since and contained(root, since, tip) and made_by_driver(root, since, tip, keep):
            continue
        return tip
    return None


def free_branch(root, base, sha):
    """Create a branch at `sha` named `base`, or `base-2`, `base-3`...; never moves an existing one.
    A branch already at `sha` serves as it is."""
    n, name = 1, base
    while True:
        r = git(root, "rev-parse", "--verify", "-q", "refs/heads/" + name, check=False)
        if r.returncode != 0:
            git(root, "branch", name, sha)
            return name
        if r.stdout.strip() == sha:
            return name
        n += 1
        name = "%s-%d" % (base, n)


def file_digest(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def reached_green(m):
    """Whether a run's manifest says it closed after a green gate."""
    gates = [p for p in m.get("phases", []) if p.get("phase") == "gate"]
    return m.get("status") == "done" and bool(gates) and gates[-1].get("status") == "pass"


def move_slot(slot, sha):
    """Move a clean slot's branch to `sha`. `git branch -f` refuses a branch a worktree has checked
    out; `checkout -B` is the same move for the worktree that holds it. After a cherry-pick the slot's
    commit is no ancestor of `sha`, so a fast-forward could not do it either."""
    dirt = dirty_paths(slot["path"])
    if dirt:
        raise DirtySlot(slot, dirt)
    git(slot["path"], "checkout", "-q", "-B", slot["branch"], sha)


def reset_slot(slot):
    """Throw away a merge's state and every uncommitted file in the slot. For what a merge agent left
    only: dirt nobody can account for is refused, never wiped."""
    git(slot["path"], "cherry-pick", "--abort", check=False)
    git(slot["path"], "reset", "-q", "--hard")
    git(slot["path"], "clean", "-fdq", "-e", ".claude/wf/")


def conflicted(path):
    return git(path, "diff", "--name-only", "--diff-filter=U").stdout.split("\n")[:-1]


def graph_errors(graph, run_dir):
    """Why this graph.json cannot run, or an empty list."""
    subs = graph.get("subtasks") if isinstance(graph, dict) else None
    if not subs or not isinstance(subs, list):
        return ["no subtasks"]
    errors = []
    ns = [s.get("n") for s in subs]
    if not all(isinstance(n, int) for n in ns) or len(set(ns)) != len(ns):
        return ["subtask numbers must be unique integers"]
    for s in subs:
        missing = [d for d in s.get("deps", []) if d not in ns]
        if missing:
            errors.append("subtask %d depends on missing %s" % (s["n"], missing))
        if not os.path.isfile(os.path.join(run_dir, s.get("spec") or "-")):
            errors.append("subtask %d has no spec at %s" % (s["n"], s.get("spec")))
        if s.get("tier", "task") not in ("simple", "task", "large"):
            errors.append("subtask %d has tier %s" % (s["n"], s.get("tier")))
    if errors:
        return errors
    done, left = set(), {s["n"]: set(s.get("deps", [])) for s in subs}
    while left:
        free = [n for n, deps in left.items() if deps <= done]
        if not free:
            return ["a dependency cycle among %s" % sorted(left)]
        done.update(free)
        for n in free:
            del left[n]
    return []


class Batch:
    def __init__(self, cfg, run_dir, m, root, retry=False):
        self.cfg, self.run_dir, self.m, self.root, self.retry = cfg, fwd(run_dir), m, root, retry
        self.b = m["batch"]
        self.mu = threading.RLock()
        self.merge_mu = threading.Lock()
        self.wake = threading.Event()
        self.busy = {}
        self.active = set()

    # ------------------------------------------------------------ bookkeeping
    @property
    def subs(self):
        return self.m["subtasks"]

    def save(self):
        with self.mu:
            wf_manifest.save(self.run_dir, self.m)

    def set(self, sub, **kw):
        with self.mu:
            sub.update(kw)
            self.save()

    def say(self, line):
        with self.mu:
            print("wf2 %s: %s" % (self.b["kind"], line), flush=True)

    def halt(self, why):
        with self.mu:
            self.say("halted: %s" % why)
            if not self.b.get("halted"):
                self.b["halted"] = why
            self.save()

    def label(self, sub):
        return sub.get("id") or sub.get("token") or "subtask %d" % sub["n"]

    def tip(self):
        return out(self.root, "rev-parse", "refs/heads/" + self.b["integration"])

    def slot_named(self, name):
        return next(s for s in self.b["slots"] if s["name"] == name)

    def free_slots(self):
        return [s for s in self.b["slots"] if s["name"] not in self.busy and not s.get("held")]

    def hold(self, slot, sub):
        with self.mu:
            slot["held"] = sub["n"]
            self.save()

    def phase(self, phase, status, started, **kw):
        with self.mu:
            attempt = sum(1 for p in self.m["phases"] if p["phase"] == phase) + 1
            self.m["phases"].append(dict({"phase": phase, "attempt": attempt, "status": status, "agent_tokens": None,
                                          "artifact": None, "started": started, "ended": wf_manifest.now()}, **kw))
            self.save()

    # ------------------------------------------------------------ one run
    def ensure_spec(self, sub):
        """A queue token is a spec path, or a ticket whose spec is at `queue.spec_path`; a ticket with
        no spec yet gets one from a spec agent."""
        if sub.get("spec"):
            return True
        token = sub["token"]
        path = token if os.path.isfile(os.path.join(self.root, token)) else self.cfg["queue"]["spec_path"].format(id=token)
        path = os.path.abspath(os.path.join(self.root, path))
        if not os.path.isfile(path):
            adir = os.path.join(self.run_dir, "spec-" + re.sub(r"[^\w-]", "_", token))
            os.makedirs(adir, exist_ok=True)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            prompt = core.prompt_text("spec-ticket.md", ticket=token, path=fwd(path),
                                      source=self.cfg.get("spec_source") or "(none: use the project's tracker)")
            res = core.run_agent(self.cfg, adir, "spec", prompt, cwd=self.root)
            if not os.path.isfile(path):
                self.set(sub, status="stopped", stop="no spec for %s: %s" % (token, (res["result"] or res["stderr"])[:300]))
                return False
        with open(path, encoding="utf-8") as f:
            text = f.read()
        slug = wf_manifest.slug_from_spec(text)
        if any(s is not sub and s.get("id") == slug for s in self.subs):
            slug = "%s-%d" % (slug, sub["n"])
        title = next((ln.strip().lstrip("#").strip() for ln in text.splitlines() if ln.strip()), slug)
        self.set(sub, spec=fwd(path), id=slug, run_dir=".claude/wf/runs/" + slug, title=title,
                 ids=core.spec_facts(text, path)["ids"])
        return True

    def write_notes(self, slot, sub):
        """Slot rules and what the prerequisites actually shipped, for the run's brief."""
        parts = ["## Parallel slot", "",
                 "You work in `%s` on branch `%s`; other agents work in other worktrees at the same time, and "
                 "the driver merges your commit afterwards. Never switch, rebase, reset, merge or push this "
                 "branch, and never touch another worktree." % (slot["path"], slot["branch"]), ""]
        if self.drives_at_end():
            parts += ["## Browser drive", "",
                      "Run no browser drive in this subtask unless the brief marks `drive:`. One drive runs on the "
                      "merged tree when the epic ends, from the `manual:` lines the subtasks return. Write each UI "
                      "behaviour no test can decide there, as a check a screenshot or a driven step can settle: name "
                      "the screen, the record and what must show.", ""]
        deps = [s for s in self.subs if s["n"] in sub.get("deps", [])]
        lines = []
        for dep in deps:
            r = git(self.root, "show", "%s:%s/summary.md" % (self.b["integration"], dep.get("record")), check=False)
            text = r.stdout if r.returncode == 0 else "(no summary was recorded)"
            lines += ["### %d: %s" % (dep["n"], dep.get("title")), "", text.strip()[:SUMMARY_NOTE_BYTES], ""]
        if lines:
            parts += ["## Upstream delivery notes", "",
                      "What the subtasks this one depends on actually shipped. Where a note contradicts this "
                      "spec's prerequisite text, the note is right; confirm against the code.", ""] + lines
        path = os.path.join(self.run_dir, "notes-%s.txt" % sub["id"])
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        return fwd(path)

    def run_child(self, slot, sub, resume):
        if resume:
            argv = [sys.executable, WF2, "resume", sub["run_dir"], "--hold", slot_lock(slot)]
        else:
            argv = [sys.executable, WF2, "run", sub["spec"], "--no-ticket", "--run-id", sub["id"],
                    "--notes", self.write_notes(slot, sub), "--hold", slot_lock(slot)]
            opts = self.b["options"]
            tier = sub.get("tier") or opts.get("tier")
            if tier:
                argv += ["--tier", tier]
            if opts.get("no_review"):
                argv.append("--no-review")
            if self.b.get("prefix"):
                argv += ["--prefix", self.b["prefix"]]
        log = os.path.join(self.run_dir, "slot-%s.log" % sub["id"])
        with open(log, "a", encoding="utf-8") as f:
            p = subprocess.Popen(argv, cwd=slot["path"], stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 env=child_env(), **HIDDEN)
        self.set(sub, pid=p.pid)
        self.say("%s running in %s" % (self.label(sub), slot["name"]))
        p.wait()

    def classify(self, slot, sub):
        """(kind, detail) of the slot's run: `built` with its commit, `dirty`, `foreign`, a manifest
        status, or `absent` when it left no resumable state. A commit is `built` only when the run's
        own manifest says it reached its green end; an agent's commit never is."""
        path = slot["path"]
        head = out(path, "rev-parse", "HEAD")
        base = sub.get("base")
        if base and head != base:
            on_top = git(path, "merge-base", "--is-ancestor", base, head, check=False).returncode == 0
            if not on_top or out(path, "rev-list", "--count", "%s..%s" % (base, head)) != "1":
                return "foreign", "the slot's HEAD is not one commit on top of %s" % base[:8]
            if not self.closed_record(slot, sub, head):
                return "foreign", "HEAD %s is a commit the run did not close at a green gate" % head[:8]
            dirt = dirty_paths(path)
            return ("dirty", ", ".join(dirt[:8])) if dirt else ("built", head)
        rd = os.path.join(path, sub.get("run_dir") or "-")
        if not os.path.exists(os.path.join(rd, "state.json")):
            return "absent", None
        return wf_manifest.load(rd)["status"], None

    def stop_reason(self, sub):
        try:
            with open(os.path.join(self.run_dir, "slot-%s.log" % sub["id"]), encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return "no log"
        hit = [ln for ln in lines if ln.startswith(("Stopped:", "Outcome: not run"))]
        return (hit[-1] if hit else " ".join(lines[-2:]))[:400]

    def closed_record(self, slot, sub, commit):
        """Where this run's record is, when its manifest says it reached its green end; else None."""
        names = git(slot["path"], "show", "--name-only", "--format=", commit).stdout.splitlines()
        for name in names:
            if name.endswith("/" + wf_manifest.MANIFEST):
                with contextlib.suppress(ValueError):
                    m = json.loads(git(slot["path"], "show", "%s:%s" % (commit, name)).stdout)
                    if m.get("id") == sub["id"] and reached_green(m):
                        return os.path.dirname(name)
        with contextlib.suppress(OSError, ValueError):
            if reached_green(wf_manifest.load(os.path.join(slot["path"], sub["run_dir"]))):
                return sub["run_dir"]
        return None

    def collect_lessons(self, slot):
        """A project that tracks lessons gets them through the commit; otherwise they would strand in the slot."""
        src = os.path.join(slot["path"], core.LESSONS)
        if same_path(slot["path"], self.root) or not os.path.exists(src):
            return
        if git(slot["path"], "ls-files", "--error-unmatch", core.LESSONS, check=False).returncode == 0:
            return
        with self.mu:
            with open(src, encoding="utf-8") as f, open(os.path.join(self.root, core.LESSONS), "a", encoding="utf-8") as to:
                to.write(f.read())
            os.remove(src)

    def count_run_gate_wait(self, slot, sub):
        """The run's own gates queued for gate.lock too; that wait is on its manifest."""
        with contextlib.suppress(OSError, ValueError, KeyError):
            phases = wf_manifest.load(os.path.join(slot["path"], sub["record"]))["phases"]
            waited = sum(p.get("queue_wait_s") or 0 for p in phases if p["phase"] == "gate")
            with self.mu:
                slot["run_gate_wait_s"] = round(slot.get("run_gate_wait_s", 0) + waited, 1)
                self.save()

    def after_run(self, slot, sub):
        """Record how the slot's run ended. True when its commit is ready to merge."""
        kind, detail = self.classify(slot, sub)
        if kind == "built":
            with self.mu:
                if slot.get("held") == sub["n"]:
                    slot["held"] = None
                self.set(sub, status="built", commit=detail, record=self.closed_record(slot, sub, detail), stop=None)
            self.collect_lessons(slot)
            self.count_run_gate_wait(slot, sub)
            self.say("%s built %s" % (self.label(sub), detail[:8]))
            return True
        if kind in ("dirty", "foreign"):
            why = "%s: the run ended with an unexplained tree (%s)" % (self.label(sub), detail)
            self.set(sub, status="stopped", stop=why)
            self.hold(slot, sub)
            self.halt(why)
            return False
        status = kind if kind in RUN_STOPPED else "crashed"
        self.set(sub, status="stopped", run_status=status, stop=self.stop_reason(sub))
        if dirty_paths(slot["path"]) or kind != "absent":
            self.hold(slot, sub)
        self.say("%s stopped (%s): %s" % (self.label(sub), status, sub["stop"]))
        return False

    def start_run(self, slot, sub):
        if not self.ensure_spec(sub):
            return False
        # A base left from an earlier try would read another ticket's commit as this run's after a kill.
        self.set(sub, base=None)
        try:
            tip = self.tip()
            self.move(slot, tip)
        except SlotRefused as e:
            self.set(sub, status="pending", slot=None)
            self.halt("slot %s %s; %s did not start" % (slot["name"], e.why, self.label(sub)))
            return False
        self.set(sub, status="running", base=tip)
        self.run_child(slot, sub, resume=False)
        return self.after_run(slot, sub)

    def wait_slot(self, slot, sub):
        """Wait out a process of a dead driver that still works in the slot."""
        if core.held(slot_lock(slot)):
            self.say("%s waits for pid %s still working in %s" % (self.label(sub), ", ".join(map(str, core.lock_pids(slot_lock(slot)))), slot["name"]))
        with core.lock(slot_lock(slot)):
            pass

    def recover_sub(self, slot, sub):
        """What a dead driver left. Waits out a run or a gate that outlived it, then picks up from the
        slot's HEAD and the run's manifest. True when the commit is ready to merge."""
        self.wait_slot(slot, sub)
        with core.lock(slot_lock(slot)):
            status = sub["status"]
            if status in ("merging", "fixing"):
                self.scrub(slot)
                self.release(slot, sub)
                # A merge agent the driver died under left nothing usable: it still gets its one try.
                self.set(sub, status="built", fix_used=sub.get("fix_used") and status != "fixing")
                return True
        kind, _ = self.classify(slot, sub)
        if kind in ("built", "dirty", "foreign"):
            return self.after_run(slot, sub)
        if not self.retry:
            if status == "stopped":
                return False
            if kind in RUN_STOPPED:
                return self.after_run(slot, sub)
        if kind == "absent":
            if dirty_paths(slot["path"]):
                return self.after_run(slot, sub)
            self.release(slot, sub)
            self.set(sub, status="running", stop=None)
            return self.start_run(slot, sub)
        with self.mu:
            slot["held"] = None
        self.set(sub, status="running", stop=None)
        self.run_child(slot, sub, resume=True)
        return self.after_run(slot, sub)

    def job(self, slot, sub, mode, key):
        try:
            if mode == "start":
                ready = self.start_run(slot, sub)
            elif mode == "recover":
                ready = self.recover_sub(slot, sub)
            elif mode == "ticket":
                owned = key == slot["name"]
                if owned:
                    self.wait_slot(slot, sub)
                self.release(slot, sub)
                self.close_sub(slot, sub, retry=owned)
                ready = False
            else:
                ready = True
            if ready and self.b["kind"] == "queue":
                self.integrate(slot, sub)
        except SlotRefused as e:
            # A sub still `built` never touched the slot, and a ticket retry holds nothing of it:
            # preflight refuses the slot on its own again.
            if sub["status"] != "built" and mode != "ticket":
                self.hold(slot, sub)
            self.halt("slot %s %s (during %s)" % (slot["name"], e.why, self.label(sub)))
        except PublishError as e:
            self.set(sub, status="built")
            self.halt("the integration branch did not take %s: %s" % (self.label(sub), e))
            with contextlib.suppress(GitError, SlotRefused):
                self.move(slot, self.tip())
        except Exception:
            with open(os.path.join(self.run_dir, "driver-error.log"), "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
            self.hold(slot, sub)
            self.halt("driver error on %s: %s" % (self.label(sub), traceback.format_exc(limit=1).strip()[-300:]))
        finally:
            with self.mu:
                self.busy.pop(key, None)
                self.active.discard(sub["n"])
            self.wake.set()

    def start(self, slot, sub, mode):
        """A job for `sub` in `slot`. `busy` keys the slot, except for a ticket retry on a slot another
        sub holds or recovers in: it works from the record already in that slot's tree and takes no
        claim, so two jobs never run a slot."""
        with self.mu:
            key = slot["name"]
            if mode == "ticket" and (key in self.busy or slot.get("held") not in (None, sub["n"]) or self.recovering_in(slot, sub)):
                key = "ticket-%d" % sub["n"]
            self.busy[key] = sub["n"]
            self.active.add(sub["n"])
            if mode == "start":
                self.set(sub, status="running", slot=slot["name"])
            t = threading.Thread(target=self.job, args=(slot, sub, mode, key), daemon=True)
            t.start()

    def recovering_in(self, slot, sub):
        """Whether another sub recovers through this slot with an agent, a merge or a hold."""
        return any(o is not sub and o.get("slot") == slot["name"] and self.recovers_in_slot(o) and not self.ticket_only(o) for o in self.subs)

    def has_record(self, slot, sub):
        return os.path.isdir(os.path.join(slot["path"], sub.get("record") or "-"))

    def ticket_only(self, sub):
        return self.b["kind"] == "queue" and sub["status"] in ("merged", "ticket_failed")

    # ------------------------------------------------------------ the slot's branch
    def known_commits(self):
        return {s[k] for s in self.subs for k in ("commit", "merged") if s.get(k)} | {c for s in self.subs for c in s.get("past", [])}

    def move(self, slot, sha):
        """`move_slot`, refused when the branch holds a commit that would end up on no branch."""
        tip = unmerged_tip(slot, [self.b["integration"], sha], self.root, self.known_commits())
        if tip:
            raise SlotRefused(slot, "holds %s on %s, which is not on %s" % (tip[:8], slot["branch"], self.b["integration"]))
        move_slot(slot, sha)
        slot["merge_from"] = None

    def take(self, slot, sha, base=None):
        """Move the slot to start a merge. What the merge then commits on it is the driver's own."""
        self.move(slot, sha)
        with self.mu:
            slot["merge_from"] = base or sha
            self.save()

    def place(self, slot):
        return (git(slot["path"], "symbolic-ref", "-q", "HEAD", check=False).stdout.strip(), out(slot["path"], "rev-parse", "HEAD"))

    def rescue(self, slot):
        """Keep the slot's tree as a commit on a rescue ref before a merge agent's leftovers go."""
        path = slot["path"]
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(td, "index"))
            git(path, "read-tree", "HEAD", env=env)
            git(path, "add", "-A", "--", ".", ":(exclude).claude/wf", env=env)
            tree = out_env(path, env, "write-tree")
        sha = out(path, "commit-tree", tree, "-p", "HEAD", "-m", "What a merge agent left in %s" % slot["name"])
        ref = "refs/wf2/rescue/%s-%s" % (slot["name"], sha[:12])
        git(path, "update-ref", ref, sha)
        self.say("what the merge agent left in %s is kept at %s" % (slot["name"], ref))

    def wipe(self, slot, force=False):
        if force or dirty_paths(slot["path"]):
            self.rescue(slot)
        reset_slot(slot)

    def agent_done(self, slot):
        with self.mu:
            slot["merge_agent"] = None
            self.save()

    def after_agent(self, slot):
        """A merge agent's leftovers, when the driver did not commit them, go; nothing else does."""
        if slot.get("merge_agent") is not None:
            self.wipe(slot)
            self.agent_done(slot)

    def scrub(self, slot):
        """Undo what a dead driver's merge left. The slot was clean when the driver took it: only a
        cherry-pick and a merge agent can account for what is in it now; the rest is refused."""
        if slot.get("merge_agent") is not None:
            self.after_agent(slot)
            return
        git(slot["path"], "cherry-pick", "--abort", check=False)
        dirt = dirty_paths(slot["path"])
        if dirt:
            raise DirtySlot(slot, dirt)

    def release(self, slot, sub):
        with self.mu:
            if slot.get("held") == sub["n"]:
                slot["held"] = None
                self.save()

    def assert_gated(self, slot, head):
        """Refuse a tree that is not what the gate saw: dirt during a gate means the gated tree differs
        from `head`, the one that would be published."""
        dirt = dirty_paths(slot["path"])
        if dirt:
            raise DirtySlot(slot, dirt)
        now = out(slot["path"], "rev-parse", "HEAD")
        if now != head:
            raise SlotRefused(slot, "moved from %s to %s during its gate" % (head[:8], now[:8]))

    # ------------------------------------------------------------ merging
    def pick(self, slot, commit):
        """Apply `commit` on the slot's HEAD, fast-forward when it sits right on it. Returns the files
        left in conflict; paths configured for union are resolved here. An empty result is no conflict."""
        path = slot["path"]
        if out(path, "rev-parse", commit + "^") == out(path, "rev-parse", "HEAD"):
            git(path, "merge", "-q", "--ff-only", commit)
            return []
        r = git(path, "cherry-pick", commit, check=False, env=commit_env())
        if r.returncode == 0:
            return []
        files = conflicted(path)
        if not files:
            if git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
                raise GitError("cherry-pick %s: %s" % (commit[:8], (r.stderr or r.stdout)[-300:]))
            git(path, "cherry-pick", "--skip")
            return []
        rest = [f for f in files if f not in self.cfg["merge"]["union"]]
        for f in files:
            if f not in rest:
                ours = git(path, "show", ":2:" + f, check=False).stdout.splitlines()
                theirs = git(path, "show", ":3:" + f, check=False).stdout.splitlines()
                with open(os.path.join(path, f), "w", encoding="utf-8", newline="") as to:
                    to.write("".join(ln + "\n" for ln in ours + [t for t in theirs if t not in ours]))
                git(path, "add", "--", f)
        if not rest:
            git(path, "commit", "-q", "-C", commit, env=commit_env())
        return rest

    def changed_between(self, slot, a, b):
        names = git(slot["path"], "diff", "--name-only", a, b).stdout.splitlines()
        arch = (self.cfg["archive_dir"] or "\0").rstrip("/") + "/"
        return [n for n in names if not n.startswith(arch)]

    def gate(self, slot, changed, classes=(), final=False):
        """`wf2 gate` on the slot's tree. A merged gate fires every by_path rule (the smoke) unless
        gate.merge_all_paths is off, which leaves the rules its changed paths match; the final gate fires
        none. The process takes gate.lock itself: its wait lands on the slot and the phase record."""
        with self.mu:
            k = sum(1 for p in self.m["phases"] if p["phase"] in ("merge-gate", "final-gate")) + 1
        listing = os.path.join(self.run_dir, "gate-%d-changed.txt" % k)
        with open(listing, "w", encoding="utf-8") as f:
            f.write("\n".join(changed))
        argv = [sys.executable, WF2, "gate", "--changed-from", listing, "--hold", slot_lock(slot)]
        if final:
            argv.append("--final")
        elif self.cfg["gate"]["merge_all_paths"]:
            argv.append("--all-paths")
        for c in classes:
            argv += ["--class", c]
        started = wf_manifest.now()
        r = subprocess.run(argv, cwd=slot["path"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=child_env(), **HIDDEN)
        try:
            res = json.loads(r.stdout)
        except ValueError:
            res = {"pass": False, "failed": "gate process", "reason": (r.stderr or r.stdout)[-400:], "queue_wait_s": 0, "wall_s": 0}
        log = os.path.join(self.run_dir, "gate-%d.log" % k)
        if res.get("log") and os.path.exists(os.path.join(slot["path"], res["log"])):
            shutil.copyfile(os.path.join(slot["path"], res["log"]), log)
            res["log"] = fwd(log)
        with self.mu:
            slot["gate_wait_s"] = round(slot["gate_wait_s"] + (res.get("queue_wait_s") or 0), 1)
        self.phase("final-gate" if final else "merge-gate", "pass" if res.get("pass") else "fail", started, slot=slot["name"],
                   head=out(slot["path"], "rev-parse", "HEAD"), queue_wait_s=res.get("queue_wait_s"), wall_s=res.get("wall_s"),
                   failed=res.get("failed"))
        return res

    @contextlib.contextmanager
    def merge_turn(self, slot):
        """One driver at a time merges onto the integration branch, from reading its tip to moving it:
        another batch's publish in between would leave this one's gated tree on a tip that is gone.
        The wait counts as the slot's gate wait."""
        with core.lock(merge_lock(self.b["integration"])) as waited:
            with self.mu:
                slot["gate_wait_s"] = round(slot["gate_wait_s"] + waited, 1)
            yield

    def publish(self, new, expect, picked):
        """Move the integration branch to a gated tree. The pending record lets resume tell whether a
        driver killed around this point got it through."""
        with self.mu:
            self.b["publishing"] = {"sha": new, "subs": {str(s["n"]): sha for s, sha in picked}}
            self.save()
        co = next((p for p, br in worktrees(self.root) if br == self.b["integration"]), None)
        if co:
            r = git(co, "merge", "-q", "--ff-only", new, check=False)
        else:
            r = git(self.root, "update-ref", "refs/heads/" + self.b["integration"], new, expect, check=False)
        with self.mu:
            self.b["publishing"] = None
            if r.returncode == 0:
                for s, sha in picked:
                    s.update(status="merged", merged=sha)
            self.save()
        if r.returncode != 0:
            raise PublishError((r.stderr or r.stdout).strip()[-300:])

    def settle_publishing(self):
        pub = self.b.get("publishing")
        if pub:
            if git(self.root, "merge-base", "--is-ancestor", pub["sha"], self.tip(), check=False).returncode == 0:
                for s in self.subs:
                    if str(s["n"]) in pub["subs"]:
                        s.update(status="merged", merged=pub["subs"][str(s["n"])])
            self.b["publishing"] = None
            self.save()

    def park(self, sub, why):
        branch = free_branch(self.root, "parked/" + self.label(sub), sub["commit"])
        self.set(sub, status="parked", parked=branch, parked_at=sub["commit"], stop=why)
        self.say("%s parked on %s: %s" % (self.label(sub), branch, why))

    def adopt_parked(self, sub):
        """A parked branch that moved holds a human's fix: its tree, against where it left the
        integration branch, replaces the run's commit under the run's own message."""
        r = git(self.root, "rev-parse", "--verify", "-q", "refs/heads/%s" % sub.get("parked"), check=False)
        tip = r.stdout.strip()
        if r.returncode != 0 or tip == sub.get("parked_at"):
            return
        base = out(self.root, "merge-base", tip, self.b["integration"])
        message = git(self.root, "log", "-1", "--format=%B", sub["commit"]).stdout.strip()
        commit = out(self.root, "commit-tree", tip + "^{tree}", "-p", base, "-m", message)
        self.say("%s takes the fix on %s" % (self.label(sub), sub["parked"]))
        self.set(sub, commit=commit, parked_at=tip, past=sub.get("past", []) + [sub["commit"]])

    def merge_agent(self, slot, sub, situation, landed="HEAD"):
        """One merge agent in the slot, with the two diffs; `landed` is the tip of what else landed.
        True when it returned DONE and left HEAD where it was; the caller commits what it left."""
        adir = os.path.join(self.run_dir, "merge-" + sub["id"])
        os.makedirs(adir, exist_ok=True)
        exclude = [":(exclude)%s" % self.cfg["archive_dir"]] if self.cfg["archive_dir"] else []
        run_diff = os.path.join(adir, "run.diff")
        other_diff = os.path.join(adir, "integration.diff")
        with open(run_diff, "w", encoding="utf-8") as f:
            f.write(git(slot["path"], "show", sub["commit"], "--", ".", *exclude).stdout)
        with open(other_diff, "w", encoding="utf-8") as f:
            f.write(git(slot["path"], "diff", sub["base"], landed, "--", ".", *exclude).stdout)
        prompt = core.prompt_text("merge.md", situation=situation, run_diff=fwd(run_diff), other_diff=fwd(other_diff),
                                  record=sub.get("record"), test=core.test_command())
        started = wf_manifest.now()
        before = self.place(slot)
        with self.mu:
            slot["merge_agent"] = sub["n"]
            self.save()
        with core.lock(slot_lock(slot)):
            res = core.run_agent(self.cfg, adir, "merge", prompt, cap=self.cfg["caps"]["merge"], cwd=slot["path"])
        ret = core.parse_return(res["result"])
        ok = ret["status"] == "DONE" and not res["capped"]
        if self.place(slot) != before:
            ok = False
            ret["question"] = "it moved HEAD off %s" % before[1][:8]
            self.wipe(slot, force=True)
            git(slot["path"], "checkout", "-q", "-B", slot["branch"], before[1])
        self.phase("merge-agent", "pass" if ok else "fail", started, slot=slot["name"], subtask=sub["n"],
                   sessions=[{k: res.get(k) for k in ("role", "session_id", "subtype", "rounds", "peak_ctx", "cost_usd", "wall_s", "capped")}])
        with self.mu:
            sub["agent"] = ret["question"] or " ".join(ret["summary"])[:300] or res["stderr"][:200]
            self.save()
        return ok

    def stage_all(self, slot):
        git(slot["path"], "add", "-A", "--", ".", ":(exclude).claude/wf")

    def resolve(self, slot, sub, situation, onto, files):
        """One merge agent on a stopped cherry-pick. A conflicted path it neither staged nor changed is
        not resolved, whatever it returned: modify/delete and binary conflicts carry no markers."""
        path = slot["path"]
        stopped = {f: file_digest(os.path.join(path, f)) for f in files}
        if not self.merge_agent(slot, sub, situation):
            return False
        left = conflicted(path)
        if any(f in left and file_digest(os.path.join(path, f)) == stopped[f] for f in files):
            self.set(sub, agent="it left the conflict as it stopped")
            return False
        return self.finish_conflict(slot, sub, onto, files)

    def finish_conflict(self, slot, sub, onto, files):
        """Commit a merge agent's resolution as `sub`'s commit on `onto`. False when it left a conflict."""
        path = slot["path"]
        self.stage_all(slot)
        if conflicted(path):
            return False
        pattern = "^(<<<<<<<|>>>>>>>) "
        if git(path, "grep", "-q", "--cached", "-E", pattern, "--", *files, check=False).returncode == 0:
            return False
        git(path, "reset", "-q", "--soft", onto)
        if git(path, "commit", "-q", "-C", sub["commit"], check=False, env=commit_env()).returncode != 0:
            return False
        return True

    def gate_fix_unchanged(self, slot, head):
        self.stage_all(slot)
        return out(slot["path"], "write-tree") == out(slot["path"], "rev-parse", head + "^{tree}")

    # ------------------------------------------------------------ the queue
    def merge_and_gate(self, slot, sub):
        """Merge `sub` on the integration tip in its slot, gate it, publish. Runs serially: the gated
        tree must be the one published. `merging` is set only after the slot took the move, so it
        always means the slot was clean when this merge began. Returns (kind, detail): merged,
        conflict or red."""
        tip = self.tip()
        commit = sub["commit"]
        files = []
        on_tip = out(slot["path"], "rev-parse", commit + "^") == tip
        self.take(slot, commit if on_tip else tip, tip)
        self.set(sub, status="merging", slot=slot["name"])
        if not on_tip:
            files = self.pick(slot, commit)
        if files:
            git(slot["path"], "cherry-pick", "--abort", check=False)
            return "conflict", files
        head = out(slot["path"], "rev-parse", "HEAD")
        if head == tip:
            with self.mu:
                self.set(sub, status="merged", merged=tip)
            return "merged", tip
        res = self.gate(slot, self.changed_between(slot, tip, head))
        if not res.get("pass"):
            return "red", res
        self.assert_gated(slot, head)
        self.publish(head, tip, [(sub, head)])
        return "merged", head

    def fix_merge(self, slot, sub, kind, detail):
        """The parked commit's one merge agent. Its result is a single commit on the integration tip
        it worked from, or None."""
        tip = self.tip()
        if kind == "conflict":
            self.take(slot, tip)
            files = self.pick(slot, sub["commit"])
            if not files:
                return out(slot["path"], "rev-parse", "HEAD")
            situation = ("The cherry-pick of this run's commit onto the integration branch stopped on conflicts in: %s. "
                         "The markers are in your tree. Resolve them." % ", ".join(files))
            if not self.resolve(slot, sub, situation, tip, files):
                self.after_agent(slot)
                return None
            self.agent_done(slot)
            return out(slot["path"], "rev-parse", "HEAD")
        head = out(slot["path"], "rev-parse", "HEAD")
        dirt = dirty_paths(slot["path"])
        if dirt:
            raise DirtySlot(slot, dirt)
        situation = ("This run's commit merged cleanly onto the integration branch and sits on HEAD, but the gate on the "
                     "merged tree came back red at `%s`: log `%s` %s. Fix the tree; both changes stay."
                     % (detail.get("failed"), detail.get("log"), detail.get("reason") or ""))
        if not self.merge_agent(slot, sub, situation, landed="HEAD^") or self.gate_fix_unchanged(slot, head):
            self.after_agent(slot)
            return None
        git(slot["path"], "reset", "-q", "--soft", head + "^")
        git(slot["path"], "commit", "-q", "-C", head, env=commit_env())
        self.agent_done(slot)
        return out(slot["path"], "rev-parse", "HEAD")

    def integrate(self, slot, sub):
        """A finished run: merge and gate at once; a conflict or a red gate parks it and gets one merge
        agent, while the other slots keep going. The ticket only moves after a green merged gate."""
        while True:
            t0 = time.monotonic()
            with self.merge_mu:
                with self.mu:
                    slot["gate_wait_s"] = round(slot["gate_wait_s"] + time.monotonic() - t0, 1)
                with self.merge_turn(slot):
                    kind, detail = self.merge_and_gate(slot, sub)
            if kind == "merged":
                self.say("%s merged at %s" % (self.label(sub), detail[:8]))
                self.close_sub(slot, sub)
                return
            why = "conflict in %s" % ", ".join(detail) if kind == "conflict" else "the merged gate is red at %s" % detail.get("failed")
            self.park(sub, why)
            if sub.get("fix_used"):
                break
            self.set(sub, fix_used=True, status="fixing")
            fixed = self.fix_merge(slot, sub, kind, detail)
            if not fixed:
                self.set(sub, status="parked", stop="%s; the merge agent did not resolve it: %s" % (why, sub.get("agent")))
                break
            self.set(sub, commit=fixed, past=sub.get("past", []) + [sub["commit"]])
        self.move(slot, self.tip())

    def close_sub(self, slot, sub, retry=None):
        """The ticket call for a merged sub, which reads the sub's record from the slot's tree. A fresh
        merge moves the slot to the tip. A retry (`retry` is whether the job owns the slot) moves
        nothing when the record is already there; without it, a slot the job does not own is refused
        rather than moved."""
        lines, failed = [], False
        if sub.get("ids") and not self.b["options"].get("no_ticket"):
            if retry is None or (retry and not self.has_record(slot, sub)):
                self.move(slot, self.tip())
            elif not retry and not self.has_record(slot, sub):
                raise SlotRefused(slot, "has no record of %s and is in use by another job" % self.label(sub))
            lines, failed = self.ticket(slot, sub["record"], sub["ids"], "ticket-%s.json" % sub["id"])
        self.set(sub, status="ticket_failed" if failed else "closed", tracker=lines)
        if failed:
            self.say("%s merged, its ticket call failed: %s" % (self.label(sub), "; ".join(lines)))

    def ticket(self, slot, record, ids, journal):
        """`wf2 ticket` in the slot, under its lock. (report lines, whether a call failed); the journal
        in the batch's dir makes the retry after a failure or a kill skip what ran."""
        r = subprocess.run([sys.executable, WF2, "ticket", record, "--ids", *ids, "--journal", os.path.join(self.run_dir, journal),
                            "--hold", slot_lock(slot)], cwd=slot["path"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", env=child_env(), **HIDDEN)
        lines = r.stdout.strip().splitlines()
        if r.returncode == 0:
            return lines, False
        return lines if any(ln.startswith("FAILED") for ln in lines) else lines + ["FAILED: %s" % r.stderr.strip()[-200:]], True

    def dispatchable(self):
        built = [s for s in self.subs if s["status"] == "built" and s["n"] not in self.active]
        return built + [s for s in self.subs if s["status"] == "pending"]

    def loop_queue(self):
        while True:
            with self.mu:
                if not self.b.get("halted"):
                    free = self.free_slots()
                    for sub in self.dispatchable():
                        if not free:
                            break
                        slot = free.pop(0)
                        self.start(slot, sub, "start" if sub["status"] == "pending" else "integrate")
                if not self.busy:
                    return
            self.wake.wait(1)
            self.wake.clear()

    # ------------------------------------------------------------ the epic
    def decompose(self):
        graph_path = os.path.join(self.run_dir, "graph.json")
        core.mf("phase-start", "--run-dir", self.run_dir, "--phase", "decompose", "--agent", "decompose")
        prompt = core.prompt_text("decompose.md", spec=self.run_dir + "/spec.md", run_dir=self.run_dir, slots=len(self.b["slots"]))
        res = core.run_agent(self.cfg, self.run_dir, "decompose", prompt, cap=self.cfg["caps"]["decompose"], phase="decompose")
        errors = ["%s" % (res["result"] or res.get("subtype") or res["stderr"])[:300]]
        graph = None
        if os.path.exists(graph_path) and not (res["result"] or "").startswith("BLOCKED"):
            try:
                with open(graph_path, encoding="utf-8") as f:
                    graph = json.load(f)
                errors = graph_errors(graph, self.run_dir)
            except ValueError as e:
                errors = ["graph.json does not parse: %s" % e]
        core.mf("phase-end", "--run-dir", self.run_dir, "--phase", "decompose", "--status", "fail" if errors else "pass", "--artifact", "graph.json")
        self.m = wf_manifest.load(self.run_dir)
        self.b = self.m["batch"]
        if errors:
            self.halt("decompose: %s" % "; ".join(errors))
            return False
        self.m["subtasks"] = [{"n": s["n"], "title": s.get("title") or "subtask %d" % s["n"], "spec": fwd(os.path.join(self.run_dir, s["spec"])),
                               "id": "%s-s%d" % (self.m["id"], s["n"]), "run_dir": ".claude/wf/runs/%s-s%d" % (self.m["id"], s["n"]),
                               "deps": s.get("deps", []), "tier": s.get("tier", "task"), "status": "pending"}
                              for s in sorted(graph["subtasks"], key=lambda x: x["n"])]
        self.b["stage"] = "waves"
        self.save()
        return True

    def ready(self):
        merged = {s["n"] for s in self.subs if s["status"] in ("merged", "closed")}
        return [s for s in self.subs if s["status"] == "pending" and all(d in merged for d in s["deps"])]

    def cascade(self):
        """A subtask that cannot run because a dep will not merge is skipped, transitively."""
        changed = True
        while changed:
            changed = False
            dead = {s["n"] for s in self.subs if s["status"] in ("stopped", "parked", "skipped")}
            for s in self.subs:
                if s["status"] == "pending" and any(d in dead for d in s["deps"]):
                    s["status"] = "skipped"
                    changed = True
        self.save()

    def merge_wave(self, slot, built):
        """Fast-forward the first commit where it sits on the tip, cherry-pick the rest in `n` order; a
        conflict gets one merge agent. Returns [(sub, its commit on the slot)]; the rest are parked."""
        picked = []
        for sub in built:
            onto = out(slot["path"], "rev-parse", "HEAD")
            files = self.pick(slot, sub["commit"])
            if files:
                situation = ("Merging wave %d: the cherry-pick of subtask %d's commit (%s) stopped on conflicts in: %s. The "
                             "markers are in your tree. Resolve them." % (self.b["wave"], sub["n"], sub.get("title"), ", ".join(files)))
                if not self.resolve(slot, sub, situation, onto, files):
                    self.after_agent(slot)
                    git(slot["path"], "reset", "-q", "--hard", onto)
                    self.park(sub, "conflict in %s; the merge agent did not resolve it: %s" % (", ".join(files), sub.get("agent")))
                    continue
                self.agent_done(slot)
            picked.append((sub, out(slot["path"], "rev-parse", "HEAD")))
        return picked

    def finish_wave(self, built):
        """Wave end: merge on one slot, one gate plus smoke on the merged tree, publish, then every
        clean slot moves to the merged commit."""
        built = sorted(built, key=lambda s: s["n"])
        slot = self.slot_named(built[0]["slot"])
        if slot.get("held"):
            slot = self.free_slots()[0]
        with self.merge_turn(slot):
            self.publish_wave(slot, built)

    def publish_wave(self, slot, built):
        tip = self.tip()
        self.take(slot, tip)
        with self.mu:
            self.b["wave"] += 1
            for s in built:
                s["status"] = "merging"
            self.save()
        picked = self.merge_wave(slot, built)
        head = out(slot["path"], "rev-parse", "HEAD")
        if head == tip:
            for s, _ in picked:
                self.set(s, status="merged", merged=tip)
            return
        res = self.gate(slot, self.changed_between(slot, tip, head))
        if not res.get("pass"):
            dirt = dirty_paths(slot["path"])
            if dirt:
                raise DirtySlot(slot, dirt)
            sub = picked[0][0]
            situation = ("Wave %d merged cleanly, but the gate on the merged tree came back red at `%s`: log `%s` %s. Subtasks in "
                         "this wave: %s. Fix the tree; every subtask's change stays."
                         % (self.b["wave"], res.get("failed"), res.get("log"), res.get("reason") or "", ", ".join(self.label(s) for s, _ in picked)))
            if self.merge_agent(slot, sub, situation, landed=tip) and not self.gate_fix_unchanged(slot, head):
                subject = core.commit_subject(self.b.get("prefix") or "", "Reconcile wave %d after its merge" % self.b["wave"])
                git(slot["path"], "commit", "-q", "-m", subject, env=commit_env())
                self.agent_done(slot)
                head = out(slot["path"], "rev-parse", "HEAD")
                res = self.gate(slot, self.changed_between(slot, tip, head))
            if not res.get("pass"):
                self.after_agent(slot)
                for s, _ in picked:
                    self.park(s, "the gate on wave %d's merged tree stayed red at %s" % (self.b["wave"], res.get("failed")))
                self.move(slot, tip)
                self.halt("wave %d: the merged gate stayed red; see %s" % (self.b["wave"], res.get("log")))
                return
        self.assert_gated(slot, head)
        self.publish(head, tip, picked)
        self.say("wave %d merged at %s: %s" % (self.b["wave"], head[:8], ", ".join(self.label(s) for s, _ in picked)))
        self.move_free_slots(head)

    def move_free_slots(self, sha):
        for s in self.b["slots"]:
            if s["name"] in self.busy or s.get("held"):
                continue
            try:
                self.move(s, sha)
            except SlotRefused as e:
                self.halt("slot %s %s and cannot follow the integration branch" % (s["name"], e.why))

    def join(self):
        while True:
            with self.mu:
                if not self.busy:
                    return
            self.wake.wait(1)
            self.wake.clear()

    def loop_epic(self):
        if self.cfg["epic"]["merge"] == "each":
            return self.loop_epic_each()
        while True:
            self.join()
            built = [s for s in self.subs if s["status"] == "built"]
            if built and not self.b.get("halted"):
                try:
                    self.finish_wave(built)
                except PublishError as e:
                    for s in built:
                        if s["status"] == "merging":
                            s["status"] = "built"
                    self.halt("the integration branch did not take wave %d: %s" % (self.b["wave"], e))
                except SlotRefused as e:
                    self.halt("slot %s %s at wave end" % (e.slot["name"], e.why))
            self.cascade()
            if self.b.get("halted"):
                return
            if built:
                continue
            free, ready = self.free_slots(), self.ready()
            if not free or not ready:
                return
            with self.mu:
                for slot, sub in zip(free, ready):
                    self.start(slot, sub, "start")

    def loop_epic_each(self):
        """`epic.merge` "each": a built subtask merges in its own freed slot while its siblings keep
        running, and whatever that made ready starts at once. A halt waits for the running ones to
        end: what they build stays `built` for the resume to merge."""
        while True:
            with self.mu:
                built = [s for s in self.subs if s["status"] == "built" and s["n"] not in self.active]
                if built and self.slot_named(min(built, key=lambda s: s["n"])["slot"]).get("held") and not self.free_slots():
                    # finish_wave would need another free slot; one frees when a running job ends.
                    built = []
            if built and not self.b.get("halted"):
                try:
                    self.finish_wave(built)
                except PublishError as e:
                    for s in built:
                        if s["status"] == "merging":
                            s["status"] = "built"
                    self.halt("the integration branch did not take merge %d: %s" % (self.b["wave"], e))
                except SlotRefused as e:
                    self.halt("slot %s %s at a merge" % (e.slot["name"], e.why))
            self.cascade()
            if self.b.get("halted"):
                self.join()
                return
            if built:
                continue
            with self.mu:
                if any(s["status"] == "built" and s["n"] not in self.active for s in self.subs):
                    # Built since the check above: its slot looks free, but its merge comes first.
                    continue
                free, ready = self.free_slots(), self.ready()
                for slot, sub in zip(free, ready):
                    self.start(slot, sub, "start")
                if not self.busy:
                    return
            self.wake.wait(1)
            self.wake.clear()

    def final_gate(self):
        """Every subtask's evidence classes on the combined tree, then the project's gate.final commands.
        The last wave gate covered the rest of this exact tree, so without either nothing is left to run."""
        classes = []
        with open(os.path.join(self.run_dir, "spec.md"), encoding="utf-8") as f:
            classes += core.spec_facts(f.read(), "spec.md")["gate_extra"]
        for s in self.subs:
            with open(s["spec"], encoding="utf-8") as f:
                classes += core.spec_facts(f.read(), "spec.md")["gate_extra"]
        classes = list(dict.fromkeys(classes))
        if not classes and not self.cfg["gate"]["final"]:
            return True
        slot = self.free_slots()[0]
        tip = self.tip()
        self.move(slot, tip)
        self.say("final gate on %s in %s" % (tip[:8], slot["name"]))
        res = self.gate(slot, [], classes, final=True)
        if not res.get("pass"):
            self.halt("the final gate is red at %s; see %s" % (res.get("failed"), res.get("log")))
            return False
        self.assert_gated(slot, tip)
        return True

    def drives_at_end(self):
        return bool(self.b["kind"] == "epic" and self.cfg["epic"]["drive"] and self.cfg["gate"]["drive"])

    def drive_checks(self, slot):
        """The manual checks each subtask recorded, under its title: the drive agent's list."""
        parts = []
        for s in self.subs:
            r = git(slot["path"], "show", "HEAD:%s/summary.md" % s.get("record"), check=False)
            lines = section_items(r.stdout, "Manual checks") if r.returncode == 0 else []
            if lines:
                parts += ["### %d: %s" % (s["n"], s.get("title")), ""] + lines + [""]
        return "\n".join(parts).strip()

    def epic_drive(self):
        """One browser drive on the merged tree, over the checks the subtasks left for it. It decides
        nothing: what it found goes to the record and the report, and a drive that failed only says so."""
        if not self.drives_at_end() or not self.free_slots():
            return
        slot = self.free_slots()[0]
        self.move(slot, self.tip())
        checks = self.drive_checks(slot)
        if not checks:
            return
        rel = ".claude/wf/runs/%s-drive" % self.m["id"]
        shutil.rmtree(os.path.join(slot["path"], rel), ignore_errors=True)
        os.makedirs(os.path.join(slot["path"], rel))
        adir = os.path.join(self.run_dir, "drive")
        os.makedirs(adir, exist_ok=True)
        docs = "\n".join("- Read `%s` in full before you author the spec." % d for d in self.cfg["epic"]["drive_docs"])
        prompt = core.prompt_text("epic-drive.md", checks=checks, out=rel, capture=self.cfg["gate"]["drive"].format(run=rel),
                                  docs=docs, host=core.host_build_note(self.cfg))
        started = wf_manifest.now()
        before = self.place(slot)
        self.say("driving the merged tree in %s" % slot["name"])
        with core.lock(slot_lock(slot)):
            res = core.run_agent(self.cfg, adir, "drive", prompt, cwd=slot["path"])
            for cmd in self.cfg["gate"]["teardown"]:
                wf_verify.run_cmd(cmd, os.path.join(adir, "teardown.log"), cwd=slot["path"])
        text = "\n".join(ln for ln in (res["result"] or "").splitlines() if not ln.strip().startswith("```")).strip()
        ok = text.startswith("DONE") and not res["capped"]
        if self.place(slot) != before or dirty_paths(slot["path"]):
            self.wipe(slot, force=True)
            git(slot["path"], "checkout", "-q", "-B", slot["branch"], before[1])
        evidence = "%s/%s" % (slot["path"], rel)
        found = {k: section_items(text, k, heading="%s:") if ok else [] for k in ("shown", "failed", "manual")}
        body = text if ok else "The drive agent returned no report: %s" % (text[:300] or res["stderr"][:200] or "nothing")
        with open(os.path.join(self.run_dir, "drive.md"), "w", encoding="utf-8") as f:
            f.write("# Drive on the merged tree\n\nEvidence: `%s`\n\n%s\n" % (evidence, body))
        self.phase("epic-drive", "pass" if ok else "fail", started, slot=slot["name"], artifact="drive.md",
                   sessions=[{k: res.get(k) for k in ("role", "session_id", "subtype", "rounds", "peak_ctx", "cost_usd", "wall_s", "capped")}])
        counts = "%d shown, %d failed, %d left manual" % tuple(len(found[k]) for k in ("shown", "failed", "manual"))
        with self.mu:
            self.b["drive"] = {"line": "%s; evidence in %s" % (counts if ok else "no report, see drive.md", evidence),
                               "failed": found["failed"]}
            self.save()

    def epic_gaps(self, slot):
        """Every subtask's gaps, for the one comment an epic's ticket gets."""
        gaps = []
        for s in self.subs:
            r = git(slot["path"], "show", "HEAD:%s/gaps.md" % s.get("record"), check=False)
            if r.returncode == 0:
                gaps += [ln for ln in r.stdout.splitlines() if ln.startswith("- ")]
        with open(os.path.join(self.run_dir, "gaps.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(gaps) + ("\n" if gaps else ""))

    def tickets_epic(self):
        """True when no ticket call is left to retry."""
        ids = self.b.get("ids") or []
        if not ids or self.b["options"].get("no_ticket"):
            return True
        slot = self.free_slots()[0]
        self.move(slot, self.tip())
        self.epic_gaps(slot)
        self.b["tracker"], failed = self.ticket(slot, self.run_dir, ids, "ticket-epic.json")
        self.save()
        return not failed

    def archive_epic(self):
        """The epic's own record goes on the integration branch, as a run's does. The run dir is gone
        afterwards; the report names where it went."""
        if not self.cfg["archive_dir"] or not self.free_slots():
            return None
        slot = self.free_slots()[0]
        with self.merge_turn(slot):
            tip = self.tip()
            self.move(slot, tip)
            dest = os.path.join(slot["path"], self.cfg["archive_dir"])
            done = json.loads(core._capture(wf_manifest.main, ["archive", "--run-dir", self.run_dir, "--archive-dir", dest,
                                                               "--keep", "graph.json", "drive.md"]))
            git(slot["path"], "add", "--", done["archived"])
            subject = core.commit_subject(self.b.get("prefix") or "", "Record the epic %s" % self.m["id"])
            git(slot["path"], "commit", "-q", "-m", subject, env=commit_env())
            head = out(slot["path"], "rev-parse", "HEAD")
            co = next((p for p, br in worktrees(self.root) if br == self.b["integration"]), None)
            try:
                if co:
                    git(co, "merge", "-q", "--ff-only", head)
                else:
                    git(self.root, "update-ref", "refs/heads/" + self.b["integration"], head, tip)
            except GitError as e:
                # The run dir is gone: this commit is the only copy of the record.
                kept = free_branch(self.root, "parked/%s-record" % self.m["id"], head)
                return "not on %s, kept on %s: %s" % (self.b["integration"], kept, e)
        for s in self.b["slots"]:
            if not s.get("held"):
                with contextlib.suppress(SlotRefused):
                    self.move(s, head)
        return done["archived"]

    # ------------------------------------------------------------ driving
    def recovers_in_slot(self, sub):
        return sub["status"] in ("running", "stopped", "merging", "fixing") or (sub["status"] in ("merged", "ticket_failed") and self.b["kind"] == "queue")

    def settle_holds(self):
        """A hold keeps a slot for the sub that recovers through it. Any other ends once the slot is
        clean; until then it is refused like any dirty slot."""
        for slot in self.b["slots"]:
            n = slot.get("held")
            sub = next((s for s in self.subs if s["n"] == n), None)
            if n is None or (sub and self.recovers_in_slot(sub) and sub.get("slot") == slot["name"]):
                continue
            dirt = dirty_paths(slot["path"])
            if dirt:
                self.halt("slot %s is dirty: %s" % (slot["name"], ", ".join(dirt[:8])))
            else:
                with self.mu:
                    slot["held"] = None
                    self.save()

    def recover(self):
        self.settle_publishing()
        self.settle_holds()
        for sub in self.subs:
            status = sub["status"]
            slot = self.slot_named(sub["slot"]) if sub.get("slot") else None
            if status == "parked" and self.retry:
                self.adopt_parked(sub)
                self.set(sub, status="built", fix_used=False)
            elif status == "skipped" and self.retry:
                self.set(sub, status="pending")
            elif status == "stopped":
                # A stopped run still owns only the slot it holds; a free slot has moved on since.
                if slot and slot.get("held") == sub["n"]:
                    self.start(slot, sub, "recover")
                elif self.retry:
                    self.set(sub, status="pending", stop=None, base=None)
            elif self.recovers_in_slot(sub):
                if slot:
                    self.start(slot, sub, "ticket" if self.ticket_only(sub) else "recover")
                else:
                    self.set(sub, status="pending", base=None)

    def report(self, archived=None):
        b = self.b
        print("Outcome: %s, %s %s, integration %s at %s" % ("done" if self.m["status"] == "done" else "not done (%s)" % self.m["status"],
              b["kind"], self.m["id"], b["integration"], self.tip()[:8]))
        if archived:
            print("Record: %s" % archived)
        if b.get("halted"):
            print("Halted: %s" % b["halted"])
        for s in self.subs:
            head = "%s (%s)" % (self.label(s), s["status"])
            if s["status"] in ("merged", "closed", "ticket_failed"):
                detail = "at %s" % (s.get("merged") or "")[:8]
                if s.get("tracker"):
                    detail += "; tracker: %s" % "; ".join(s["tracker"])
                if s["status"] == "ticket_failed":
                    detail += "; `wf2.py resume` retries the ticket call"
            elif s["status"] == "parked":
                detail = "branch %s, ticket untouched: %s" % (s.get("parked"), s.get("stop"))
            elif s["status"] == "stopped":
                detail = "ticket untouched: %s" % s.get("stop")
                if s.get("slot"):
                    detail += "; continue in %s with `wf2.py resume %s`" % (self.slot_named(s["slot"])["path"], s.get("run_dir"))
            else:
                detail = "not merged"
            print("%s: %s" % (head, detail))
        if b.get("tracker"):
            print("Tracker: %s" % "; ".join(b["tracker"]))
        if b.get("drive"):
            print("Drive: %s" % b["drive"]["line"])
            for line in b["drive"]["failed"]:
                print("Drive failed: %s" % line[2:])
        if b.get("sweep"):
            print("Sweep: %s" % b["sweep"])
        print("Gate wait: %s" % ", ".join("%s %ss merged, %ss own" % (s["name"], s["gate_wait_s"], s.get("run_gate_wait_s", 0)) for s in b["slots"]))
        if self.m["status"] != "done":
            print("Continue with: wf2.py resume %s%s" % (os.path.relpath(self.run_dir, self.root).replace("\\", "/"), " --retry" if any(
                s["status"] in ("parked", "stopped") for s in self.subs) else ""))

    def finish_queue(self):
        if not self.b.get("halted"):
            self.move_free_slots(self.tip())
        done = all(s["status"] == "closed" for s in self.subs) and not self.b.get("halted")
        merged = any(s["status"] == "closed" for s in self.subs)
        sweeping = self.cfg["gate"]["sweep"] and self.cfg["queue"]["sweep"] and not self.b["options"].get("no_sweep")
        if sweeping and merged and self.free_slots() and not self.b.get("halted"):
            slot = self.free_slots()[0]
            self.move(slot, self.tip())
            r = subprocess.run([sys.executable, WF2, "sweep"], cwd=slot["path"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=child_env(), **HIDDEN)
            self.b["sweep"] = (r.stdout.strip().splitlines() or ["no output"])[-1]
            done = done and r.returncode == 0
        self.m["status"] = "done" if done else "capped"
        self.save()
        self.report()
        return 0 if done else 2

    def finish_epic(self):
        done = False
        if not self.b.get("halted") and self.subs and all(s["status"] in ("merged", "closed") for s in self.subs):
            if self.b["stage"] == "waves" and self.final_gate():
                self.b["stage"] = "drive"
                self.save()
            if self.b["stage"] == "drive":
                self.epic_drive()
                self.b["stage"] = "tickets"
                self.save()
            if self.b["stage"] == "tickets" and self.tickets_epic():
                self.b["stage"] = "archive"
                for s in self.subs:
                    s["status"] = "closed"
                self.save()
            done = self.b["stage"] == "archive"
        self.m["status"] = "done" if done else "capped"
        self.save()
        if not done:
            self.report()
            return 2
        self.report_after_archive()
        return 0

    def report_after_archive(self):
        self.say("gated and closed; recording the epic")
        try:
            archived = self.archive_epic()
        except (GitError, SlotRefused, SystemExit, OSError) as e:
            archived = "not committed: %s" % e
        self.report(archived)

    def run(self):
        name = "batch-" + self.m["id"]
        if core.held(name):
            print("Outcome: not run. A driver is still running this batch.")
            return 2
        with core.lock(name):
            try:
                self.recover()
                if self.b["kind"] == "epic":
                    if self.b["stage"] == "decompose" and not self.decompose():
                        self.m["status"] = "capped"
                        self.save()
                        self.report()
                        return 2
                    self.loop_epic()
                    return self.finish_epic()
                self.loop_queue()
                return self.finish_queue()
            except (GitError, SlotRefused, IndexError, OSError) as e:
                with open(os.path.join(self.run_dir, "driver-error.log"), "a", encoding="utf-8") as f:
                    traceback.print_exc(file=f)
                self.halt("driver error: %s" % e)
                self.m["status"] = "capped"
                self.save()
                self.report()
                return 2


# ---------------------------------------------------------------- commands
def repo_root():
    prefix = git(".", "rev-parse", "--show-prefix").stdout.strip()
    if prefix:
        raise SystemExit("wf2: run from the repo root, not from %s" % prefix)
    return out(".", "rev-parse", "--show-toplevel")


def integration_branch(cfg, a, root):
    name = getattr(a, "integration", None) or cfg["slots"]["integration"] or out(root, "symbolic-ref", "--short", "-q", "HEAD")
    if git(root, "rev-parse", "--verify", "-q", "refs/heads/" + name, check=False).returncode != 0:
        raise SystemExit("wf2: no integration branch %s" % name)
    return name


def preflight(slots, integration, root, skip=(), keep=()):
    """Why this batch cannot start: a dirty tree in any slot or in the tracked files of the integration
    checkout, or a slot branch holding commits a move would leave on no branch. `keep`: commits the
    batch itself records."""
    known = {os.path.normcase(os.path.abspath(p)) for p, _ in worktrees(root)}
    for s in slots:
        if s["name"] in skip:
            continue
        if s["branch"] == integration:
            return "slot %s has the integration branch as its own" % s["name"]
        if os.path.normcase(os.path.abspath(s["path"])) not in known:
            return "slot %s is no worktree: run `wf2.py slot add %s`" % (s["name"], s["path"])
        if core.held(slot_lock(s)):
            return "slot %s is in use by another driver" % s["name"]
        elsewhere = [p for p, br in worktrees(root) if br == s["branch"] and not same_path(p, s["path"])]
        if elsewhere:
            return "slot %s: branch %s is checked out at %s" % (s["name"], s["branch"], elsewhere[0])
        dirt = dirty_paths(s["path"])
        if dirt:
            return "slot %s is dirty: %s" % (s["name"], ", ".join(dirt[:8]))
        tip = unmerged_tip(s, [integration], root, keep)
        if tip:
            return ("slot %s holds %s on %s, which is not on %s: merge it, or resume the batch that owns it"
                    % (s["name"], tip[:8], s["branch"], integration))
    co = next((p for p, br in worktrees(root) if br == integration), None)
    if co and not any(same_path(co, s["path"]) for s in slots):
        lines = git(co, "status", "--porcelain", "--untracked-files=no").stdout.splitlines()
        dirt = [p for p in core.wf_tree.paths_of(lines) if not p.startswith(".claude/wf/")]
        if dirt:
            return "the integration checkout %s has changes: %s" % (co, ", ".join(dirt[:8]))
    return None


def pick_slots(cfg, a, root):
    """The first `wanted` slots no other driver owns, so batches run side by side on disjoint slots.
    With too few free it is the first ones as configured: the claim then names the one in use."""
    wanted = a.slots or cfg["slots"]["default"]
    defs = cfg["slots"]["defs"]
    if wanted > len(defs):
        raise SystemExit("wf2: %d slots asked for, %d defined under wf2.slots.defs" % (wanted, len(defs)))
    slots = [slot_from_def(d, root) for d in defs]
    free = [s for s in slots if not core.held("own-" + s["name"])]
    return (free if len(free) >= wanted else slots)[:wanted]


def new_batch(cfg, a, kind, run_dir, spec, slots, integration, root, subs, **extra):
    m = wf_manifest.load(run_dir) if os.path.exists(os.path.join(run_dir, wf_manifest.MANIFEST)) else None
    if m is None:
        wf_manifest.create_manifest(run_dir, os.path.basename(run_dir), kind, spec, 3, False)
        m = wf_manifest.load(run_dir)
    m["batch"] = dict({"kind": kind, "integration": integration, "start": out(root, "rev-parse", "refs/heads/" + integration),
                       "slots": slots, "stage": "waves", "halted": None, "publishing": None, "wave": 0,
                       "options": {"tier": getattr(a, "tier", None), "no_review": getattr(a, "no_review", False),
                                   "no_ticket": a.no_ticket, "no_sweep": getattr(a, "no_sweep", False)}}, **extra)
    m["subtasks"] = subs
    wf_manifest.save(run_dir, m)
    with open(os.path.join(run_dir, "state.json"), "w", encoding="utf-8") as f:
        json.dump({"batch": True}, f)
    return Batch(cfg, run_dir, m, root)


def claimed_problem(busy):
    return "slot %s is in use by another driver" % busy[len("own-"):] if busy else None


def cmd_queue(cfg, a):
    sys.stdout.reconfigure(errors="replace")
    exempt_dirt(cfg)
    root = repo_root()
    integration = integration_branch(cfg, a, root)
    slots = pick_slots(cfg, a, root)
    with core.claim(owner_locks(slots)) as busy:
        problem = claimed_problem(busy) or preflight(slots, integration, root)
        if problem:
            print("Outcome: halted before any ticket. %s" % problem)
            return 2
        while True:
            run_dir = fwd(os.path.abspath(os.path.join(root, ".claude/wf/runs", "queue-%s" % time.strftime("%Y%m%d-%H%M%S"))))
            try:
                os.makedirs(run_dir)
                break
            except FileExistsError:
                # Another queue started in this second: the name is the batch's id and its lock.
                time.sleep(1)
        subs = [{"n": i + 1, "token": t, "deps": [], "status": "pending"} for i, t in enumerate(a.tickets)]
        return new_batch(cfg, a, "queue", run_dir, "-", slots, integration, root, subs).run()


def cmd_epic(cfg, a):
    sys.stdout.reconfigure(errors="replace")
    exempt_dirt(cfg)
    root = repo_root()
    integration = integration_branch(cfg, a, root)
    slots = pick_slots(cfg, a, root)
    with core.claim(owner_locks(slots)) as busy:
        problem = claimed_problem(busy) or preflight(slots, integration, root)
        if problem:
            print("Outcome: halted before any subtask. %s" % problem)
            return 2
        with open(a.spec, encoding="utf-8") as f:
            facts = core.spec_facts(f.read(), a.spec)
        try:
            run_dir = json.loads(core._capture(wf_manifest.main, ["setup", "--workflow", "epic", "--spec", a.spec]))["run_dir"]
        except SystemExit as e:
            print("Outcome: not run. %s" % e)
            return 2
        run_dir = fwd(os.path.abspath(run_dir))
        return new_batch(cfg, a, "epic", run_dir, "spec.md", slots, integration, root, [], stage="decompose", prefix=facts["prefix"], ids=facts["ids"]).run()


def cmd_resume(cfg, a):
    sys.stdout.reconfigure(errors="replace")
    exempt_dirt(cfg)
    root = repo_root()
    run_dir = fwd(os.path.abspath(a.run_dir))
    m = wf_manifest.load(run_dir)
    if core.held("batch-" + m["id"]):
        print("Outcome: not run. A driver is still running this batch.")
        return 2
    batch = Batch(cfg, run_dir, m, root, retry=a.retry)
    active = {s.get("slot") for s in m["subtasks"] if batch.recovers_in_slot(s)}
    active |= {s["name"] for s in m["batch"]["slots"] if s.get("held")}
    with core.claim(owner_locks(m["batch"]["slots"])) as busy:
        problem = claimed_problem(busy) or preflight(m["batch"]["slots"], m["batch"]["integration"], root, skip=active, keep=batch.known_commits())
        if problem:
            print("Outcome: halted, nothing resumed. %s" % problem)
            return 2
        m["status"] = "running"
        m["batch"]["halted"] = None
        batch.save()
        return batch.run()


def render(template, vals):
    if isinstance(template, str):
        for k, v in vals.items():
            template = template.replace("{%s}" % k, str(v))
        return template
    if isinstance(template, dict):
        return {k: render(v, vals) for k, v in template.items()}
    if isinstance(template, list):
        return [render(v, vals) for v in template]
    return template


def seeded_values(cfg, a, d, path, root):
    """Database and port for a slot: flags, its def, else the seed templates. Taken means another
    worktree's seeded file names it; a shared database would be wiped by that slot's `--fresh`."""
    seed = cfg["slots"]["seed"]
    # Database names unquoted in SQL: no hyphen.
    name = slot_name(path).replace("-", "_")
    taken = ""
    for wt, _ in worktrees(root):
        if same_path(wt, path):
            continue
        for rel in seed["files"]:
            with contextlib.suppress(OSError):
                with open(os.path.join(wt, rel), encoding="utf-8", errors="replace") as f:
                    taken += f.read() + "\n"

    def used(value):
        return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(str(value)), taken) is not None

    database = a.database or d.get("database") or render(seed["database"], {"name": name})
    port = a.port or d.get("port")
    if not port and seed["port_base"]:
        port = int(seed["port_base"])
        while used(port) or port in seed["port_skip"]:
            port += 1
    if used(database):
        raise SystemExit("wf2 slot add: another worktree already uses database %s" % database)
    if port and used(port):
        raise SystemExit("wf2 slot add: another worktree already uses port %s" % port)
    return {"database": database, "port": port or "", "name": name, "path": fwd(path)}


def cmd_slot(cfg, a):
    """Seed a worktree so a run can start in it: the files git does not carry, a database and port of
    its own, and a warm build. Everything named here comes from wf2.slots.seed."""
    exempt_dirt(cfg)
    root = repo_root()
    path = os.path.abspath(a.path)
    d = next((x for x in cfg["slots"]["defs"] if same_path(os.path.join(root, x["path"]), path)), {})
    slot = slot_from_def(dict(d, path=path, branch=a.branch or d.get("branch")), root)
    seed = cfg["slots"]["seed"]
    pending = [rel for rel in seed["files"] if a.force or not os.path.exists(os.path.join(path, rel))]
    vals = seeded_values(cfg, a, d, path, root) if pending else {}
    if not any(same_path(p, path) for p, _ in worktrees(root)):
        if os.path.exists(path):
            raise SystemExit("wf2 slot add: %s exists and is no worktree of this repo" % path)
        base = a.base or integration_branch(cfg, a, root)
        tip = unmerged_tip(slot, [base, integration_branch(cfg, a, root)], root)
        if tip:
            raise SystemExit("wf2 slot add: branch %s holds %s, which is not on %s; -B would drop it" % (slot["branch"], tip[:8], base))
        git(root, "worktree", "add", "-q", "-B", slot["branch"], path, base)
        print("worktree %s on %s" % (path, slot["branch"]))
    missing = []
    for rel in seed["copy"]:
        src, dst = os.path.join(root, rel), os.path.join(path, rel)
        if same_path(src, dst):
            continue
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        elif os.path.isfile(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        else:
            missing.append(rel)
            continue
        print("copied %s" % rel)
    for rel in pending:
        body = render(seed["files"][rel], vals)
        os.makedirs(os.path.dirname(os.path.join(path, rel)) or path, exist_ok=True)
        with open(os.path.join(path, rel), "w", encoding="utf-8") as f:
            f.write(body if isinstance(body, str) else json.dumps(body, indent=2) + "\n")
        print("wrote %s (database %s, port %s)" % (rel, vals["database"], vals["port"]))
    for rel in set(seed["files"]) - set(pending):
        print("kept %s" % rel)
    code = 0
    if seed["build"] and not a.no_build:
        log = os.path.join(path, ".claude", "wf", "slot-build.log")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        open(log, "w", encoding="utf-8").close()
        with core.lock("build"):
            res = wf_verify.run_cmd(seed["build"], log, cwd=path)
        print("warm build: exit %s in %ss; log %s" % (res["exit"], res["seconds"], fwd(log)))
        code = res["exit"]
    if missing:
        print("MISSING, not seeded: %s" % ", ".join(missing))
        code = code or 1
    dirt = dirty_paths(path)
    if dirt:
        print("WARNING: seeding left the slot dirty, a queue will refuse it: %s" % ", ".join(dirt[:8]))
        code = code or 1
    if not d:
        print("Add to wf2.slots.defs: %s" % json.dumps({"path": fwd(path), "branch": slot["branch"]}))
    return code


def add_parsers(sub):
    p = sub.add_parser("queue")
    p.add_argument("tickets", nargs="+", help="ticket ids or spec paths")
    p.add_argument("--slots", type=int)
    p.add_argument("--tier", choices=["simple", "task", "large"])
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--no-ticket", action="store_true")
    p.add_argument("--no-sweep", action="store_true")
    p.add_argument("--integration", help="branch to merge onto, instead of wf2.slots.integration or the current one")
    p = sub.add_parser("epic")
    p.add_argument("spec")
    p.add_argument("--slots", type=int)
    p.add_argument("--no-ticket", action="store_true")
    p.add_argument("--integration", help="branch to merge onto, instead of wf2.slots.integration or the current one")
    p = sub.add_parser("slot")
    actions = p.add_subparsers(dest="action", required=True)
    p = actions.add_parser("add")
    p.add_argument("path")
    p.add_argument("--branch")
    p.add_argument("--base", help="commit a new worktree starts from")
    p.add_argument("--database")
    p.add_argument("--port", type=int)
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--force", action="store_true", help="rewrite seeded files that already exist")


def selftest():
    import wf2_batch_selftest
    wf2_batch_selftest.main()
