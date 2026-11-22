#!/usr/bin/env python3
"""wf2 parallel work: `slot add`, `batch`, `batch add`, `batch retry` and their resume.

A batch is a list of specs. An order agent says which spec is a task and which an epic, and which
specs must land before another starts; a spec runs in the wave of its level in that graph, or the
open wave if that is later. A wave is a barrier: nothing of wave N+1 starts before wave N merged,
built and moved its tickets.

Specs run on a pool of slots (git worktrees with their own branch, database and port). At a wave's
open every slot that holds nothing unlanded moves to the integration tip. A free slot takes the
wave's next ready spec and keeps it to its end: a task is one `wf2 run --no-ticket`, an epic runs
its subtasks one after another in that slot, each on the previous one's commit, then its drive and
its record commit. The next spec the slot takes starts from that commit, so a slot's specs stack
on its branch, each its own commit.

Once nothing of the wave runs, the wave closes in the orchestrator checkout (the worktree that has
the integration branch checked out): one `git merge` per slot branch, one merge agent for a
conflict and, failing that, the longest clean prefix by spec boundary lands and the rest is parked;
one build of the merged tree when a merge commit made a tree no run built; then the tickets of what
landed. Nothing runs tests on a merged tree: `wf2.py sweep` stays manual.

With `review.tree.enabled` a batch that ends done is read once more as a whole (`tree_review`): one
agent in the orchestrator checkout reads everything landed since the last such review for what no
review of a single diff sees, and writes draft specs. It decides nothing. The driver stays up while
it reads: a `batch add` in that time joins, runs when the review ends, and is reviewed in its turn.

A batch waits for nobody. A question an agent returns is ruled on by a decide agent and the asking
session goes on (`wf2.decide`); every ruling is kept, per unit and in the batch's `decisions.md`. A
run that stopped is resumed by the driver (`batch.auto_retries`), and `batch retry` asks a running
driver to put stopped specs back to run. A spec that stays stopped keeps its slot only while no
spec of the open wave waits for one: then it is shelved, what it built on a parked branch, what its
run left on a rescue ref, and the slot works on.

One driver per repo (`wf2-driver`); `slot-<slot>` covers each process working in a slot and
`orchestrator` each working in the orchestrator checkout; a killed process's live child keeps its
lock taken. All state is the batch's manifest (`items`, `subtasks` for the units, `batch`), saved
on every transition, which is what makes a killed driver recoverable. Whether a spec landed is
always read from git: its tip is an ancestor of the integration tip."""
import contextlib
import glob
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
NOTE_FILES = 40
DRIVER_LOCK = "wf2-driver"
ORCH_LOCK = "orchestrator"
# The tip the last tree review ended on, per integration branch.
TREE_REF = "refs/wf2/tree-reviewed/%s"
MARKERS = "^(<<<<<<<|>>>>>>>) "
CRITERIA_HEAD_RE = re.compile(r"## (?:Success criteria|Sikerkrit)", re.I)
CRITERIA_RE = re.compile(r"^%s.*?$(.*?)(?=^## |\Z)" % CRITERIA_HEAD_RE.pattern, re.M | re.S | re.I)
BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s")
SHARED_LINE_CHARS = 40
TRIM_SECTIONS = 5
TRIM_NOTE_CHARS = 200
SPEC_CHECK = "decompose-check.json"
SEAMS_RE = re.compile(r"^## Seams[^\n]*\n(.*?)(?=^## |\Z)", re.M | re.S)
REUSE_RE = re.compile(r"^\s*[-*]\s*`?reuse\b", re.I)


class GitError(Exception):
    pass


class SlotRefused(Exception):
    """A slot the driver must not move or run in; `why` reads after "slot <name> "."""

    def __init__(self, slot, why):
        super().__init__("%s %s" % (slot["path"], why))
        self.slot, self.why = slot, why


class DirtySlot(SlotRefused):
    def __init__(self, slot, paths):
        super().__init__(slot, "is dirty: %s" % ", ".join(paths[:8]))
        self.paths = paths


GIT_BUSY = re.compile(r"unable to write new[_ ]index file|index\.lock|Unable to create '[^']*\.lock'|could not lock", re.I)
GIT_BUSY_TRIES, GIT_BUSY_WAIT_S = 6, 2


def git(cwd, *args, check=True, env=None):
    """One git call. A failure on a file another process holds for a moment (a scanner, an indexer,
    an editor on the index) is tried again: it is the commonest reason a merge or a pick fails on
    Windows, and nothing about the tree."""
    for attempt in range(GIT_BUSY_TRIES):
        r = subprocess.run(("git", "-c", "core.quotePath=false") + args, cwd=cwd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env, **HIDDEN)
        if r.returncode == 0 or not GIT_BUSY.search(r.stderr or "") or attempt == GIT_BUSY_TRIES - 1:
            break
        time.sleep(GIT_BUSY_WAIT_S * (attempt + 1))
    if check and r.returncode != 0:
        raise GitError("git %s in %s: %s" % (" ".join(args[:3]), cwd, (r.stderr or r.stdout).strip()[-400:]))
    return r


def out(cwd, *args):
    return git(cwd, *args).stdout.strip()


def out_env(cwd, env, *args):
    return git(cwd, *args, env=env).stdout.strip()


def lines_of(cwd, *args):
    return [ln for ln in git(cwd, *args, check=False).stdout.splitlines() if ln]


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
    """Compile `gate.dirty_exempt`: globs of paths a checkout may carry dirty, for a gate that writes
    files the project cannot ignore."""
    DIRTY_EXEMPT[:] = [core.kb_retrieve.glob_to_re(g) for g in cfg["gate"].get("dirty_exempt") or []]


def exempt(path):
    """Run bookkeeping and the configured exempt globs: never dirt, never staged, never deleted."""
    return path.startswith(".claude/wf/") or any(rx.search(path) for rx in DIRTY_EXEMPT)


def dirty_paths(path, untracked=True):
    """The pool's dirt rule: anything git reports dirties a checkout, `exempt` paths excepted. A dirty
    tree would otherwise ride into the next run's gate and commit."""
    lines = git(path, "status", "--porcelain", "-uall" if untracked else "--untracked-files=no").stdout.splitlines()
    return [p for p in core.wf_tree.paths_of(lines) if not exempt(p)]


def file_digests(top):
    """{relative path: content digest} of every file under `top`."""
    out = {}
    for d, _, names in os.walk(top):
        for n in names:
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                out[fwd(os.path.relpath(p, top))] = hashlib.sha1(f.read()).hexdigest()
    return out


def draft_fence(out_rel, date, had):
    """The tree review's edit fence: a new `<out>/<date>-<slug>.md` and nothing else. The out dir
    also holds the user's specs, and one written the same day has a draft's name, so the names the
    dir held before the review are refused, whatever their case."""
    taken = "|".join(re.escape(f) for f in sorted(had) if f.startswith(date + "-"))
    return r"^%s/%s%s-[^/]+\.md$" % (re.escape(out_rel), "(?!(?i:%s)$)" % taken if taken else "", re.escape(date))


def untracked_files(path):
    return lines_of(path, "ls-files", "--others", "--exclude-standard")


def section_items(text, name, heading="## %s"):
    """The `- ` lines under the line that is `heading % name`, up to the next line that is not one."""
    items, inside = [], False
    for ln in (text or "").splitlines():
        if ln.strip() == heading % name:
            inside = True
        elif inside and ln.startswith("- "):
            if ln[2:].strip().lower() not in ("", "none", "(none)"):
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


def checkout_of(root, branch):
    return next((p for p, br in worktrees(root) if br == branch), None)


def slot_name(path):
    return re.sub(r"[^A-Za-z0-9_-]", "_", os.path.basename(os.path.normpath(path)))


def slot_from_def(d, root):
    path = os.path.abspath(os.path.join(root, d["path"]))
    name = slot_name(path)
    return {"name": name, "path": fwd(path), "branch": d.get("branch") or "slot/" + name,
            "lease": None, "out": None, "stack": [], "head": None}


def slot_lock(slot):
    return "slot-" + slot["name"]


def contained(root, sha, ref):
    return git(root, "merge-base", "--is-ancestor", sha, ref, check=False).returncode == 0


def guard_refs(root, integration):
    """The branches a commit is safe on: the integration branch and every parked branch."""
    return [integration] + lines_of(root, "for-each-ref", "--format=%(refname)", "refs/heads/parked/")


def unmerged_tip(slot, refs, root, keep=()):
    """A commit a move of this slot would leave on no branch: its branch tip or detached HEAD, when
    none of `refs` contains it and it is not one of `keep`, the batch's own commits."""
    tips = []
    r = git(root, "rev-parse", "--verify", "-q", "refs/heads/" + slot["branch"], check=False)
    if r.returncode == 0:
        tips.append(r.stdout.strip())
    if os.path.isdir(slot["path"]) and git(slot["path"], "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
        tips.append(out(slot["path"], "rev-parse", "HEAD"))
    for tip in tips:
        if tip in keep or any(contained(root, tip, ref) for ref in refs):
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
    out; `checkout -B` is the same move for the worktree that holds it."""
    dirt = dirty_paths(slot["path"])
    if dirt:
        raise DirtySlot(slot, dirt)
    git(slot["path"], "checkout", "-q", "-B", slot["branch"], sha)


def conflicted(path):
    return git(path, "diff", "--name-only", "--diff-filter=U").stdout.split("\n")[:-1]


def merge_head(path):
    r = git(path, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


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
        areas = s.get("areas", [])
        if not isinstance(areas, list) or not all(isinstance(a, str) for a in areas):
            errors.append("subtask %d has areas %s" % (s["n"], areas))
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


def load_graph(run_dir):
    """(graph, errors) of the run dir's graph.json; the graph is None when it does not parse."""
    try:
        with open(os.path.join(run_dir, "graph.json"), encoding="utf-8") as f:
            graph = json.load(f)
    except (OSError, ValueError) as e:
        return None, ["graph.json does not parse: %s" % e]
    return graph, graph_errors(graph, run_dir)


def squeeze(text):
    return " ".join(text.split())


def criteria_bullets(text):
    """The bullets of a spec's success criteria, each with its wrapped lines, whitespace squeezed."""
    m = CRITERIA_RE.search(text)
    bullets, cur = [], None
    for ln in (m.group(1) if m else "").splitlines():
        if BULLET_RE.match(ln):
            cur = [ln]
            bullets.append(cur)
        elif not ln.strip() or ln.startswith("#"):
            cur = None
        elif cur is not None:
            cur.append(ln)
    return [squeeze(" ".join(b)) for b in bullets]


def spec_sections(text):
    """A spec's `## ` and `### ` sections in order: heading, 1-based start line, body lines, and
    whether it belongs to the success criteria."""
    found, cur, criteria = [], None, False
    for i, ln in enumerate(text.splitlines(), 1):
        if re.match(r"#{2,3} ", ln):
            if ln.startswith("## "):
                criteria = bool(CRITERIA_HEAD_RE.match(ln))
            cur = {"heading": ln.strip(), "start": i, "body": [], "criteria": criteria}
            found.append(cur)
        elif cur is not None:
            cur["body"].append(ln)
    return found


def seam_lines(text):
    """The bullets of a spec's `## Seams` section."""
    m = SEAMS_RE.search(text)
    return [ln for ln in (m.group(1) if m else "").splitlines() if BULLET_RE.match(ln)]


def seam_paths(text):
    """The repo path of each `## Seams` line that names one."""
    hits = (re.search(r"[\w.\-]+(?:[/\\][\w.\-]+)+", ln) for ln in seam_lines(text))
    return [h.group(0).rstrip(".") for h in hits if h]


def spec_report(graph, run_dir, root="."):
    """What a decompose made of its epic, read from the specs alone. `ratio`: the subtask specs'
    bytes over the epic's. `shared`: the epic sections, criteria aside, that sit nearly whole (80%
    of their long lines) in more than half of the subtask specs, largest first. `lost`: epic
    criteria no subtask spec carries verbatim, wrapping aside. `seams_missing`: per subtask, the
    `## Seams` paths the checkout at `root` does not have. `shared_share`: what an average subtask
    spec carries of the epic on top of an even slice of it, which unlike the ratio does not grow
    with the number of subtasks. `sizes`: per subtask its spec bytes, the areas its graph entry
    declares and its seams, the `reuse` lines apart from the ones it extends."""
    def read(rel):
        with open(os.path.join(run_dir, rel), encoding="utf-8", errors="replace") as f:
            return f.read()
    epic = read("spec.md")
    subs = {s["n"]: read(s["spec"]) for s in graph["subtasks"]}
    epic_bytes = len(epic.encode("utf-8"))
    sub_bytes = sum(len(t.encode("utf-8")) for t in subs.values())
    have = [{ln.strip() for ln in t.splitlines()} for t in subs.values()]
    shared = []
    for sec in (x for x in spec_sections(epic) if not x["criteria"]):
        long_lines = [ln.strip() for ln in sec["body"] if len(ln.strip()) >= SHARED_LINE_CHARS]
        common = sum(1 for ln in long_lines if sum(ln in h for h in have) * 2 > len(have))
        if long_lines and common >= 0.8 * len(long_lines):
            shared.append({"heading": sec["heading"], "lines": "%d-%d" % (sec["start"], sec["start"] + len(sec["body"])),
                           "bytes": len("\n".join(sec["body"]).encode("utf-8"))})
    flat = [squeeze(t) for t in subs.values()]
    missing = {str(n): gone for n, gone in ((n, [q for q in seam_paths(t) if not os.path.exists(os.path.join(root, q))])
                                            for n, t in subs.items()) if gone}
    ratio = sub_bytes / max(epic_bytes, 1)
    sizes = {}
    for s in graph["subtasks"]:
        seams = seam_lines(subs[s["n"]])
        reuse = sum(1 for ln in seams if REUSE_RE.match(ln))
        sizes[str(s["n"])] = {"bytes": len(subs[s["n"]].encode("utf-8")), "areas": sorted(set(s.get("areas", []))),
                              "seams": len(seams) - reuse, "reuse": reuse}
    return {"epic_bytes": epic_bytes, "subtask_bytes": sub_bytes, "ratio": round(ratio, 2),
            "shared_share": round((ratio - 1) / (len(subs) - 1), 2) if len(subs) > 1 else 0.0, "sizes": sizes,
            "shared": sorted(shared, key=lambda x: -x["bytes"]),
            "lost": [c for c in dict.fromkeys(criteria_bullets(epic)) if not any(c in f for f in flat)],
            "seams_missing": missing}


def oversized(report, sizing):
    """The subtasks over the project's size limits, each with why, in subtask order."""
    big = []
    for n, size in sorted(report["sizes"].items(), key=lambda kv: int(kv[0])):
        why = []
        if sizing["areas"] and len(size["areas"]) > sizing["max_areas"]:
            why.append("%d areas (%s), over %d" % (len(size["areas"]), ", ".join(size["areas"]), sizing["max_areas"]))
        if size["seams"] > sizing["max_seams"]:
            why.append("%d `extend` seams, over %d" % (size["seams"], sizing["max_seams"]))
        if why:
            big.append({"n": int(n), "why": "; ".join(why)})
    return big


def sizing_text(sizing):
    """The size limits of a subtask as the decompose prompts state them."""
    seams = "at most %d `extend` seams" % sizing["max_seams"]
    if not sizing["areas"]:
        return "A subtask has %s." % seams
    areas = "; ".join("`%s` (%s)" % (k, v) for k, v in sizing["areas"].items())
    return ("A subtask works in at most %d of these areas and has %s: %s. What a change in one area drags along "
            "elsewhere (a caption, a registration) is not a second area. Name its areas in its `graph.json` entry: "
            "`\"areas\": [...]`." % (sizing["max_areas"], seams, areas))


def spec_notes(report):
    """What the first specs got wrong beside their size, for the follow-up prompt."""
    notes = []
    if report["lost"]:
        notes += ["These epic criteria are in no subtask spec word for word. Where you reworded or split one on purpose, "
                  "leave it; give any you dropped to the subtask that owns it:", ""]
        notes += [BULLET_RE.sub("- ", c, 1)[:TRIM_NOTE_CHARS] for c in report["lost"]] + [""]
    if report["seams_missing"]:
        notes += ["These `## Seams` paths do not exist in the checkout; correct or drop each one that no earlier "
                  "subtask creates:", ""]
        notes += ["- subtask %s: %s" % (n, ", ".join(paths)) for n, paths in sorted(report["seams_missing"].items())] + [""]
    return "\n".join(notes + [""]) if notes else ""


def shared_list(report):
    return "\n".join("- `%s`: epic lines %s, %d KB" % (x["heading"], x["lines"], round(x["bytes"] / 1000))
                     for x in report["shared"][:TRIM_SECTIONS])


def trim_prompt(report, run_dir, max_shared):
    """The follow-up a decompose session gets when its specs came out too large."""
    return core.prompt_text("decompose-trim.md", run_dir=run_dir, share=round(report["shared_share"] * 100),
                            max_share=round(max_shared * 100), sub_kb=round(report["subtask_bytes"] / 1000),
                            shared=shared_list(report) or "- (no single section; the extracts are too wide throughout)",
                            epic_kb=round(report["epic_bytes"] / 1000), subtasks=len(report["sizes"]),
                            notes=spec_notes(report))


def split_prompt(report, run_dir, big, sizing, fat):
    """The follow-up a decompose session gets when subtasks came out too wide. `fat`: the specs are
    over the shared share as well, so the one follow-up carries the trim too."""
    notes = spec_notes(report)
    if fat and report["shared"]:
        notes = "\n".join(["While you rewrite, cut these epic sections, which sit nearly whole in more than half of the "
                           "specs, to each subtask's own items:", "", shared_list(report), "", ""]) + notes
    return core.prompt_text("decompose-split.md", run_dir=run_dir, notes=notes, sizing=sizing_text(sizing),
                            big="\n".join("- subtask %d: %s" % (b["n"], b["why"]) for b in big))


def plan_errors(plan, specs, known):
    """Why the order agent's plan.json cannot run, or an empty list. Every spec of `specs` once, kind
    task or epic, `after` naming specs of the plan or ids in `known`, no cycles."""
    rows = plan.get("specs") if isinstance(plan, dict) else None
    if not isinstance(rows, list):
        return ["no specs list"]
    named = [r.get("spec") for r in rows if isinstance(r, dict)]
    errors = []
    if sorted(named) != sorted(specs):
        errors.append("it must name each of %s once, it named %s" % (specs, named))
    for r in rows:
        if r.get("kind") not in ("task", "epic"):
            errors.append("%s has kind %s" % (r.get("spec"), r.get("kind")))
        bad = [a for a in r.get("after", []) if a not in specs and a not in known]
        if bad:
            errors.append("%s comes after unknown %s" % (r.get("spec"), bad))
    if errors:
        return errors
    done, left = set(known), {r["spec"]: set(r.get("after", [])) for r in rows}
    while left:
        free = [s for s, deps in left.items() if deps <= done]
        if not free:
            return ["a cycle among %s" % sorted(left)]
        done.update(free)
        for s in free:
            del left[s]
    return []


class Batch:
    """One batch: its specs (`items`), their units (`subtasks`), the slot pool (`batch.slots`) and the
    open wave (`batch.wave`, `wave_stage`, `wave_base`). `jobs` holds the threads at work, keyed
    `i<k>` for a spec's turn in its slot, `d<k>` for an epic's decompose, `order`, `wave`."""

    def __init__(self, cfg, run_dir, m, root, retry=False):
        self.cfg, self.run_dir, self.m, self.root, self.retry = cfg, fwd(run_dir), m, root, retry
        self.b = m["batch"]
        self.mu = threading.RLock()
        self.wake = threading.Event()
        self.jobs = {}

    # ------------------------------------------------------------ bookkeeping
    @property
    def subs(self):
        return self.m["subtasks"]

    @property
    def items(self):
        return self.m["items"]

    def item_of(self, sub):
        return next(i for i in self.items if i["k"] == sub["item"])

    def item_k(self, k):
        return next((i for i in self.items if i["k"] == k), None)

    def units_of(self, item):
        return [s for s in self.subs if s["item"] == item["k"]]

    def topo_units(self, item):
        """The epic's units in the order they run: deps first, then by `n`."""
        units = sorted(self.units_of(item), key=lambda s: s["n"])
        done, order = set(), []
        while len(order) < len(units):
            nxt = next(u for u in units if u["n"] not in done and all(d in done for d in u["deps"]))
            order.append(nxt)
            done.add(nxt["n"])
        return order

    def label(self, sub):
        return sub.get("id") or "unit %d" % sub["n"]

    def slot_named(self, name):
        return next(s for s in self.b["slots"] if s["name"] == name)

    def save(self):
        with self.mu:
            wf_manifest.save(self.run_dir, self.m)

    def set(self, obj, **kw):
        with self.mu:
            obj.update(kw)
            self.save()

    def say(self, line):
        with self.mu:
            print("wf2 batch: %s" % line, flush=True)

    def halt(self, why):
        with self.mu:
            self.say("halted: %s" % why)
            if not self.b.get("halted"):
                self.b["halted"] = why
            self.save()

    def tip(self):
        return out(self.root, "rev-parse", "refs/heads/" + self.b["integration"])

    def checkout(self):
        """The orchestrator checkout: the worktree that has the integration branch checked out."""
        co = checkout_of(self.root, self.b["integration"])
        if not co:
            raise GitError("the integration branch %s is checked out in no worktree" % self.b["integration"])
        return co

    def phase(self, phase, status, started, run_dir=None, **kw):
        """A phase record on the batch's manifest, or on an epic's own (`run_dir`)."""
        with self.mu:
            m = wf_manifest.load(run_dir) if run_dir else self.m
            attempt = sum(1 for p in m["phases"] if p["phase"] == phase) + 1
            m["phases"].append(dict({"phase": phase, "attempt": attempt, "status": status, "agent_tokens": None,
                                     "artifact": None, "started": started, "ended": wf_manifest.now()}, **kw))
            if run_dir:
                wf_manifest.save(run_dir, m)
            else:
                self.save()

    # ------------------------------------------------------------ state
    def state(self, item):
        """pending, active, finished (built or recorded, waiting for the wave merge), landed (on the
        integration branch, ticket not moved yet), done, dead (stopped, parked or failed) or skipped."""
        st = item["status"]
        if st in ("pending", "skipped"):
            return st
        if st in ("failed", "stopped"):
            return "dead"
        units = self.units_of(item)
        if item["kind"] == "task":
            s = units[0]["status"] if units else "pending"
            if s == "closed":
                return "done"
            if s in ("landed", "ticket_failed"):
                return "landed"
            if s == "built":
                return "finished"
            return "dead" if s in ("stopped", "parked") else "active"
        stage = item.get("stage")
        if stage == "done":
            return "done"
        if stage == "landed":
            return "landed"
        if any(u["status"] in ("stopped", "parked") for u in units):
            return "dead"
        return "finished" if stage == "recorded" else "active"

    def prereqs(self, item):
        return [i for i in self.items if i["k"] in item.get("after", [])]

    def cascade(self):
        """A spec whose prerequisite is dead or skipped will not run: skipped, transitively."""
        changed = True
        while changed:
            changed = False
            for item in self.items:
                bad = [p for p in self.prereqs(item) if self.state(p) in ("dead", "skipped")]
                if item["status"] == "pending" and bad:
                    item.update(status="skipped", stop="needs %s" % ", ".join(p["id"] for p in bad))
                    changed = True
        self.save()

    def known_commits(self):
        return {s["commit"] for s in self.subs if s.get("commit")} | {i["tip"] for i in self.items if i.get("tip")}

    # ------------------------------------------------------------ the pool
    def lease(self, slot, owner):
        """`owner` (`i<k>`) has the slot until `release`."""
        with self.mu:
            slot.update(lease=owner, leased_at=time.time())
            self.save()

    def release(self, slot, owner=None):
        with self.mu:
            if slot.get("lease") is None or (owner is not None and slot["lease"] != owner):
                return
            slot["busy_s"] = round(slot.get("busy_s", 0) + time.time() - (slot.get("leased_at") or time.time()))
            slot.update(lease=None, leased_at=None)
            self.save()
        self.wake.set()

    def drop(self, slot, why):
        """Take a slot out of the pool; the batch goes on with the rest."""
        with self.mu:
            slot["out"] = why
            self.save()
        self.say("slot %s leaves the pool: %s" % (slot["name"], why))

    def pinned(self, slot):
        """Leased by a spec with no live job: a stopped spec keeps it for its resume."""
        return slot.get("lease") is not None and slot["lease"] not in self.jobs

    def on_wave(self, slot):
        return bool(slot.get("head")) and bool(self.b.get("wave_base")) and contained(self.root, self.b["wave_base"], slot["head"])

    def free_slots(self):
        """Slots a spec of the open wave may lease, within the cap. A pinned slot holds no work, so it
        does not count against the cap; a slot behind the wave takes nothing until the next wave."""
        with self.mu:
            used = sum(1 for s in self.b["slots"] if s.get("lease") is not None and not self.pinned(s))
            room = max(0, self.b["cap"] - used)
            return [s for s in self.b["slots"] if s.get("lease") is None and not s.get("out") and self.on_wave(s)][:room]

    def pool_left(self):
        return [s for s in self.b["slots"] if not s.get("out")]

    def move(self, slot, sha):
        """`move_slot`, refused when the branch holds a commit that would end up on no branch."""
        tip = unmerged_tip(slot, guard_refs(self.root, self.b["integration"]) + [sha], self.root, self.known_commits())
        if tip:
            raise SlotRefused(slot, "holds %s on %s, which is not on %s" % (tip[:8], slot["branch"], self.b["integration"]))
        move_slot(slot, sha)
        with self.mu:
            slot["head"] = out(slot["path"], "rev-parse", "HEAD")
            self.save()

    def prune(self, slot):
        """The slot's stack without what landed or left it."""
        with self.mu:
            keep = []
            for k in slot.get("stack", []):
                item = self.item_k(k)
                if item and item.get("slot") == slot["name"] and self.state(item) not in ("landed", "done"):
                    keep.append(k)
            slot["stack"] = keep
            self.save()

    def align(self, slot, sha):
        """Move a slot that holds nothing unlanded to `sha`; one that refuses leaves the pool."""
        self.prune(slot)
        if slot.get("lease") is not None or slot.get("out") or slot["stack"]:
            return
        try:
            self.move(slot, sha)
        except SlotRefused as e:
            self.drop(slot, e.why)
        except GitError as e:
            self.drop(slot, "cannot move: %s" % e)

    # ------------------------------------------------------------ one run
    def shipped_files(self, slot, dep):
        """The files a finished subtask's commit touched, its own record left out: where the next
        subtask finds what it builds on without searching for it."""
        if not dep.get("commit"):
            return []
        r = git(slot["path"], "show", "--name-only", "--format=", dep["commit"], check=False)
        record = (dep.get("record") or "").replace("\\", "/").rstrip("/") + "/"
        files = [p for p in r.stdout.splitlines() if p.strip() and not (len(record) > 1 and p.startswith(record))]
        return files[:NOTE_FILES] + (["and %d more" % (len(files) - NOTE_FILES)] if len(files) > NOTE_FILES else [])

    def commit_size(self, slot, sub):
        """(files, lines) a built subtask's commit changed, its own record left out; (None, None)
        when it has no commit to read."""
        r = git(slot["path"], "show", "--numstat", "--format=", sub["commit"], check=False) if sub.get("commit") else None
        if r is None or r.returncode != 0:
            return None, None
        record = (sub.get("record") or "").replace("\\", "/").rstrip("/") + "/"
        rows = [ln.split("\t") for ln in r.stdout.splitlines() if ln.count("\t") >= 2]
        rows = [x for x in rows if not (len(record) > 1 and x[2].startswith(record))]
        return len(rows), sum(int(v) for x in rows for v in x[:2] if v.isdigit())

    def write_notes(self, slot, sub):
        """Slot rules and what the prerequisites actually shipped, for the run's brief."""
        parts = ["## Parallel slot", "",
                 "You work in `%s` on branch `%s`; other agents work in other worktrees at the same time, and "
                 "the driver merges your branch when the wave ends. Never switch, rebase, reset, merge or push "
                 "this branch, and never touch another worktree." % (slot["path"], slot["branch"]), ""]
        if self.drives_at_end(self.item_of(sub)):
            parts += ["## Browser drive", "",
                      "Run no browser drive in this subtask unless the brief marks `drive:`. One drive runs on this "
                      "slot's tree when the epic ends, from the `manual:` lines the subtasks return. Write each UI "
                      "behaviour no test can decide there, as a check a screenshot or a driven step can settle: name "
                      "the screen, the record and what must show.", ""]
        if sub.get("epic"):
            parts += ["## Epic spec", "",
                      "`%s` is the epic this subtask was cut from; open a section of it only when this spec refers to "
                      "something it does not define." % fwd(os.path.abspath(os.path.join(self.item_of(sub)["run_dir"], "spec.md"))), ""]
        earlier = [(s, d) for s in self.units_of(self.item_of(sub)) if s is not sub for d in s.get("decisions") or []]
        if earlier:
            parts += ["## Rulings made earlier in this epic", "",
                      "Decided in the user's place while other subtasks of this epic ran. Each stands here too: where "
                      "the same question comes up, follow the ruling and do not ask it again.", ""]
            parts += ["- %s (subtask %s). Ruling: %s Do: %s" % (d["question"].splitlines()[0][:300], s.get("local", s["n"]), d["choice"],
                                                              d.get("instruction") or "") for s, d in earlier] + [""]
        deps = [s for s in self.subs if s["n"] in sub.get("deps", [])]
        lines = []
        for dep in deps:
            r = git(slot["path"], "show", "HEAD:%s/summary.md" % dep.get("record"), check=False)
            text = r.stdout if r.returncode == 0 else "(no summary was recorded)"
            lines += ["### %d: %s" % (dep.get("local", dep["n"]), dep.get("title")), "", text.strip()[:SUMMARY_NOTE_BYTES], ""]
            files = self.shipped_files(slot, dep)
            if files:
                lines += ["Files it changed: " + ", ".join(files), ""]
        if lines:
            parts += ["## Upstream delivery notes", "",
                      "What the subtasks this one depends on actually shipped. Where a note contradicts this "
                      "spec's prerequisite text, the note is right; confirm against the code.", ""] + lines
        path = os.path.join(self.run_dir, "notes-%s.txt" % sub["id"])
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        return fwd(path)

    def keep_rulings(self, where, adir, rulings):
        """Rulings a batch-level agent (decompose, merge) was given: on the batch's manifest and in
        its decisions file."""
        made = rulings.get("decisions") or []
        if not made:
            return
        with self.mu:
            self.b.setdefault("rulings", []).append({"where": where, "file": fwd(os.path.join(adir, core.DECISIONS)),
                                                     "decisions": [core.decision_brief(d) for d in made]})
            self.save()
        self.write_decisions()

    def unit_decisions(self, slot, sub):
        """Copy what the unit's run decided to the batch: the lines on its manifest entry, the full
        text beside the batch's manifest. The run dir of a stopped run and the record of a closed one
        both carry it."""
        for rel in (sub.get("record"), sub.get("run_dir")):
            src = os.path.join(slot["path"], rel or "-", core.DECISIONS)
            if not os.path.isfile(src):
                continue
            with contextlib.suppress(OSError, ValueError):
                made = wf_manifest.load(os.path.dirname(src)).get("decisions") or []
                shutil.copyfile(src, os.path.join(self.run_dir, "decisions-%s.md" % sub["id"]))
                self.set(sub, decisions=made)
                self.write_decisions()
            return

    def write_decisions(self):
        """`decisions.md` of the batch: every ruling made in the user's place, by unit, in full."""
        with self.mu:
            parts = ["# Decisions made without the user", "",
                     "Each ruling was made by a decide agent (or the fixed fallback) so that no slot waits on a person. "
                     "Read them, and reverse one by its `Switch back` line.", ""]
            for r in self.b.get("rulings", []):
                parts += ["# %s" % r["where"], ""]
                with contextlib.suppress(OSError):
                    with open(r["file"], encoding="utf-8") as f:
                        parts += [f.read().split("\n", 1)[-1].strip(), ""]
            for s in self.subs:
                src = os.path.join(self.run_dir, "decisions-%s.md" % s.get("id"))
                if s.get("decisions") and os.path.isfile(src):
                    with open(src, encoding="utf-8") as f:
                        parts += ["# %s" % self.label(s), "", f.read().split("\n", 1)[-1].strip(), ""]
            if len(parts) > 4:
                with open(os.path.join(self.run_dir, core.DECISIONS), "w", encoding="utf-8") as f:
                    f.write("\n".join(parts))

    def decision_count(self):
        return sum(len(r["decisions"]) for r in self.b.get("rulings", [])) + sum(len(s.get("decisions") or []) for s in self.subs)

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
            prefix = self.item_of(sub).get("prefix")
            if sub.get("epic") and prefix:
                argv += ["--prefix", prefix]
            if sub.get("seed") and git(self.root, "rev-parse", "--verify", "-q", sub["seed"] + "^{commit}", check=False).returncode == 0:
                argv += ["--seed", sub["seed"], "--seed-why", (sub.get("seed_why") or "it left no reason")[:300]]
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
        """The run's own gates queued for gate.lock; that wait is on its manifest."""
        with contextlib.suppress(OSError, ValueError, KeyError):
            phases = wf_manifest.load(os.path.join(slot["path"], sub["record"]))["phases"]
            waited = sum(p.get("queue_wait_s") or 0 for p in phases if p["phase"] == "gate")
            with self.mu:
                slot["run_gate_wait_s"] = round(slot.get("run_gate_wait_s", 0) + waited, 1)
                self.save()

    def after_run(self, slot, sub):
        """Record how the slot's run ended. True when it built; the caller decides about the lease.
        A stopped run that left nothing in the slot clears the unit's `slot`."""
        kind, detail = self.classify(slot, sub)
        sub.pop("retry", None)
        if kind == "built":
            with self.mu:
                sub.update(status="built", commit=detail, record=self.closed_record(slot, sub, detail), stop=None)
                slot["head"] = detail
                self.save()
            self.unit_decisions(slot, sub)
            self.collect_lessons(slot)
            self.count_run_gate_wait(slot, sub)
            self.say("%s built %s" % (self.label(sub), detail[:8]))
            return True
        if kind in ("dirty", "foreign"):
            self.set(sub, status="stopped", run_status=None, stop="the run ended with an unexplained tree (%s)" % detail)
            self.say("%s stopped: %s" % (self.label(sub), sub["stop"]))
            return False
        status = kind if kind in RUN_STOPPED else "crashed"
        self.set(sub, status="stopped", run_status=status, stop=self.stop_reason(sub))
        self.unit_decisions(slot, sub)
        if kind == "absent" and not dirty_paths(slot["path"]):
            self.set(sub, slot=None)
        self.say("%s stopped (%s): %s" % (self.label(sub), status, sub["stop"]))
        return False

    def check_slot(self, slot):
        """A run starts only from the HEAD the driver left in a clean slot."""
        head = out(slot["path"], "rev-parse", "HEAD")
        if head != slot.get("head"):
            raise SlotRefused(slot, "is at %s, not at %s where the driver left it" % (head[:8], (slot.get("head") or "-")[:8]))
        dirt = dirty_paths(slot["path"])
        if dirt:
            raise DirtySlot(slot, dirt)
        return head

    def start_run(self, slot, sub):
        # A base left from an earlier try would read another run's commit as this run's after a kill.
        self.set(sub, base=None)
        head = self.check_slot(slot)
        self.set(sub, status="running", base=head, slot=slot["name"], stop=None)
        self.run_child(slot, sub, resume=False)
        return self.after_run(slot, sub)

    def wait_slot(self, slot, who):
        """Wait out a process of a dead driver that still works in the slot."""
        if core.held(slot_lock(slot)):
            self.say("%s waits for pid %s still working in %s" % (who, ", ".join(map(str, core.lock_pids(slot_lock(slot)))), slot["name"]))
        with core.lock(slot_lock(slot)):
            pass

    def recover_sub(self, slot, sub):
        """What a dead driver left of a run. Waits out a run that outlived it, then picks up from the
        slot's HEAD and the run's manifest. True when it built."""
        self.wait_slot(slot, self.label(sub))
        status = sub["status"]
        kind, _ = self.classify(slot, sub)
        if kind in ("built", "dirty", "foreign"):
            return self.after_run(slot, sub)
        if not (self.retry or sub.get("retry")):
            if status == "stopped":
                return False
            if kind in RUN_STOPPED:
                return self.after_run(slot, sub)
        if kind == "absent":
            if dirty_paths(slot["path"]):
                return self.after_run(slot, sub)
            return self.start_run(slot, sub)
        self.set(sub, status="running", stop=None)
        self.run_child(slot, sub, resume=True)
        return self.after_run(slot, sub)

    def run_unit(self, slot, sub):
        """One unit to its commit. A run that stopped on something a second try can get past is
        resumed by the driver, `batch.auto_retries` times, before the unit counts as stopped."""
        if sub["status"] in ("built", "landed", "closed"):
            return True
        built = self.start_run(slot, sub) if sub["status"] == "pending" else self.recover_sub(slot, sub)
        tries = 0
        while not built and tries < self.cfg["batch"]["auto_retries"] and self.retryable(slot, sub) and not self.b.get("halted"):
            tries += 1
            self.say("%s: the driver resumes it, try %d of %d" % (self.label(sub), tries, self.cfg["batch"]["auto_retries"]))
            time.sleep(self.cfg["batch"]["retry_wait_s"])
            self.set(sub, status="running", stop=None, auto_retries=sub.get("auto_retries", 0) + 1)
            self.run_child(slot, sub, resume=True)
            built = self.after_run(slot, sub)
        return built

    def retryable(self, slot, sub):
        """Whether resuming the stopped run can end differently: it left a state to resume, and it
        did not stop on something only a person or a spec change can lift (`Stop.retry`). A run
        that died keeps no such verdict and is resumed."""
        if sub["status"] != "stopped" or sub.get("run_status") not in ("capped", "crashed"):
            return False
        try:
            st = core.load_state(os.path.join(slot["path"], sub.get("run_dir") or "-"))
        except (OSError, ValueError):
            return False
        return (st.get("stop") or {}).get("retry", True)

    # ------------------------------------------------------------ a spec's turn in its slot
    def keeps_slot(self, item, slot):
        """Whether a stopped spec keeps its slot: its run left state there, or it is an epic with a
        built subtask (a half-done epic never lands and never loses its slot)."""
        units = self.units_of(item)
        if any(u["status"] == "stopped" and u.get("slot") == slot["name"] for u in units):
            return True
        return item["kind"] == "epic" and (any(u["status"] == "built" for u in units) or item["status"] == "stopped")

    def leave_slot(self, item, slot):
        with self.mu:
            item["slot"] = None
            if item["k"] in slot.get("stack", []):
                slot["stack"].remove(item["k"])
            self.save()

    def item_job(self, slot, item):
        """The slot's whole turn for one spec: its run (a task) or its subtasks in order, its drive and
        its record commit (an epic). The first subtask that does not build ends the epic's turn."""
        owner = "i%d" % item["k"]
        keep, here = False, True
        try:
            self.wait_slot(slot, item["id"])
            if item["kind"] == "task":
                built = self.run_unit(slot, self.units_of(item)[0])
            else:
                # An epic whose shelved work did not come back holds nothing in this slot.
                here = self.restore(slot, item)
                built = here and all(self.run_unit(slot, u) for u in self.topo_units(item)) and self.epic_tail(item, slot)
            if built:
                head = out(slot["path"], "rev-parse", "HEAD")
                with self.mu:
                    item["tip"] = slot["head"] = head
                    self.save()
                self.say("%s finished at %s in %s" % (item["id"], head[:8], slot["name"]))
            else:
                keep = here and self.keeps_slot(item, slot)
                if not keep:
                    self.leave_slot(item, slot)
        except SlotRefused as e:
            units = self.units_of(item)
            if item["kind"] == "epic" and any(u["status"] == "built" for u in units):
                u = next(u for u in self.topo_units(item) if u["status"] not in ("built", "landed", "closed"))
                self.set(u, status="stopped", stop="slot %s %s" % (slot["name"], e.why), slot=slot["name"])
                keep = True
            else:
                for u in units:
                    if u["status"] in ("running", "pending", "stopped"):
                        self.set(u, status="pending", base=None, slot=None, stop=None)
                if item["kind"] == "task":
                    self.set(item, status="pending")
                self.leave_slot(item, slot)
            self.drop(slot, e.why)
        finally:
            if not keep:
                self.release(slot, owner)
            with self.mu:
                self.cascade()

    # ------------------------------------------------------------ a stopped spec gives its slot up
    def yield_slots(self):
        """A slot held by a stopped spec goes to a spec that waits for one. Holding it is free while
        nothing waits, and keeps the stopped run where a resume continues it; once a spec of the open
        wave could run there, the stopped one is shelved instead. True when a slot came free."""
        with self.mu:
            if not self.cfg["batch"]["yield"] or self.b.get("wave_stage") != "running" or not self.queue():
                return False
            used = sum(1 for s in self.b["slots"] if s.get("lease") is not None and not self.pinned(s))
            if used >= self.b["cap"] or any(s.get("lease") is None and not s.get("out") and self.on_wave(s) for s in self.b["slots"]):
                return False
            for slot in self.b["slots"]:
                item = self.item_k(int(slot["lease"][1:])) if self.pinned(slot) and str(slot["lease"]).startswith("i") else None
                if item and not slot.get("out") and not slot.get("unshelvable") and self.shelve(slot, item):
                    return True
            return False

    def shelve(self, slot, item):
        """Take a stopped spec out of its slot: the subtasks it built go to a parked branch, what its
        stopped run left in the tree to a rescue ref, that run's dir aside, and the slot back to the
        commit the spec started from. `--retry` (or `batch retry`) runs the spec again in any slot, an
        epic on top of what it built. False, with the slot left as it is, when that cannot be done
        safely; the slot is then not tried again."""
        path, units = slot["path"], self.units_of(item)
        # A spec dispatched by an older driver has no `slot_base`: its first unit started from the same commit.
        order = self.topo_units(item) if item["kind"] == "epic" else units
        base = item.get("slot_base") or next((u["base"] for u in order if u.get("base")), None)
        try:
            if not base or core.held(slot_lock(slot)):
                raise GitError("it is not known where the spec started, or a process still works in the slot")
            head = out(path, "rev-parse", "HEAD")
            commits = lines_of(path, "rev-list", "%s..%s" % (base, head))
            own = {u["commit"] for u in units if u["status"] == "built" and u.get("commit")} | set(item.get("restore_commits") or [])
            if not contained(self.root, base, head) or set(commits) - own:
                raise GitError("its history since %s is not the spec's own" % base[:8])
            runs = [os.path.join(path, u["run_dir"]) for u in units
                    if u["status"] not in ("built", "landed", "closed") and os.path.isdir(os.path.join(path, u.get("run_dir") or "-"))]
            for rd in runs:
                core.stop_test_run(rd)
            ref = self.rescue(path, slot["name"], "the stopped %s" % item["id"]) if dirty_paths(path) else None
            branch = free_branch(self.root, "parked/%s" % item["id"], head) if commits else None
            moved = self.set_aside(runs)
            try:
                git(path, "reset", "-q", "--hard")
                git(path, "clean", "-fdq", "-e", ".claude/wf/")
                git(path, "checkout", "-q", "-B", slot["branch"], base)
            except GitError:
                for rd, to in moved:
                    with contextlib.suppress(OSError):
                        os.replace(to, rd)
                raise
        except GitError as e:
            self.set(slot, unshelvable=str(e)[-200:])
            self.say("slot %s stays with the stopped %s: %s" % (slot["name"], item["id"], e))
            return False
        aside = [fwd(to) for _, to in moved]
        with self.mu:
            for u in units:
                if u["status"] == "built" and branch:
                    u["status"] = "parked"
                elif u["status"] in ("stopped", "running"):
                    # A later start of it begins on the tree this run left, not on nothing.
                    u.update(status="stopped", slot=None, base=None, seed=ref or u.get("seed"), seed_why=u.get("stop") or u.get("seed_why"))
            item.update(slot=None, parked=branch or item.get("parked"),
                        shelved={"slot": slot["name"], "rescue": ref, "runs": aside, "at": wf_manifest.now()})
            slot["stack"] = [k for k in slot.get("stack", []) if k != item["k"]]
            slot["head"] = base
            self.cascade()
        self.release(slot)
        if not self.on_wave(slot):
            self.align(slot, self.b["wave_base"])
        kept = [x for x in ("its commits on %s" % branch if branch else None, "its tree at %s" % ref if ref else None,
                            "its run at %s" % ", ".join(aside) if aside else None) if x]
        self.say("%s is shelved and %s goes to waiting work (%s)" % (item["id"], slot["name"], "; ".join(kept) or "it left nothing"))
        return True

    def set_aside(self, runs):
        """Rename each stopped run's dir so a later start of the unit finds none. [(dir, where it went)];
        a dir a process still holds open does not move, and then none stays moved: the slot cannot be
        cleared under a run that is not over."""
        moved = []
        for rd in runs:
            to = "%s.shelved-%s" % (rd, time.strftime("%Y%m%d-%H%M%S"))
            for attempt in range(25):
                try:
                    os.replace(rd, to)
                    moved.append((rd, to))
                    break
                except OSError as e:
                    if attempt == 24:
                        for a, b in moved:
                            with contextlib.suppress(OSError):
                                os.replace(b, a)
                        raise GitError("its run dir %s does not move, a process still holds it: %s" % (rd, e))
                    time.sleep(0.2)
        return moved

    def restore(self, slot, item):
        """A shelved epic's built subtasks back under the slot's HEAD before its next subtask runs: a
        fast-forward when the slot has not moved on, else one merge of the parked branch. True when
        the slot holds them; a merge that conflicts stops the epic, parked as it was."""
        branch = item.get("parked")
        built = [u for u in self.units_of(item) if u["status"] == "built" and u.get("commit")]
        path = slot["path"]
        if branch and item.get("stage") in ("units", "drive"):
            r = git(self.root, "rev-parse", "--verify", "-q", "refs/heads/" + branch, check=False)
            tip, head = r.stdout.strip(), self.check_slot(slot)
            why = None
            if r.returncode != 0:
                why = "its parked branch %s is gone" % branch
            elif contained(self.root, head, tip):
                move_slot(slot, tip)
            elif not contained(self.root, tip, head):
                m = git(path, "merge", "--no-edit", "-m", "Merge %s: continue %s" % (branch, item["id"]), tip, check=False, env=commit_env())
                if m.returncode != 0:
                    git(path, "merge", "--abort", check=False)
                    why = "what it built on %s does not merge onto %s; merge that branch by hand" % (branch, head[:8])
            if why:
                with self.mu:
                    for u in built:
                        u["status"] = "parked"
                self.end_item(item, "stopped", why)
                return False
            with self.mu:
                slot["head"] = out(path, "rev-parse", "HEAD")
                if slot["head"] != tip:
                    # The merge commit that joined them is the epic's own, should it be shelved again.
                    item["restore_commits"] = (item.get("restore_commits") or []) + [slot["head"]]
                item.update(parked=None, shelved=None)
                self.save()
            git(self.root, "branch", "-D", branch, check=False)
            self.say("%s goes on in %s on top of what it built" % (item["id"], slot["name"]))
        head = out(path, "rev-parse", "HEAD")
        lost = [u for u in built if not contained(self.root, u["commit"], head)]
        if lost:
            self.end_item(item, "stopped", "slot %s does not hold the commit of %s" % (slot["name"], self.label(lost[0])))
            return False
        return True

    # ------------------------------------------------------------ an epic
    def epic_drive(self, item, slot):
        """One browser drive on the epic's tree in its slot, over the checks the subtasks left for it.
        It decides nothing: what it found goes to the record and the report, and a drive that failed
        only says so."""
        if not self.drives_at_end(item) or item.get("drive"):
            return
        checks = self.drive_checks(item, slot)
        if not checks:
            return
        rel = ".claude/wf/runs/%s-drive" % item["id"]
        shutil.rmtree(os.path.join(slot["path"], rel), ignore_errors=True)
        os.makedirs(os.path.join(slot["path"], rel))
        adir = os.path.join(item["run_dir"], "drive")
        os.makedirs(adir, exist_ok=True)
        docs = "\n".join("- Read `%s` in full before you author the spec." % d for d in self.cfg["epic"]["drive_docs"])
        prompt = core.prompt_text("epic-drive.md", checks=checks, out=rel, capture=self.cfg["gate"]["drive"].format(run=rel),
                                  docs=docs, host=core.host_build_note(self.cfg), timeout=self.cfg["shell_max_s"] * 1000)
        started = wf_manifest.now()
        before = self.place(slot["path"])
        self.say("driving %s's tree in %s" % (item["id"], slot["name"]))
        with core.lock(slot_lock(slot)):
            res = core.run_agent(self.cfg, adir, "drive", prompt, cwd=slot["path"])
            block = core.return_block(res["result"])
            if block is None and res.get("session_id") and res["result"]:
                again = core.run_agent(self.cfg, adir, "drive", core.RETURN_ASK, resume=res["session_id"], cwd=slot["path"])
                block = core.return_block(again["result"])
            for cmd in self.cfg["gate"]["teardown"]:
                wf_verify.run_cmd(cmd, os.path.join(adir, "teardown.log"), cwd=slot["path"])
        ok = block is not None and not res["capped"]
        text = "\n".join(block).strip() if ok else (res["result"] or "").strip()
        if self.place(slot["path"]) != before or dirty_paths(slot["path"]):
            self.wipe(slot["path"], slot["name"])
            git(slot["path"], "checkout", "-q", "-B", slot["branch"], before[1])
        evidence = self.keep_evidence(os.path.join(slot["path"], rel), "drive-%s" % item["id"])
        found = {k: section_items(text, k, heading="%s:") if ok else [] for k in ("shown", "failed", "manual")}
        body = text if ok else "The drive agent returned no report: %s" % (text[:300] or res["stderr"][:200] or "nothing")
        with open(os.path.join(item["run_dir"], "drive.md"), "w", encoding="utf-8") as f:
            f.write("# Drive on the epic's tree\n\nEvidence: `%s`\n\n%s\n" % (evidence, body))
        self.phase("epic-drive", "pass" if ok else "fail", started, run_dir=item["run_dir"], slot=slot["name"], artifact="drive.md",
                   sessions=[core.session_record(res)])
        counts = "%d shown, %d failed, %d left manual" % tuple(len(found[k]) for k in ("shown", "failed", "manual"))
        self.set(item, drive={"line": "%s; evidence in %s" % (counts if ok else "no report, see drive.md", evidence),
                              "failed": found["failed"]})

    def keep_evidence(self, src, name):
        """Move a drive's scratch out of its slot into the batch dir, so the slot is left without it.
        The kept copy ignores itself: screenshots, probe output and host logs are throwaway and never
        ride into the batch record's commit."""
        dest = os.path.join(self.run_dir, name)
        shutil.rmtree(dest, ignore_errors=True)
        if os.path.isdir(src):
            shutil.move(src, dest)
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, ".gitignore"), "w", encoding="utf-8") as f:
            f.write("*\n")
        return fwd(dest)

    def tree_range(self):
        """(base, tip, changed) for the tree review: from the tip the last one ended on when this tip
        descends from it, so what single runs landed between two batches is read too, else from the
        batch's start. `changed` leaves out run bookkeeping and the archive."""
        tip = self.tip()
        last = git(self.root, "rev-parse", "--verify", "-q", TREE_REF % self.b["integration"], check=False).stdout.strip()
        base = last if last and contained(self.root, last, tip) else self.b["start"]
        archive = fwd(self.cfg["archive_dir"] or "").strip("/")
        changed = [p for p in lines_of(self.root, "diff", "--name-only", base, tip)
                   if not exempt(p) and not (archive and p.startswith(archive + "/"))]
        return base, tip, changed

    def tree_review(self):
        """One review of what landed since the last one, on the merged tree in the orchestrator
        checkout. It decides nothing and fixes nothing: its drafts are specs for a later batch, what
        it leaves to the user is reported, and a review that failed only says so. A batch that ends
        more than once (specs joined during a review, a later `batch add`) keeps every review it had:
        `tree_reviews` and `tree-review.md` gain one entry each, and the report shows them all."""
        tree = self.cfg["review"]["tree"]
        if not tree["enabled"] or self.b["options"].get("no_review"):
            return
        try:
            base, tip, changed = self.tree_range()
            if any(r.get("tip") == tip for r in self.b.get("tree_reviews") or []) or not changed:
                return
            co = self.checkout()
            out_rel = fwd(tree["out"]).strip("/")
            out_dir = os.path.join(co, out_rel)
            os.makedirs(out_dir, exist_ok=True)
            adir = os.path.join(self.run_dir, "tree-review")
            os.makedirs(adir, exist_ok=True)
            archive = fwd(self.cfg["archive_dir"] or "").strip("/")
            docs = "\n".join("- Read `%s` first: the project's structure rules." % d for d in tree["docs"])
            rulings = "".join("\n- Read `%s`: a standing ruling on what is left to the user." % d for d in self.cfg["decide"]["docs"])
            date = time.strftime("%Y-%m-%d")
            prompt = core.prompt_text(
                "tree-review.md", branch=self.b["integration"], base=base, tip=tip, base_short=base[:8], tip_short=tip[:8],
                exclude=" ".join("':(exclude)%s'" % p for p in [".claude/wf"] + ([archive] if archive else [])),
                docs=docs, rulings=rulings, out=out_rel, date=date, max_drafts=tree["max_drafts"])
            started = wf_manifest.now()
            self.say("reviewing the tree, %s..%s, %d changed files" % (base[:8], tip[:8], len(changed)))
            with core.lock(ORCH_LOCK):
                place, dirt, had, specs = self.place(co), set(dirty_paths(co)), set(os.listdir(out_dir)), file_digests(out_dir)
                env = {"WF2_EDIT_ONLY": draft_fence(out_rel, date, had)}
                res = core.run_agent(self.cfg, adir, "tree_review", prompt, cap=self.cfg["caps"]["tree_review"], env_extra=env, cwd=co)
                block = core.return_block(res["result"])
                if block is None and res.get("session_id") and res["result"]:
                    again = core.run_agent(self.cfg, adir, "tree_review", core.RETURN_ASK, resume=res["session_id"], env_extra=env, cwd=co)
                    block = core.return_block(again["result"])
                # The user's checkout: what the agent left outside its drafts is named, never undone.
                strays = sorted(p for p in set(dirty_paths(co)) - dirt if not p.startswith(out_rel + "/"))
                if self.place(co) != place:
                    strays.insert(0, "HEAD moved from %s" % place[1][:8])
                # The out dir is gitignored, so git cannot see a spec the agent changed past the fence (a shell write).
                now = file_digests(out_dir)
                strays += ["%s/%s (%s)" % (out_rel, p, "edited" if p in now else "deleted")
                           for p in sorted(specs) if now.get(p) != specs[p]]
                files = sorted("%s/%s" % (out_rel, f) for f in set(os.listdir(out_dir)) - had)
            ok = block is not None and not res["capped"]
            text = "\n".join(block).strip() if ok else (res["result"] or "").strip()
            found = {k: [ln[2:] for ln in section_items(text, k, heading="%s:")] if ok else [] for k in ("drafts", "user")}
            body = text if ok else "The tree review agent returned no report: %s" % (text[:300] or res["stderr"][:200] or "nothing")
            with open(os.path.join(self.run_dir, "tree-review.md"), "a", encoding="utf-8") as f:
                f.write("# Tree review, %s..%s\n\n%s\n\n" % (base[:8], tip[:8], body))
            self.phase("tree-review", "pass" if ok else "fail", started, artifact="tree-review.md", sessions=[core.session_record(res)])
            line = "%d draft specs, %d left to the user" % (len(files), len(found["user"])) if ok else "no report, see tree-review.md"
            self.keep_tree_review({"base": base, "tip": tip, "line": line, "files": files, "drafts": found["drafts"],
                                   "user": found["user"], "strays": strays})
            # A review that failed leaves its range to the next one.
            git(self.root, "update-ref", TREE_REF % self.b["integration"], tip if ok else base)
        except Exception as e:  # the batch has landed: whatever the review dies of, it still reports and records
            with open(os.path.join(self.run_dir, "driver-error.log"), "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
            self.keep_tree_review({"line": "not run: %s" % (str(e)[-200:] or type(e).__name__)})

    def keep_tree_review(self, rec):
        with self.mu:
            self.b.setdefault("tree_reviews", []).append(rec)
            self.save()

    def record_batch(self):
        """Commit the finished batch's record (manifest, decisions) on the integration branch. Only the
        batch dir's own paths are committed; whatever else the checkout has staged stays staged."""
        try:
            co = self.checkout()
            rel = fwd(os.path.relpath(self.run_dir, co))
            files = lines_of(co, "ls-files", "-c", "-o", "--exclude-standard", "--", rel)
            if not files:
                return
            git(co, "add", "--", *files)
            if git(co, "diff", "--cached", "--quiet", "--", *files, check=False).returncode == 0:
                return
            git(co, "commit", "-q", "-m", "Record the batch %s" % self.m["id"], "--", *files, env=commit_env())
            print("Batch record: committed on %s" % self.b["integration"])
        except GitError as e:
            print("Batch record: not committed, %s" % str(e)[-200:])

    def place(self, path):
        return (git(path, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip(), out(path, "rev-parse", "HEAD"))

    def rescue(self, path, name, what):
        """Keep a checkout's tree as a commit on a rescue ref before anything in it is thrown away."""
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(td, "index"))
            git(path, "read-tree", "HEAD", env=env)
            git(path, "add", "-A", "--", ".", ":(exclude).claude/wf", env=env)
            tree = out_env(path, env, "write-tree")
        sha = out(path, "commit-tree", tree, "-p", "HEAD", "-m", "What %s left in %s" % (what, name))
        ref = "refs/wf2/rescue/%s-%s" % (name, sha[:12])
        git(path, "update-ref", ref, sha)
        self.say("what %s left in %s is kept at %s" % (what, name, ref))
        return ref

    def wipe(self, path, name):
        """A slot's tree back to its HEAD, what was there kept on a rescue ref first."""
        self.rescue(path, name, "an agent")
        git(path, "reset", "-q", "--hard")
        git(path, "clean", "-fdq", "-e", ".claude/wf/")

    def decompose(self, item):
        """The epic's decompose agent; its subtasks become units. True when they did."""
        rd = item["run_dir"]
        graph_path = os.path.join(rd, "graph.json")
        core.mf("phase-start", "--run-dir", rd, "--phase", "decompose", "--agent", "decompose")
        prompt = core.prompt_text("decompose.md", spec=rd + "/spec.md", run_dir=rd,
                                  sizing=sizing_text(self.cfg["epic"]["sizing"]))
        res = core.run_agent(self.cfg, rd, "decompose", prompt, cap=self.cfg["caps"]["decompose"], phase="decompose")
        rulings, stop = {}, None
        question = core.blocked_question(res["result"], "DECOMPOSED")
        try:
            while question is not None:
                res = core.rule_on(self.cfg, rd, rulings, "decompose", "decompose", 1, res, question, cap=self.cfg["caps"]["decompose"])
                question = core.blocked_question(res["result"], "DECOMPOSED")
        except core.Stop as e:
            stop = e.why
        self.keep_rulings("decompose %s" % item["id"], rd, rulings)
        errors = [stop or "%s" % (res["result"] or res.get("subtype") or res["stderr"])[:300]]
        graph, report = None, None
        if os.path.exists(graph_path) and not stop:
            graph, errors = load_graph(rd)
        if not errors:
            try:
                graph, report = self.check_specs(item, graph, res)
            except (OSError, ValueError, KeyError) as e:
                self.say("%s: the subtask specs were not measured: %s" % (item["id"], e))
        core.mf("phase-end", "--run-dir", rd, "--phase", "decompose", "--status", "fail" if errors else "pass", "--artifact", "graph.json")
        if errors:
            self.end_item(item, "failed", "decompose: %s" % "; ".join(errors))
            return False
        sizes = report["sizes"] if report else {}
        if report:
            m = wf_manifest.load(rd)
            [p for p in m["phases"] if p["phase"] == "decompose"][-1].update(
                spec_ratio=report["ratio"], spec_shared=report["shared_share"], subtasks=len(sizes),
                oversized=len(report["oversized"]))
            wf_manifest.save(rd, m)
        ordered = sorted(graph["subtasks"], key=lambda x: x["n"])
        with self.mu:
            base = max([s["n"] for s in self.subs] or [0])
            local = {s["n"]: base + i + 1 for i, s in enumerate(ordered)}
            for s in ordered:
                self.subs.append({"n": local[s["n"]], "item": item["k"], "epic": True, "local": s["n"],
                                  "title": s.get("title") or "subtask %d" % s["n"], "spec": fwd(os.path.join(rd, s["spec"])),
                                  "id": "%s-s%d" % (item["id"], s["n"]), "run_dir": ".claude/wf/runs/%s-s%d" % (item["id"], s["n"]),
                                  "deps": [local[d] for d in s.get("deps", [])], "tier": s.get("tier", "task"), "status": "pending",
                                  "areas": sorted(set(s.get("areas", []))), "seams": sizes.get(str(s["n"]), {}).get("seams")})
            item["stage"] = "units"
            self.save()
        self.say("%s decomposed into %d subtasks" % (item["id"], len(ordered)))
        return True

    def check_specs(self, item, graph, res):
        """Measure the subtask specs and, when a subtask is over the project's size limits or the
        specs carry too much of the epic, ask the decompose session to put it right: a split when
        any subtask is too wide, with the trim folded in, else a trim. One follow-up at most, since
        each replays the whole session. Returns the graph and the report that stand. The follow-up
        is kept only when it finished, left a graph that runs and lost no criterion the first specs
        carried; anything else puts the first specs back, since a half-done rewrite or a lost
        criterion costs more than a wide subtask. Never fails the epic: size costs tokens, not
        correctness."""
        rd = item["run_dir"]
        limits, sizing = self.cfg["epic"]["spec_check"], self.cfg["epic"]["sizing"]
        report = spec_report(graph, rd)

        def fat(r):
            return r["epic_bytes"] >= limits["min_epic_bytes"] and r["shared_share"] > limits["max_shared"]

        def keep(r):
            with open(os.path.join(rd, SPEC_CHECK), "w", encoding="utf-8") as f:
                json.dump(r, f, indent=1, ensure_ascii=False)
            return r
        big = oversized(report, sizing)
        keep(dict(report, oversized=big))
        if not (big or fat(report)) or not res.get("session_id") or not os.path.isdir(os.path.join(rd, "subtasks")):
            return graph, dict(report, oversized=big)
        aside = os.path.join(rd, "decompose-first")
        shutil.rmtree(aside, ignore_errors=True)
        shutil.copytree(os.path.join(rd, "subtasks"), os.path.join(aside, "subtasks"))
        shutil.copy(os.path.join(rd, "graph.json"), aside)
        what = "split" if big else "trim"
        if big:
            prompt = split_prompt(report, rd, big, sizing, fat(report))
            self.say("%s: %d of %d subtasks are over the size limits; asking the decompose to split them"
                     % (item["id"], len(big), len(report["sizes"])))
        else:
            prompt = trim_prompt(report, rd, limits["max_shared"])
            self.say("%s: a subtask spec carries %d%% of the epic beside its own slice, over %d%%; asking the "
                     "decompose to trim them" % (item["id"], report["shared_share"] * 100, limits["max_shared"] * 100))
        why = None
        try:
            again = core.run_agent(self.cfg, rd, "decompose", prompt, cap=self.cfg["caps"]["decompose"],
                                   resume=res["session_id"], phase="decompose")
            redone, errors = load_graph(rd)
            if again["capped"] or not (again["result"] or "").startswith("DECOMPOSED"):
                why = "the %s did not finish" % what
            elif errors:
                why = "the %s left a graph that cannot run: %s" % (what, "; ".join(errors))
            else:
                after = spec_report(redone, rd)
                gone = set(after["lost"]) - set(report["lost"])
                if gone:
                    why = "the %s lost %d criteria" % (what, len(gone))
        except (OSError, ValueError, KeyError) as e:
            why = "the %s could not be read: %s" % (what, e)
        if why:
            shutil.rmtree(os.path.join(rd, "subtasks"), ignore_errors=True)
            shutil.move(os.path.join(aside, "subtasks"), os.path.join(rd, "subtasks"))
            shutil.copy(os.path.join(aside, "graph.json"), rd)
            report = dict(report, oversized=big, **{what: "restored: %s" % why})
        else:
            graph = redone
            report = dict(after, oversized=oversized(after, sizing), first_ratio=report["ratio"],
                          first_subtasks=len(report["sizes"]), **{what: "kept"})
        shutil.rmtree(aside, ignore_errors=True)
        keep(report)
        if report["oversized"] or fat(report):
            self.say("%s: after the %s (%s) %d subtasks are over the size limits and a spec carries %d%% of the "
                     "epic beside its own slice; see %s/%s" % (item["id"], what, report[what], len(report["oversized"]),
                                                               report["shared_share"] * 100, rd, SPEC_CHECK))
        return graph, report

    def drives_at_end(self, item):
        return bool(item.get("kind") == "epic" and self.cfg["epic"]["drive"] and self.cfg["gate"]["drive"])

    def drive_checks(self, item, slot):
        """The manual checks each subtask recorded, under its title: the drive agent's list."""
        parts = []
        for s in self.units_of(item):
            r = git(slot["path"], "show", "HEAD:%s/summary.md" % s.get("record"), check=False)
            lines = section_items(r.stdout, "Manual checks") if r.returncode == 0 else []
            if lines:
                parts += ["### %d: %s" % (s["local"], s.get("title")), ""] + lines + [""]
        return "\n".join(parts).strip()

    def epic_gaps(self, item, slot):
        """Every subtask's gaps, for the one comment an epic's ticket gets."""
        gaps = []
        for s in self.units_of(item):
            r = git(slot["path"], "show", "HEAD:%s/gaps.md" % s.get("record"), check=False)
            if r.returncode == 0:
                gaps += [ln for ln in r.stdout.splitlines() if ln.startswith("- ")]
        with open(os.path.join(item["run_dir"], "gaps.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(gaps) + ("\n" if gaps else ""))

    def archive_epic(self, item, slot):
        """The epic's own record, committed on the slot's branch on top of its last subtask; the wave
        merge lands it with the rest. The run dir is gone afterwards; the report names where it went.
        A retry after the run dir went commits the archived dir it left."""
        subject = core.commit_subject(item.get("prefix") or "", "Record the epic %s" % item["id"])
        if os.path.isdir(item["run_dir"]):
            self.epic_gaps(item, slot)
            m = wf_manifest.load(item["run_dir"])
            local = {s["n"]: s["local"] for s in self.units_of(item)}
            m["subtasks"] = [dict({k: s.get(k) for k in ("id", "title", "tier", "status", "slot", "commit", "stop", "areas", "seams")},
                                  n=s["local"], deps=[local[d] for d in s["deps"]],
                                  **dict(zip(("files", "lines"), self.commit_size(slot, s)))) for s in self.units_of(item)]
            m["status"] = "done"
            wf_manifest.save(item["run_dir"], m)
            if not self.cfg["archive_dir"]:
                return None
            dest = os.path.join(slot["path"], self.cfg["archive_dir"])
            done = json.loads(core._capture(wf_manifest.main, ["archive", "--run-dir", item["run_dir"], "--archive-dir", dest,
                                                               "--keep", "graph.json", "drive.md", SPEC_CHECK]))
            archived = fwd(os.path.relpath(done["archived"], slot["path"]))
            self.set(item, archived=archived)
        elif not self.cfg["archive_dir"]:
            return None
        else:
            archived = item.get("archived") or fwd(os.path.join(self.cfg["archive_dir"], os.path.basename(item["run_dir"])))
        git(slot["path"], "add", "--", archived)
        if git(slot["path"], "diff", "--cached", "--quiet", check=False).returncode == 0:
            if out(slot["path"], "log", "-1", "--format=%s") != subject:
                raise GitError("nothing to commit at %s" % archived)
        else:
            git(slot["path"], "commit", "-q", "-m", subject, env=commit_env())
        return archived

    def epic_tail(self, item, slot):
        """An epic whose subtasks all built: its drive, then its record commit. True once recorded;
        a record that did not commit stops the epic, which keeps its slot for `resume --retry`."""
        if item["stage"] == "units":
            self.set(item, stage="drive")
        if item["stage"] == "drive":
            self.epic_drive(item, slot)
            try:
                record = self.archive_epic(item, slot)
            except (GitError, SystemExit, OSError, ValueError) as e:
                self.end_item(item, "stopped", "the record was not committed: %s" % e)
                return False
            self.set(item, stage="recorded", record=record)
            self.say("%s recorded%s" % (item["id"], " at %s" % record if record else ""))
        return item["stage"] == "recorded"

    # ------------------------------------------------------------ the wave
    def wave_items(self):
        return [i for i in self.items if i.get("wave") == self.b.get("wave")]

    def ready(self, item):
        if not all(self.state(p) in ("landed", "done") for p in self.prereqs(item)):
            return False
        if item["kind"] == "task":
            return item["status"] == "pending"
        # A shelved epic has no slot either, and takes none until a retry revives it.
        return item["status"] == "active" and item.get("stage") in ("units", "drive") and not item.get("slot") \
            and self.state(item) == "active"

    def queue(self):
        """The open wave's specs a free slot may take, best first: `--first` ones, then as planned."""
        return sorted((i for i in self.wave_items() if self.ready(i)), key=lambda i: (not i.get("first"), i.get("pos", i["k"])))

    def start_decomposes(self):
        for item in self.wave_items():
            if item["kind"] == "epic" and item.get("stage") == "decompose" and item["status"] in ("pending", "active") \
                    and "d%d" % item["k"] not in self.jobs and all(self.state(p) in ("landed", "done") for p in self.prereqs(item)):
                with self.mu:
                    item.update(status="active", begun=item.get("begun") or wf_manifest.now())
                    self.save()
                self.say("%s decomposes (wave %d)" % (item["id"], item["wave"]))
                self.spawn("d%d" % item["k"], self.decompose_job, item)

    def dispatch(self):
        """Hand each free slot the open wave's next ready spec; the slot keeps it to its end."""
        free = self.free_slots()
        for item in self.queue():
            if not free:
                break
            slot = free.pop(0)
            with self.mu:
                slot.update(lease="i%d" % item["k"], leased_at=time.time())
                slot.setdefault("stack", []).append(item["k"])
                item.update(status="active", slot=slot["name"], slot_base=slot.get("head"), begun=item.get("begun") or wf_manifest.now())
                self.save()
            self.say("%s starts in %s (%s, wave %d)" % (item["id"], slot["name"], item["kind"], item["wave"]))
            self.spawn("i%d" % item["k"], self.item_job, slot, item)

    def waiting(self, item):
        """A spec of the open wave that still needs a slot or a decompose."""
        st = self.state(item)
        if st == "pending":
            return True
        if st != "active":
            return False
        slot = self.slot_named(item["slot"]) if item.get("slot") else None
        return not (slot and slot.get("lease") == "i%d" % item["k"])

    def wave_done(self):
        """Nothing of the open wave runs or can still start. A wave whose waiting specs no slot can take
        (every slot pinned, out or behind the wave) closes too, so finished work is never stranded,
        and the batch halts after it."""
        if self.b.get("wave_stage") != "running":
            return False
        if any(k[0] in "id" or k == "wave" for k in self.jobs):
            return False
        wave = self.wave_items()
        if not wave:
            return False
        waiting = [i for i in wave if self.waiting(i)]
        if waiting:
            slots = "; ".join("%s %s" % (s["name"], s["out"] if s.get("out") else "pinned by %s" % s["lease"] if s.get("lease")
                                         else "behind the wave") for s in self.b["slots"])
            self.b["stranded"] = "no slot can take %s: %s" % (", ".join(i["id"] for i in waiting), slots)
        return True

    def open_wave(self, n):
        """Record the integration tip as the wave's base and move every slot that holds nothing
        unlanded to it. The wave runs only once every slot moved: `opening` until then."""
        with self.mu:
            self.b.update(wave=n, wave_base=self.tip(), wave_stage="opening")
            self.save()
        self.say("wave %d opens at %s" % (n, self.b["wave_base"][:8]))
        for slot in self.b["slots"]:
            self.align(slot, self.b["wave_base"])
        self.set(self.b, wave_stage="running")
        self.wake.set()

    def later(self):
        """Specs of a later wave still to run or to merge."""
        return [i for i in self.items if (i.get("wave") or 0) > (self.b.get("wave") or 0)
                and self.state(i) in ("pending", "active", "finished")]

    def close_wave(self):
        """Merge, build, tickets; each step saves `wave_stage` first, so a resume re-enters it."""
        n = self.b["wave"]
        if self.b["wave_stage"] == "merging":
            if not self.merge_wave():
                return
            self.set(self.b, wave_stage="building")
        if self.b["wave_stage"] == "building":
            if not self.build_wave():
                return
            self.set(self.b, wave_stage="tickets")
        if self.b["wave_stage"] == "tickets":
            self.ticket_wave()
        stranded = self.b.pop("stranded", None)
        if stranded:
            self.open_wave(n)
            self.halt(stranded)
        elif self.later():
            self.open_wave(min(i["wave"] for i in self.later()))
        else:
            self.set(self.b, wave_stage="idle")

    def landable(self, slot):
        """The finished, not landed specs of the slot's stack, bottom up, up to the first that is not
        finished. A subtask's commit is never among them: an epic lands only once recorded."""
        items = []
        for k in slot.get("stack", []):
            item = self.item_k(k)
            st = self.state(item) if item else None
            if st in ("landed", "done"):
                continue
            if st != "finished" or item.get("parked"):
                break
            items.append(item)
        return items

    def land(self, items):
        with self.mu:
            for item in items:
                if item["kind"] == "epic":
                    item["stage"] = "landed"
                for u in self.units_of(item):
                    if u["status"] in ("built", "parked"):
                        u["status"] = "landed"
                item["stop"] = None
            self.save()
        for item in items:
            self.say("%s landed" % item["id"])

    def land_by_ancestry(self):
        """Mark landed every finished spec whose tip is on the integration branch."""
        tip = self.tip()
        hit = [i for i in self.items if self.state(i) == "finished" and i.get("tip") and contained(self.root, i["tip"], tip)]
        if hit:
            self.land(hit)

    def merge_wave(self):
        """Each slot's landable specs, then each parked branch `--retry` queued. False when the batch
        halted on the way."""
        self.land_by_ancestry()
        for slot in self.b["slots"]:
            items = self.landable(slot)
            if items:
                self.merge_ref(slot["name"], items[-1]["tip"], items)
                if self.b.get("halted"):
                    return False
        parked = {}
        for item in self.items:
            if self.state(item) == "finished" and item.get("parked"):
                parked.setdefault(item["parked"], []).append(item)
        for branch, items in parked.items():
            r = git(self.root, "rev-parse", "--verify", "-q", "refs/heads/" + branch, check=False)
            if r.returncode != 0:
                self.park(branch, items[-1]["tip"], items, "its parked branch %s is gone" % branch)
                continue
            self.merge_ref(branch, r.stdout.strip(), items)
            if self.b.get("halted"):
                return False
        self.drop_parked()
        return True

    def drop_parked(self):
        """A parked branch every spec of which landed goes; `branch -d` refuses one a human added to."""
        branches = {i.get("parked") for i in self.items if i.get("parked")}
        for branch in sorted(b for b in branches if b):
            owners = [i for i in self.items if i.get("parked") == branch]
            if all(self.state(i) in ("landed", "done") for i in owners):
                r = git(self.checkout(), "branch", "-d", branch, check=False)
                if r.returncode == 0:
                    self.say("parked branch %s landed and is deleted" % branch)
                with self.mu:
                    for i in owners:
                        i["parked"] = None
                    self.save()

    def merge_ref(self, name, tip, items):
        """Merge `tip`, the top of `items`, into the orchestrator checkout. A conflict gets one merge
        agent; failing that the longest clean prefix by spec boundary lands and the rest is parked."""
        co = self.checkout()
        problem = integration_problem(self.b["integration"], self.root, self.b["slots"])
        if problem:
            self.halt("%s; %s waits for it to be clean" % (problem, name))
            return
        if contained(co, tip, "HEAD"):
            self.land(items)
            return
        with self.mu:
            self.b["merging"] = {"slot": name, "untracked_before": untracked_files(co), "agent_used": False,
                                 "head": out(co, "rev-parse", "HEAD")}
            self.save()
        try:
            kind, why = self.try_merge(co, name, tip, items, agent=True)
            if kind == "ok":
                self.land(items)
                return
            if kind == "refused":
                self.halt("the merge of %s into %s was refused: %s" % (name, self.b["integration"], why))
                return
            self.say("%s did not merge: %s" % (name, why))
            if self.b.get("halted"):
                return
            tips = []
            for n, item in enumerate(items[:-1]):
                if item["tip"] != tip and item["tip"] not in [t for t, _ in tips]:
                    tips.append((item["tip"], n + 1))
            for sha, count in reversed(tips):
                kind2, _ = self.try_merge(co, name, sha, items[:count], agent=False)
                if kind2 == "ok":
                    self.land(items[:count])
                    self.park(name, tip, items[count:], why)
                    return
                if kind2 == "refused" or self.b.get("halted"):
                    break
            self.park(name, tip, items, why)
        finally:
            with self.mu:
                self.b["merging"] = None
                self.save()

    def subject(self, name, items):
        return "Merge %s: wave %d (%s)" % (name, self.b["wave"], ", ".join(i["id"] for i in items))

    def try_merge(self, co, name, tip, items, agent):
        """One `git merge` of `tip`, concluded only when every check holds. (kind, why): `ok`, `refused`
        (git would not start it: nothing changed), or `failed` (aborted, the checkout as before)."""
        before = self.b["merging"]["head"]
        r = git(co, "merge", "--no-edit", "-m", self.subject(name, items), tip, check=False, env=commit_env())
        if not merge_head(co):
            if contained(co, tip, "HEAD"):
                return "ok", None
            return "refused", (r.stderr or r.stdout).strip()[-400:]
        files = conflicted(co)
        for f in [f for f in files if f in self.cfg["merge"]["union"]]:
            ours = git(co, "show", ":2:" + f, check=False).stdout.splitlines()
            theirs = git(co, "show", ":3:" + f, check=False).stdout.splitlines()
            with open(os.path.join(co, f), "w", encoding="utf-8", newline="") as to:
                to.write("".join(ln + "\n" for ln in ours + [t for t in theirs if t not in ours]))
            git(co, "add", "--", f)
        rest = conflicted(co)
        stopped = {f: file_digest(os.path.join(co, f)) for f in rest}
        why = "conflict in %s" % ", ".join(rest) if rest else None
        if rest:
            if not agent:
                self.abort_merge(co)
                return "failed", why
            with self.mu:
                self.b["merging"]["agent_used"] = True
                self.save()
            situation = ("The wave merge of slot branch `%s` (%s) into the integration branch stopped on conflicts in: %s. "
                         "The markers are in your tree. Resolve them." % (name, ", ".join(i["id"] for i in items), ", ".join(rest)))
            ok, said = self.merge_agent(co, name, tip, items, situation, before)
            if not ok:
                self.abort_merge(co)
                return "failed", "%s; the merge agent did not resolve it: %s" % (why, said)
            left = conflicted(co)
            if any(f in left and file_digest(os.path.join(co, f)) == stopped[f] for f in rest):
                self.abort_merge(co)
                return "failed", "%s; the merge agent left it as it stopped" % why
        refusal = self.conclude(co, tip, stopped)
        if refusal:
            self.abort_merge(co)
            return "failed", "%s; %s" % (why or "the merge", refusal)
        return "ok", None

    def conclude(self, co, tip, conflicts):
        """Stage what the merge and its agent changed and commit it; why not, or None. Never `add -A`:
        only tracked changes and the files the agent created, run bookkeeping and exempt paths aside."""
        before = set(self.b["merging"]["untracked_before"])
        changed = [p for p in lines_of(co, "diff", "--name-only") if not exempt(p)]
        new = [p for p in untracked_files(co) if p not in before and not exempt(p)]
        if changed + new:
            git(co, "add", "-A", "--", *(changed + new))
        if conflicted(co):
            return "conflicts are left in %s" % ", ".join(conflicted(co))
        if conflicts and git(co, "grep", "-q", "--cached", "-E", MARKERS, "--", *conflicts, check=False).returncode == 0:
            return "conflict markers are staged"
        base = out(co, "merge-base", "HEAD", "MERGE_HEAD")
        sides = set(lines_of(co, "diff", "--name-only", base, "HEAD")) | set(lines_of(co, "diff", "--name-only", base, "MERGE_HEAD"))
        foreign = [p for p in lines_of(co, "diff", "--cached", "--name-only") if p not in sides and p not in new]
        if foreign:
            return "it changed %s, which neither side touched" % ", ".join(foreign[:8])
        r = git(co, "commit", "-q", "--no-edit", check=False, env=commit_env())
        if r.returncode != 0:
            return "the commit was refused: %s" % (r.stderr or r.stdout).strip()[-300:]
        if not contained(co, tip, "HEAD"):
            return "the commit does not hold %s" % tip[:8]
        return None

    def abort_merge(self, co):
        """Undo a merge in the orchestrator checkout: what is there goes to a rescue ref first, then
        `merge --abort`, then the untracked files the merge left; the user's own stay. Tracked changes
        that survive halt the batch."""
        merging = self.b.get("merging") or {}
        before = set(merging.get("untracked_before") or [])
        new = [p for p in untracked_files(co) if p not in before and not exempt(p)]
        if dirty_paths(co, untracked=False) or new or merge_head(co):
            self.rescue(co, "orchestrator", "a merge")
        git(co, "merge", "--abort", check=False)
        for p in new:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(co, p))
        left = dirty_paths(co, untracked=False)
        if left:
            self.halt("the orchestrator checkout %s keeps changes after a merge was undone: %s" % (co, ", ".join(left[:8])))

    def merge_agent(self, co, name, tip, items, situation, before):
        """One merge agent in the orchestrator checkout, with the two branch-level diffs. (ok, what it
        said); ok when it returned DONE and left HEAD and MERGE_HEAD where they were."""
        adir = os.path.join(self.run_dir, "merge-%s-w%d" % (re.sub(r"[^\w-]", "_", name), self.b["wave"]))
        os.makedirs(adir, exist_ok=True)
        exclude = [":(exclude)%s" % self.cfg["archive_dir"]] if self.cfg["archive_dir"] else []
        base = out(co, "merge-base", "HEAD", "MERGE_HEAD")
        run_diff = os.path.join(adir, "run.diff")
        other_diff = os.path.join(adir, "integration.diff")
        with open(run_diff, "w", encoding="utf-8") as f:
            f.write(git(co, "diff", base, tip, "--", ".", *exclude).stdout)
        with open(other_diff, "w", encoding="utf-8") as f:
            f.write(git(co, "diff", base, "HEAD", "--", ".", *exclude).stdout)
        records = "\n".join(r for r in (self.record_of(i) for i in items) if r) or "(none)"
        prompt = core.prompt_text("merge.md", situation=situation, run_diff=fwd(run_diff), other_diff=fwd(other_diff), record=records)
        started = wf_manifest.now()
        place = (self.place(co), merge_head(co))
        rulings, cap = {}, self.cfg["caps"]["merge"]
        with core.lock(ORCH_LOCK):
            res = core.run_agent(self.cfg, adir, "merge", prompt, cap=cap, cwd=co)
            ret = core.settle_return(self.cfg, adir, "merge", res, cwd=co)
            try:
                while ret["status"] == "BLOCKED" and not res["capped"]:
                    res = core.rule_on(self.cfg, adir, rulings, "merge", None, 1, res, ret["question"], cap=cap, cwd=co)
                    ret = core.settle_return(self.cfg, adir, "merge", res, cwd=co)
            except core.Stop as e:
                ret = dict(ret, status=None, question=e.why)
        self.keep_rulings("merge of %s, wave %d" % (name, self.b["wave"]), adir, rulings)
        ok = ret["status"] == "DONE" and not res["capped"]
        said = ret["question"] or " ".join(ret["summary"])[:300] or res["stderr"][:200]
        if (self.place(co), merge_head(co)) != place:
            ok, said = False, "it moved HEAD off %s" % before[:8]
            self.rescue(co, "orchestrator", "a merge agent")
            if merge_head(co):
                git(co, "merge", "--abort", check=False)
            if self.place(co)[0] != "refs/heads/" + self.b["integration"]:
                if git(co, "checkout", "-q", self.b["integration"], check=False).returncode != 0:
                    self.halt("the merge agent switched %s off %s and it does not switch back" % (co, self.b["integration"]))
            if out(co, "rev-parse", "HEAD") != before and git(co, "reset", "-q", "--keep", before, check=False).returncode != 0:
                self.halt("the merge agent moved %s to %s and `reset --keep` refuses to undo it" % (co, out(co, "rev-parse", "HEAD")[:8]))
        self.phase("merge-agent", "pass" if ok else "fail", started, slot=name, wave=self.b["wave"],
                   sessions=[core.session_record(res)])
        return ok, said

    def record_of(self, item):
        if item["kind"] == "task":
            return self.units_of(item)[0].get("record")
        return item.get("record") or item.get("run_dir")

    def park(self, name, tip, items, why):
        """Keep `items` on `parked/<name>-w<wave>` at `tip`; what depends on them is skipped."""
        if not items:
            return
        base = "parked/%s-w%d" % (re.sub(r"^parked/", "", name), self.b["wave"])
        branch = free_branch(self.root, base, tip)
        with self.mu:
            for item in items:
                item.update(parked=branch, stop=why, slot=None)
                for u in self.units_of(item):
                    if u["status"] in ("built", "landed"):
                        u["status"] = "parked"
            for slot in self.b["slots"]:
                slot["stack"] = [k for k in slot.get("stack", []) if k not in [i["k"] for i in items]]
            self.cascade()
        self.say("%s parked on %s: %s" % (", ".join(i["id"] for i in items), branch, why))

    def build_wave(self):
        """`gate.build` once in the orchestrator checkout, when a merge commit made a tree no green build
        has seen; a fast-forward tree is a slot tip its last run built. False when red: the batch halts."""
        co = self.checkout()
        head = out(co, "rev-parse", "HEAD")
        merges = lines_of(co, "rev-list", "--merges", "%s..HEAD" % self.b["wave_base"])
        if not merges or self.b.get("built_at") == head:
            return True
        cmd = self.cfg["gate"]["build"]
        if not cmd:
            self.set(self.b, built_at=head)
            return True
        log = os.path.join(self.run_dir, "wave-%d-build.log" % self.b["wave"])
        open(log, "w", encoding="utf-8").close()
        started = wf_manifest.now()
        self.say("wave %d builds its merged tree %s" % (self.b["wave"], head[:8]))
        with core.lock(ORCH_LOCK), core.lock("gate"), core.lock("build"):
            for c in self.cfg["gate"]["teardown"]:
                wf_verify.run_cmd(c, log, cwd=co)
            res = wf_verify.run_cmd(cmd, log, cwd=co)
        green = res["exit"] == 0
        self.phase("wave-build", "pass" if green else "fail", started, wave=self.b["wave"], head=head, wall_s=res.get("seconds"))
        if not green:
            self.halt("wave %d does not build after its merge; log %s" % (self.b["wave"], fwd(log)))
            return False
        self.set(self.b, built_at=head)
        return True

    def ticket_wave(self):
        """The tickets of every spec that landed, in the orchestrator checkout. A failed call waits for a
        resume; the journal makes that retry skip what ran."""
        no_ticket = self.b["options"].get("no_ticket")
        for item in self.items:
            if self.state(item) != "landed" or item.get("ticket_failed"):
                continue
            units = self.units_of(item)
            if item["kind"] == "task":
                u = units[0]
                if u["status"] != "landed":
                    continue
                lines, failed = [], False
                if u.get("ids") and not no_ticket:
                    lines, failed = self.ticket(u["record"], u["ids"], "ticket-%s.json" % u["id"])
                self.set(u, status="ticket_failed" if failed else "closed", tracker=lines)
            else:
                lines, failed = [], False
                if item.get("ids") and not no_ticket:
                    lines, failed = self.ticket(item.get("record") or item["run_dir"], item["ids"], "ticket-%s.json" % item["id"])
                with self.mu:
                    item.update(tracker=lines, ticket_failed=failed)
                    if not failed:
                        item["stage"] = "done"
                        for u in units:
                            u["status"] = "closed"
                    self.save()
            if failed:
                self.say("%s landed, its ticket call failed: %s" % (item["id"], "; ".join(lines)))

    def ticket(self, record, ids, journal):
        """`wf2 ticket` in the orchestrator checkout, under its lock. (report lines, whether a call
        failed); the journal in the batch's dir makes a retry after a failure or a kill skip what ran."""
        r = subprocess.run([sys.executable, WF2, "ticket", record, "--ids", *ids, "--journal", os.path.join(self.run_dir, journal),
                            "--hold", ORCH_LOCK], cwd=self.checkout(), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", env=child_env(), **HIDDEN)
        lines = r.stdout.strip().splitlines()
        if r.returncode == 0:
            return lines, False
        return lines if any(ln.startswith("FAILED") for ln in lines) else lines + ["FAILED: %s" % r.stderr.strip()[-200:]], True

    # ------------------------------------------------------------ jobs
    def spawn(self, key, fn, *args):
        with self.mu:
            self.jobs[key] = threading.Thread(target=self.guard, args=(key, fn) + args, daemon=True)
            self.jobs[key].start()

    def guard(self, key, fn, *args):
        """A job's errors end that job; what it leaves is recorded for resume."""
        try:
            fn(*args)
        except Exception:
            with open(os.path.join(self.run_dir, "driver-error.log"), "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
            self.halt("driver error in %s: %s" % (key, traceback.format_exc(limit=1).strip()[-300:]))
        finally:
            with self.mu:
                self.jobs.pop(key, None)
            self.wake.set()

    def decompose_job(self, item):
        if item.get("stage") == "decompose":
            self.decompose(item)
        with self.mu:
            self.cascade()

    def end_item(self, item, status, why):
        self.set(item, status=status, stop=why)
        self.say("%s %s: %s" % (item["id"], status, why))

    # ------------------------------------------------------------ intake
    def inbox(self):
        """Spec lists waiting to join, oldest first: `batch` writes the first, `batch add` the rest."""
        return sorted(glob.glob(os.path.join(self.run_dir, "inbox", "*.json")))

    def take_inbox(self):
        """The oldest request: a retry is taken on the spot, a spec list goes to the order job."""
        for path in self.inbox():
            if "order" in self.jobs or self.b.get("halted"):
                return
            req = {}
            with contextlib.suppress(OSError, ValueError):
                with open(path, encoding="utf-8") as f:
                    req = json.load(f)
            if "retry" not in req:
                self.spawn("order", self.order_job, path)
                return
            if not self.retry_now(req["retry"]):
                return
            os.remove(path)

    def order_job(self, path):
        with open(path, encoding="utf-8") as f:
            req = json.load(f)
        specs, failed, tokens = [], [], {}
        for token in req["specs"]:
            spec, why = self.find_spec(token)
            if spec:
                specs.append(spec)
                tokens[spec] = token
            else:
                failed.append({"id": re.sub(r"[^\w-]", "_", token), "token": token, "spec": None, "kind": "task",
                               "status": "failed", "stop": why, "first": bool(req.get("first"))})
        plan = []
        if specs:
            plan = [{"spec": s, "kind": req["kind"], "after": []} for s in specs] if req.get("kind") else self.order(specs)
            if plan is None:
                return
        self.add_items([dict(self.new_item(p, req.get("first")), token=tokens[p["spec"]]) for p in plan] + failed, plan)
        os.remove(path)

    def find_spec(self, token):
        """(spec path, None), or (None, why). A token is a spec path, or a ticket whose spec is at
        `queue.spec_path`; a ticket with no spec yet gets one from a spec agent."""
        path = token if os.path.isfile(os.path.join(self.root, token)) else self.cfg["queue"]["spec_path"].format(id=token)
        path = fwd(os.path.abspath(os.path.join(self.root, path)))
        if os.path.isfile(path):
            return path, None
        adir = os.path.join(self.run_dir, "spec-" + re.sub(r"[^\w-]", "_", token))
        os.makedirs(adir, exist_ok=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        prompt = core.prompt_text("spec-ticket.md", ticket=token, path=path,
                                  source=self.cfg.get("spec_source") or "(none: use the project's tracker)")
        res = core.run_agent(self.cfg, adir, "spec", prompt, cwd=self.root)
        if os.path.isfile(path):
            return path, None
        return None, "no spec for %s: %s" % (token, (res["result"] or res["stderr"])[:300])

    def order(self, specs):
        """The order agent's plan for `specs`: [{spec, kind, after}], `after` naming specs of this list
        or ids of items already in the batch. None, with the batch halted, when it gave no usable one."""
        with self.mu:
            n = self.b["orders"] = self.b.get("orders", 0) + 1
            self.save()
        adir = fwd(os.path.join(self.run_dir, "order-%d" % n))
        os.makedirs(adir, exist_ok=True)
        rel = [fwd(os.path.relpath(s, self.root)) for s in specs]
        known = "\n".join("- `%s` (%s, %s): %s" % (i["id"], i["kind"], self.state(i), i.get("title") or "")
                          for i in self.items if i.get("spec")) or "(none)"
        prompt = core.prompt_text("order.md", specs="\n".join("- `%s`" % r for r in rel), known=known, out=adir + "/plan.json")
        started = wf_manifest.now()
        res = core.run_agent(self.cfg, adir, "order", prompt, cap=self.cfg["caps"]["order"], cwd=self.root)
        errors = ["no plan.json: %s" % (res["result"] or res.get("subtype") or res["stderr"])[:300]]
        if os.path.isfile(os.path.join(adir, "plan.json")):
            try:
                with open(os.path.join(adir, "plan.json"), encoding="utf-8") as f:
                    plan = json.load(f)
                errors = plan_errors(plan, rel, [i["id"] for i in self.items if i.get("spec")])
            except ValueError as e:
                errors = ["plan.json does not parse: %s" % e]
        self.phase("order", "fail" if errors else "pass", started, artifact=adir + "/plan.json", sessions=[core.session_record(res)])
        if errors:
            self.halt("the order agent's plan is unusable: %s" % "; ".join(errors))
            return None
        by_rel = dict(zip(rel, specs))
        return [{"spec": by_rel[p["spec"]], "kind": p["kind"], "after": p.get("after", [])} for p in plan["specs"]]

    def new_item(self, p, first):
        with open(p["spec"], encoding="utf-8") as f:
            text = f.read()
        facts = core.spec_facts(text, p["spec"])
        return {"id": wf_manifest.slug_from_spec(text), "spec": p["spec"], "kind": p["kind"], "status": "pending",
                "title": next((ln.strip().lstrip("#").strip() for ln in text.splitlines() if ln.strip()), ""),
                "ids": facts["ids"], "prefix": facts["prefix"], "first": bool(first),
                **({"stage": "decompose"} if p["kind"] == "epic" else {})}

    def add_items(self, new, plan=None):
        """Join `new`: numbered, ids made unique, `after` resolved to item numbers, a task's one unit
        made, waves assigned. `first` puts an item ahead of the other waiting specs of its wave."""
        with self.mu:
            taken = {i["id"] for i in self.items} | set(os.listdir(os.path.join(self.root, ".claude/wf/runs")))
            by_spec = {}
            for item in new:
                item["k"] = item["pos"] = max([i["k"] for i in self.items] or [0]) + 1
                base, n = item["id"], 1
                while item["id"] in taken:
                    n += 1
                    item["id"] = "%s-%d" % (base, n)
                taken.add(item["id"])
                if item["kind"] == "epic":
                    item["run_dir"] = fwd(os.path.join(self.root, ".claude/wf/runs", item["id"]))
                self.items.append(item)
                if item.get("spec"):
                    by_spec[fwd(os.path.relpath(item["spec"], self.root))] = item["k"]
                if item["kind"] == "task" and item.get("spec"):
                    self.subs.append({"n": max([s["n"] for s in self.subs] or [0]) + 1, "item": item["k"], "id": item["id"],
                                      "token": item.get("token"), "run_dir": ".claude/wf/runs/" + item["id"], "spec": item["spec"],
                                      "title": item["title"], "ids": item["ids"], "deps": [], "tier": None, "status": "pending"})
            ids = {i["id"]: i["k"] for i in self.items}
            for p in plan or []:
                item = next(i for i in self.items if i["k"] == by_spec[fwd(os.path.relpath(p["spec"], self.root))])
                item["after"] = [by_spec.get(a) or ids[a] for a in p["after"]]
            for item in sorted(self.items, key=lambda i: i["k"]):
                if item["status"] == "pending" and item["kind"] == "epic" and not os.path.exists(item["run_dir"]):
                    self.setup_epic(item)
            self.assign_waves()
            self.cascade()
        for item in new:
            after = ", after %s" % ", ".join(i["id"] for i in self.prereqs(item)) if item.get("after") else ""
            self.say("%s joins: %s, wave %d%s" % (item["id"], item["kind"], item["wave"], after))
        self.wake.set()

    def assign_waves(self):
        """An item keeps its wave while it runs, waits for the merge, landed or is done. Every other one,
        a parked spec `--retry` put back to merge among them, runs in the open wave if it is still
        running, else the next, and never before a wave after each of its prerequisites'."""
        with self.mu:
            open_wave = self.b.get("wave") or 1
            first = open_wave if self.b.get("wave_stage") in (None, "opening", "running") else open_wave + 1
            waves = {}
            for item in self.items:
                live = item["status"] == "active" and ("i%d" % item["k"] in self.jobs or "d%d" % item["k"] in self.jobs)
                kept = self.state(item) in ("landed", "done") or self.state(item) == "finished" and not item.get("parked")
                if item.get("wave") and (live or kept):
                    waves[item["k"]] = item["wave"]
            left = [i for i in sorted(self.items, key=lambda i: i["k"]) if i["k"] not in waves]
            while left:
                for item in list(left):
                    deps = [d for d in item.get("after", []) if self.item_k(d)]
                    if all(d in waves for d in deps):
                        item["wave"] = waves[item["k"]] = max([first] + [1 + waves[d] for d in deps])
                        left.remove(item)
            self.save()

    def setup_epic(self, item):
        """An epic's run dir: its own manifest and spec copy, as `wf_manifest setup` makes for a run."""
        core._capture(wf_manifest.main, ["setup", "--workflow", "epic", "--spec", item["spec"], "--run-dir", item["run_dir"],
                                         "--id", item["id"]])
        with open(os.path.join(item["run_dir"], "state.json"), "w", encoding="utf-8") as f:
            json.dump({"batch": True, "of": self.run_dir}, f)

    # ------------------------------------------------------------ resume
    def holds_state(self, item, slot):
        """Whether `item` has something in `slot` a resume must pick up there."""
        if item.get("slot") != slot["name"] or item["status"] not in ("active", "stopped"):
            return False
        units = self.units_of(item)
        if any(u["status"] in ("running", "stopped") and u.get("slot") == slot["name"] for u in units):
            return True
        if item["kind"] == "task":
            return bool(units) and units[0]["status"] == "built" and not item.get("tip")
        return any(u["status"] == "built" for u in units) or item["status"] == "stopped"

    def recover(self):
        """Pick up what a dead or stopped driver left: an in-flight merge undone, what landed read from
        git, leases kept only for specs with state in their slot (their job resumes there), and with
        `--retry` what stopped, parked, failed or was skipped put back to run."""
        if self.b.get("merging"):
            co = self.checkout()
            if merge_head(co):
                if core.held(ORCH_LOCK):
                    self.say("waits for pid %s still working in the orchestrator checkout" % ", ".join(map(str, core.lock_pids(ORCH_LOCK))))
                with core.lock(ORCH_LOCK):
                    pass
                self.abort_merge(co)
            self.set(self.b, merging=None)
        for item in self.items:
            if item["kind"] == "task" and not item.get("tip") and self.units_of(item) and self.units_of(item)[0]["status"] == "built" \
                    and not (item.get("slot") and self.slot_named(item["slot"]).get("lease") == "i%d" % item["k"]):
                item["tip"] = self.units_of(item)[0]["commit"]
        self.land_by_ancestry()
        later = []
        with self.mu:
            for s in self.b["slots"]:
                item = self.item_k(int(s["lease"][1:])) if str(s.get("lease") or "").startswith("i") else None
                if item and self.holds_state(item, s):
                    s["leased_at"] = time.time()
                else:
                    s.update(lease=None, leased_at=None)
            for u in self.subs:
                if u["status"] == "ticket_failed":
                    u["status"] = "landed"
            for item in list(self.items):
                item.pop("ticket_failed", None)
                slot = self.slot_named(item["slot"]) if item.get("slot") else None
                leased = bool(slot and slot.get("lease") == "i%d" % item["k"])
                units = self.units_of(item)
                if self.retry and not self.revive(item):
                    continue
                for u in units:
                    if u["status"] == "running" and not leased and not u.get("retry"):
                        u.update(status="pending", base=None, slot=None)
                if not leased and item["status"] == "active" and self.state(item) in ("active", "pending"):
                    if slot:
                        self.leave_slot(item, slot)
                    if item["kind"] == "task":
                        item["status"] = "pending"
                if leased and item["status"] == "active" and (self.retry or not any(u["status"] == "stopped" for u in units)):
                    later.append(("i%d" % item["k"], self.item_job, slot, item))
            if self.b.get("wave_stage") == "opening":
                self.b["wave_stage"] = "running"
            if self.retry:
                self.assign_waves()
                if self.b.get("wave_stage") in ("merging", "tickets"):
                    self.b["wave_stage"] = "running"
            if self.b.get("wave_stage") == "idle" and any(self.state(i) == "landed" for i in self.items):
                # Landed with its ticket not moved (a failed call, a kill): the closed wave's last step again.
                self.b["wave_stage"] = "tickets"
            self.cascade()
        if self.b.get("wave_stage") == "running" and self.b.get("wave_base"):
            for s in self.b["slots"]:
                if not s.get("head") or not self.on_wave(s):
                    self.align(s, self.b["wave_base"])
        for job in later:
            self.spawn(*job)

    def revive(self, item):
        """Put back to run what stopped, parked, failed or was skipped of one spec. False when the
        spec left the batch instead: its spec file was never written, so its token goes through
        intake again."""
        slot = self.slot_named(item["slot"]) if item.get("slot") else None
        leased = bool(slot and slot.get("lease") == "i%d" % item["k"])
        units = self.units_of(item)
        if item["status"] == "failed" and not item.get("spec"):
            self.items.remove(item)
            write_inbox(self.run_dir, {"specs": [item["token"]], "first": item.get("first")})
            return False
        if item["status"] in ("failed", "skipped"):
            item.update(status="pending", stop=None)
            if item["kind"] == "epic" and item.get("stage") == "decompose" and not os.path.exists(item["run_dir"]):
                self.setup_epic(item)
        if item["status"] == "stopped":
            item.update(status="active", stop=None)
        if any(u["status"] == "parked" for u in units):
            r = git(self.root, "rev-parse", "--verify", "-q", "refs/heads/%s" % item.get("parked"), check=False)
            if r.returncode == 0:
                item["tip"] = r.stdout.strip()
            for u in units:
                if u["status"] == "parked":
                    u["status"] = "built"
            item["stop"] = None
        for u in units:
            if u["status"] == "stopped" and not leased:
                u.update(status="pending", base=None, slot=None, stop=None)
            elif u["status"] == "stopped":
                # Its job resumes it in the slot it kept; meanwhile it is no reason to skip a dependent.
                u.update(status="running", stop=None, retry=True)
        if slot:
            slot.pop("unshelvable", None)
        return True

    def retry_now(self, ids):
        """`batch retry` on a running driver: the named specs, or every one that is stopped, parked,
        failed or skipped, go back to run without the driver being restarted. One that holds its slot
        resumes there; the others take the next free slot. False, with nothing done, while the job
        of one of them is still ending: the request is taken on a later pass."""
        with self.mu:
            hit = [i for i in list(self.items) if self.state(i) in ("dead", "skipped")
                   and (not ids or i["id"] in ids or i.get("token") in ids)]
            if any("i%d" % i["k"] in self.jobs for i in hit):
                return False
            for item in hit:
                slot = self.slot_named(item["slot"]) if item.get("slot") else None
                leased = bool(slot and slot.get("lease") == "i%d" % item["k"])
                if not self.revive(item):
                    continue
                self.say("%s is retried%s" % (item["id"], " in %s" % slot["name"] if leased else ""))
                if leased:
                    slot["leased_at"] = time.time()
                    self.spawn("i%d" % item["k"], self.item_job, slot, item)
                elif item["status"] == "active":
                    if slot:
                        self.leave_slot(item, slot)
                    if item["kind"] == "task":
                        item["status"] = "pending"
            if hit:
                self.assign_waves()
                self.cascade()
            self.save()
        self.wake.set()
        return True

    # ------------------------------------------------------------ the loop
    def loop(self):
        """Run the open wave, close it, open the next, until nothing runs and nothing more can start.
        A halt stops new work; what runs finishes and is recorded, and the wave does not merge. The
        time it took adds to the batch's wall time, against which a slot's idle time is reported."""
        t0 = time.time()
        while True:
            with self.mu:
                self.take_inbox()
                opened = False
                if not self.b.get("halted"):
                    stage = self.b.get("wave_stage")
                    if stage == "running":
                        self.start_decomposes()
                        self.dispatch()
                        if self.yield_slots():
                            # Before the wave is judged: the freed slot has a spec to take.
                            self.dispatch()
                        if self.wave_done():
                            self.b["wave_stage"] = stage = "merging"
                            self.save()
                            self.say("wave %d closes" % self.b["wave"])
                    if stage in ("merging", "building", "tickets"):
                        if not any(k == "wave" or k[0] in "id" for k in self.jobs):
                            self.spawn("wave", self.close_wave)
                    elif (stage == "idle" or stage == "running" and not self.wave_items()) and self.later():
                        self.open_wave(min(i["wave"] for i in self.later()))
                        opened = True
                if not self.jobs and not opened:
                    self.b["wall_s"] = round(self.b.get("wall_s", 0) + time.time() - t0)
                    self.save()
                    return
            self.wake.wait(1)
            self.wake.clear()

    def finish(self):
        with self.mu:
            self.cascade()
        halted = self.b.get("halted")
        if not halted and self.b.get("wave_stage") == "idle":
            tip = self.tip()
            for s in self.pool_left():
                self.align(s, tip)
        done = bool(self.items) and all(self.state(i) == "done" for i in self.items) and not halted and not self.inbox()
        if done:
            self.tree_review()
            if self.inbox():
                # Specs joined while the tree was read: they run, and the batch ends once more.
                return None
        self.m["status"] = "done" if done else "capped"
        self.save()
        self.report()
        if done:
            self.record_batch()
        return 0 if done else 2

    def report(self):
        b = self.b
        print("Outcome: %s, batch %s, integration %s at %s" % ("done" if self.m["status"] == "done" else "not done (%s)" % self.m["status"],
              self.m["id"], b["integration"], self.tip()[:8]))
        if b.get("halted"):
            print("Halted: %s" % b["halted"])
        for wave in sorted({i.get("wave") or 0 for i in self.items}):
            items = sorted((i for i in self.items if (i.get("wave") or 0) == wave), key=lambda i: (not i.get("first"), i.get("pos", i["k"])))
            states = [self.state(i) for i in items]
            counts = ", ".join("%d %s" % (states.count(s), s) for s in ("done", "landed", "finished", "active", "pending", "dead", "skipped")
                               if states.count(s))
            print("Wave %d: %s%s" % (wave, counts, " (open, %s)" % b.get("wave_stage") if wave == b.get("wave") and b.get("wave_stage") != "idle" else ""))
            for item in items:
                print("%s (%s, wave %d): %s%s" % (item["id"], item["kind"], wave, self.state(item),
                                                 "; %s" % item["stop"] if item.get("stop") else ""))
                if item.get("slot"):
                    print("  Slot: %s" % item["slot"])
                if item.get("parked"):
                    print("  Parked: branch %s, ticket untouched" % item["parked"])
                if item.get("shelved"):
                    sh = item["shelved"]
                    print("  Shelved out of %s for waiting work: tree at %s, run at %s" % (
                        sh["slot"], sh.get("rescue") or "(it was clean)", ", ".join(sh.get("runs") or []) or "(none)"))
                if item.get("record"):
                    print("  Record: %s" % item["record"])
                if item.get("tracker"):
                    print("  Tracker: %s" % "; ".join(item["tracker"]))
                if item.get("drive"):
                    print("  Drive: %s" % item["drive"]["line"])
                    for line in item["drive"]["failed"]:
                        print("  Drive failed: %s" % line[2:])
                for s in self.units_of(item):
                    print("  " + self.unit_line(s))
        for path in self.inbox():
            print("Waiting to join: %s" % fwd(os.path.relpath(path, self.root)))
        if self.decision_count():
            self.write_decisions()
            print("Decisions made without the user: %d, in full in %s" % (
                self.decision_count(), fwd(os.path.relpath(os.path.join(self.run_dir, core.DECISIONS), self.root))))
            for r in self.b.get("rulings", []):
                for d in r["decisions"]:
                    print("  %s: %s -> %s (%s)" % (r["where"], d["question"].splitlines()[0][:200], d["choice"], core.ruling_tag(d)))
            for s in self.subs:
                for d in s.get("decisions") or []:
                    print("  %s (%s): %s -> %s (%s)" % (self.label(s), d["phase"], d["question"].splitlines()[0][:200], d["choice"],
                                                       core.ruling_tag(d)))
        for tr in b.get("tree_reviews") or []:
            span = " (%s..%s)" % (tr["base"][:8], tr["tip"][:8]) if tr.get("tip") else ""
            print("Tree review%s: %s" % (span, tr["line"]))
            for f in tr.get("files") or []:
                print("  Draft spec: %s" % f)
            for ln in tr.get("drafts") or []:
                print("  Draft: %s" % ln)
            for ln in tr.get("user") or []:
                print("  For the user: %s" % ln)
            if tr.get("strays"):
                print("  Left in the checkout by the review, not undone: %s" % ", ".join(tr["strays"][:8]))
        print("Slots (driver ran %ss): %s" % (b.get("wall_s", 0), ", ".join("%s busy %ss, idle %ss, %ss own gate wait%s" % (
            s["name"], s.get("busy_s", 0), max(0, b.get("wall_s", 0) - s.get("busy_s", 0)), s.get("run_gate_wait_s", 0),
            ", out: %s" % s["out"] if s.get("out") else "") for s in b["slots"])))
        if self.m["status"] != "done":
            retry = any(s["status"] in ("parked", "stopped") for s in self.subs) or any(
                self.state(i) in ("dead", "skipped") for i in self.items)
            print("Continue with: wf2.py resume %s%s" % (fwd(os.path.relpath(self.run_dir, self.root)), " --retry" if retry else ""))

    def unit_line(self, s):
        head = "%s (%s)" % (self.label(s), s["status"])
        if s["status"] in ("landed", "closed", "ticket_failed"):
            detail = "at %s" % (s.get("commit") or "")[:8]
            if s.get("tracker"):
                detail += "; tracker: %s" % "; ".join(s["tracker"])
            if s["status"] == "ticket_failed":
                detail += "; `wf2.py resume` retries the ticket call"
        elif s["status"] == "parked":
            detail = "branch %s, ticket untouched: %s" % (self.item_of(s).get("parked"), self.item_of(s).get("stop"))
        elif s["status"] == "stopped":
            detail = "ticket untouched: %s" % s.get("stop")
            if s.get("slot"):
                detail += "; continue in %s with `wf2.py resume %s`" % (self.slot_named(s["slot"])["path"], s.get("run_dir"))
        elif s["status"] == "built":
            detail = "built at %s, not landed" % (s.get("commit") or "")[:8]
        else:
            detail = "not run"
        return "%s: %s" % (head, detail)

    def run(self):
        try:
            self.recover()
            if not self.b.get("wave"):
                self.open_wave(1)
            while True:
                self.loop()
                code = self.finish()
                if code is not None:
                    return code
        except (GitError, SlotRefused, OSError) as e:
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


def slot_problem(s, integration, root, keep=()):
    """Why a slot cannot join the pool: no worktree, dirty, used elsewhere, or holding commits a move
    would leave on no branch. None when it can."""
    if s["branch"] == integration:
        return "has the integration branch as its own"
    if not any(same_path(p, s["path"]) for p, _ in worktrees(root)):
        return "is no worktree: run `wf2.py slot add %s`" % s["path"]
    elsewhere = [p for p, br in worktrees(root) if br == s["branch"] and not same_path(p, s["path"])]
    if elsewhere:
        return "has its branch %s checked out at %s" % (s["branch"], elsewhere[0])
    if core.held(slot_lock(s)):
        return "is in use by pid %s" % ", ".join(map(str, core.lock_pids(slot_lock(s))))
    dirt = dirty_paths(s["path"])
    if dirt:
        return "is dirty: %s" % ", ".join(dirt[:8])
    tip = unmerged_tip(s, guard_refs(root, integration), root, keep)
    if tip:
        return "holds %s on %s, which is not on %s" % (tip[:8], s["branch"], integration)
    return None


def integration_problem(integration, root, slots, dirt=True):
    """Why the waves cannot merge into the orchestrator checkout: the integration branch is checked
    out nowhere, in a slot, or where tracked files have changes. None when they can."""
    co = checkout_of(root, integration)
    if not co:
        return "the integration branch %s is checked out in no worktree; check it out in the repo root" % integration
    if any(same_path(co, s["path"]) for s in slots):
        return "the integration branch %s is checked out in the slot %s" % (integration, co)
    changed = dirty_paths(co, untracked=False) if dirt else []
    if changed:
        return "the integration checkout %s has changes: %s" % (co, ", ".join(changed[:8]))
    return None


def batch_dir(root):
    while True:
        run_dir = fwd(os.path.abspath(os.path.join(root, ".claude/wf/runs", "batch-%s" % time.strftime("%Y%m%d-%H%M%S"))))
        try:
            os.makedirs(run_dir)
            return run_dir
        except FileExistsError:
            time.sleep(1)


def write_inbox(run_dir, req):
    os.makedirs(os.path.join(run_dir, "inbox"), exist_ok=True)
    name = "%s-%d.json" % (time.strftime("%Y%m%d-%H%M%S"), os.getpid())
    tmp = os.path.join(run_dir, "inbox", name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(req, f)
    os.replace(tmp, os.path.join(run_dir, "inbox", name))


def drive_batch(cfg, run_dir, root, retry=False):
    """Run the batch at `run_dir` under the repo's one driver lock. Each slot is judged on its own:
    one that cannot join stays out, and the batch runs on the rest."""
    with core.claim([DRIVER_LOCK]) as busy:
        if busy:
            print("Outcome: not run. A wf2 driver is already running in this repo; add specs to its batch with "
                  "`wf2.py batch add`.")
            return 2
        m = wf_manifest.load(run_dir)
        batch = Batch(cfg, run_dir, m, root, retry=retry)
        b = m["batch"]
        # A merge a dead driver left is the dirt recover undoes first.
        problem = integration_problem(b["integration"], root, b["slots"], dirt=not b.get("merging"))
        if problem:
            print("Outcome: halted, nothing run. %s" % problem)
            return 2
        keep = batch.known_commits()
        for s in b["slots"]:
            if s.get("lease") is None:
                s["out"] = slot_problem(s, b["integration"], root, keep)
                if s["out"]:
                    print("wf2 batch: slot %s stays out of the pool: %s" % (s["name"], s["out"]))
        if not batch.pool_left():
            print("Outcome: halted, nothing run. No slot can join the pool.")
            return 2
        m["status"] = "running"
        b["halted"] = None
        batch.save()
        return batch.run()


def cmd_batch(cfg, a):
    sys.stdout.reconfigure(errors="replace")
    exempt_dirt(cfg)
    root = repo_root()
    if a.specs[0] == "add":
        return cmd_batch_add(cfg, a, root)
    if a.specs[0] == "retry":
        return cmd_batch_retry(cfg, a, root)
    if core.held(DRIVER_LOCK):
        print("Outcome: not run. A wf2 driver is already running in this repo; add specs to its batch with "
              "`wf2.py batch add`.")
        return 2
    integration = integration_branch(cfg, a, root)
    slots = [slot_from_def(d, root) for d in cfg["slots"]["defs"]]
    if not slots:
        print("Outcome: not run. No slot under wf2.slots.defs; add one with `wf2.py slot add <path>`.")
        return 2
    problem = integration_problem(integration, root, slots)
    if problem:
        print("Outcome: not run. %s" % problem)
        return 2
    run_dir = batch_dir(root)
    wf_manifest.create_manifest(run_dir, os.path.basename(run_dir), "batch", "-", 3, False)
    m = wf_manifest.load(run_dir)
    m["items"], m["subtasks"] = [], []
    m["batch"] = {"integration": integration, "start": out(root, "rev-parse", "refs/heads/" + integration), "slots": slots,
                  "cap": a.slots or cfg["slots"]["default"] or len(slots), "halted": None, "wave": None, "wave_stage": None,
                  "wave_base": None, "built_at": None, "merging": None,
                  "options": {"tier": a.tier, "no_review": a.no_review, "no_ticket": a.no_ticket}}
    wf_manifest.save(run_dir, m)
    with open(os.path.join(run_dir, "state.json"), "w", encoding="utf-8") as f:
        json.dump({"batch": True}, f)
    write_inbox(run_dir, {"specs": a.specs, "kind": a.kind})
    return drive_batch(cfg, run_dir, root)


def cmd_batch_add(cfg, a, root):
    """Specs join the running batch, or the latest one when no driver runs (which this one then
    drives). The driver orders them in against what the batch already holds."""
    specs = a.specs[1:]
    if not specs:
        raise SystemExit("wf2 batch add: name the specs to add")
    runs = os.path.join(root, ".claude/wf/runs")
    batches = sorted(d for d in os.listdir(runs) if d.startswith("batch-")) if os.path.isdir(runs) else []
    target = a.to or (batches[-1] if batches else None)
    if not target:
        raise SystemExit("wf2 batch add: no batch to add to; start one with `wf2.py batch <specs>`")
    run_dir = fwd(os.path.abspath(target if os.path.isdir(target) else os.path.join(runs, target)))
    write_inbox(run_dir, {"specs": specs, "kind": a.kind, "first": a.first})
    rel = fwd(os.path.relpath(run_dir, root))
    if core.held(DRIVER_LOCK):
        print("Added to %s; the running driver orders them in." % rel)
        return 0
    print("Added to %s; no driver runs, so this one drives the batch." % rel)
    return drive_batch(cfg, run_dir, root)


def latest_batch(root, to):
    runs = os.path.join(root, ".claude/wf/runs")
    batches = sorted(d for d in os.listdir(runs) if d.startswith("batch-")) if os.path.isdir(runs) else []
    target = to or (batches[-1] if batches else None)
    if not target:
        return None
    return fwd(os.path.abspath(target if os.path.isdir(target) else os.path.join(runs, target)))


def cmd_batch_retry(cfg, a, root):
    """Put the batch's stopped, parked, failed and skipped specs back to run, all or the named ones.
    A running driver takes the request as it is; with none running this is `resume --retry`."""
    run_dir = latest_batch(root, a.to)
    if not run_dir:
        raise SystemExit("wf2 batch retry: no batch to retry")
    rel = fwd(os.path.relpath(run_dir, root))
    if core.held(DRIVER_LOCK):
        write_inbox(run_dir, {"retry": a.specs[1:]})
        print("Asked the running driver of %s to retry %s." % (rel, ", ".join(a.specs[1:]) or "what stopped"))
        return 0
    print("No driver runs; resuming %s with --retry." % rel)
    return drive_batch(cfg, run_dir, root, retry=True)


def cmd_resume(cfg, a):
    """Resume a batch; an epic's run dir names the batch it belongs to."""
    sys.stdout.reconfigure(errors="replace")
    exempt_dirt(cfg)
    run_dir = fwd(os.path.abspath(a.run_dir))
    with open(os.path.join(run_dir, "state.json"), encoding="utf-8") as f:
        run_dir = json.load(f).get("of") or run_dir
    if "items" not in wf_manifest.load(run_dir):
        print("Outcome: not run. %s is a batch from before the slot pool; finish it with that driver." % a.run_dir)
        return 2
    return drive_batch(cfg, run_dir, repo_root(), retry=a.retry)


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
        print("WARNING: seeding left the slot dirty, a batch keeps it out of the pool: %s" % ", ".join(dirt[:8]))
        code = code or 1
    if not d:
        print("Add to wf2.slots.defs: %s" % json.dumps({"path": fwd(path), "branch": slot["branch"]}))
    return code


def add_parsers(sub):
    p = sub.add_parser("batch", help="wf2.py batch <specs...> | wf2.py batch add <specs...> [--first] [--to <batch>] | "
                                     "wf2.py batch retry [<spec-id>...] [--to <batch>]")
    p.add_argument("specs", nargs="+", help="ticket ids or spec paths; `add` first joins them to a batch, `retry` first puts "
                                            "the batch's stopped specs (all, or those named) back to run")
    p.add_argument("--slots", type=int, help="how many slots run at once (default wf2.slots.default)")
    p.add_argument("--kind", choices=["task", "epic"], help="every spec is this kind; no order agent runs")
    p.add_argument("--first", action="store_true", help="add: ahead of every spec still waiting")
    p.add_argument("--to", help="add: the batch dir or name, instead of the latest")
    p.add_argument("--tier", choices=["simple", "task", "large"])
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--no-ticket", action="store_true")
    p.add_argument("--integration", help="branch the waves merge into, checked out in the orchestrator checkout "
                                         "(default wf2.slots.integration or the current one)")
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
