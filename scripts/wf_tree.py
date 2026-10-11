#!/usr/bin/env python3
"""Deterministic git working-tree operations for workflow runs: baseline
snapshot, changed-since-baseline set difference, content-only tree hash, and
staging. These were model-side set arithmetic in the orchestrator prompts --
exactly the mechanical steps a model fumbles silently. Run from the repo root.
Python 3 stdlib only. JSON on stdout."""
import argparse
import json
import os
import subprocess
import sys
import tempfile

BASELINE = "pre-run-tree.txt"


def git(*args, env=None):
    # quotePath=false: git otherwise octal-escapes non-ASCII paths and quotes
    # them, which breaks path-set comparison against the baseline file.
    r = subprocess.run(("git", "-c", "core.quotePath=false") + args,
                       capture_output=True, text=True, encoding="utf-8", env=env)
    if r.returncode != 0:
        raise SystemExit("git %s failed: %s" % (args[0], r.stderr.strip()))
    return r.stdout


def status_text():
    # -uall lists untracked files individually instead of collapsing to `dir/`,
    # so the changed list is usable as retrieval --paths input.
    return git("status", "--porcelain", "-uall")


def unquote(p):
    """Undo porcelain v1 C-style quoting. quotePath=false only stops the octal
    escaping of non-ASCII bytes; a path holding a space, `"` or `\\` is still
    wrapped in double quotes and backslash-escaped, and the quoted form is no
    pathspec `git add` can match."""
    if len(p) < 2 or not (p.startswith('"') and p.endswith('"')):
        return p
    return (p[1:-1].encode("utf-8").decode("unicode_escape")
            .encode("latin-1").decode("utf-8"))


def paths_of(lines, both_sides=False):
    """Paths from porcelain v1 lines; rename lines carry `old -> new`."""
    out = []
    for line in lines:
        if not line.strip():
            continue
        p = line[3:]
        if " -> " in p:
            old, new = p.split(" -> ", 1)
            out.extend([unquote(old), unquote(new)] if both_sides else [unquote(new)])
        else:
            out.append(unquote(p))
    return out


def write_baseline(run_dir):
    text = status_text()  # captured before the baseline file itself exists
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, BASELINE), "w", encoding="utf-8") as f:
        f.write(text)


def compute_changed(run_dir):
    prefix = git("rev-parse", "--show-prefix").strip()
    if prefix:
        # Porcelain paths are root-relative while `git add` pathspecs and the
        # run-dir exclusion below are cwd-relative: from a subdirectory every
        # path would miss.
        raise SystemExit("run from the repo root, not from %s" % prefix)
    bp = os.path.join(run_dir, BASELINE)
    if not os.path.exists(bp):
        # Without the baseline the base set is empty and every dirty path in the
        # repo counts as this run's work -- the sweeping `git add` this tool
        # exists to prevent. Archive deletes the baseline, so stage/changed must
        # run against the original run dir, before archive.
        raise SystemExit("no %s in %s -- refusing to treat all repo dirt as run work"
                         % (BASELINE, run_dir))
    with open(bp, encoding="utf-8") as f:
        base_lines = f.read().splitlines()
    base = set(paths_of(base_lines, both_sides=True))

    def pre_dirty(p):
        # A baseline written without -uall collapses an untracked dir to
        # `dir/`; files under it are still pre-run dirt, not this run's work.
        return p in base or any(b.endswith("/") and p.startswith(b) for b in base)

    # The run dir's own bookkeeping (manifest, spec, logs) is neither this
    # run's code change nor pre-run dirt -- staging covers it via --extra.
    rel_run = os.path.relpath(run_dir).replace("\\", "/") + "/"
    cur = [p for p in paths_of(status_text().splitlines())
           if not p.startswith(rel_run)]
    return {"changed": [p for p in cur if not pre_dirty(p)],
            "pre_dirty": [p for p in cur if pre_dirty(p)]}


def cmd_baseline(a):
    write_baseline(a.run_dir)


def cmd_changed(a):
    print(json.dumps(compute_changed(a.run_dir), indent=2))


def tree_hash():
    """Content hash of the working tree via a throwaway index: stable across a
    commit (HEAD moves, the materialized tree does not), which is exactly the
    'compare content, not commits' check the epic skip rule needs. Workflow
    bookkeeping (`.claude/wf`: manifests, verify logs, smoke state) is excluded --
    the manifest is written between recording a hash and comparing against it
    (including by the very call that stores the hash), so including it would make
    every comparison unequal and the skip rule dead code. The tree object is
    persisted by write-tree, so two recorded hashes can be diffed later."""
    fd, tmp = tempfile.mkstemp(prefix="wfidx")
    os.close(fd)
    os.unlink(tmp)  # git refuses a zero-byte index file; absent is fine
    env = dict(os.environ, GIT_INDEX_FILE=tmp)
    try:
        git("add", "-A", env=env)  # empty index + add -A = full worktree snapshot
        git("rm", "--cached", "-r", "-q", "--ignore-unmatch", ".claude/wf", env=env)
        return git("write-tree", env=env).strip()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def cmd_tree_hash(a):
    print(tree_hash())


COMMENT_PREFIXES = ("//", "/*", "*", "*/", "#", "<!--", "-->")
PROSE_EXT = (".md", ".txt")


def classify_delta(since):
    """Diff the recorded swept tree against the tree now, and say whether every
    changed line is comment or prose: the case where re-running a test suite
    proves nothing. A binary change or any non-comment source line flips it."""
    now = tree_hash()
    if since == now:
        return {"since": since, "now": now, "files": [], "comment_only": True, "code_lines": []}
    patch = git("diff-tree", "-r", "-p", "--no-color", since, now)
    files, code_lines, path = [], [], None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            path = line.split(" b/", 1)[1]
            files.append(path)
            continue
        if line.startswith("Binary files"):
            code_lines.append("%s: binary" % path)
            continue
        if not line or line[0] not in "+-" or line.startswith(("+++", "---")):
            continue
        body = line[1:].strip()
        if not body or path.lower().endswith(PROSE_EXT) or body.startswith(COMMENT_PREFIXES):
            continue
        code_lines.append("%s: %s" % (path, line))
    return {"since": since, "now": now, "files": files,
            "comment_only": not code_lines, "code_lines": code_lines[:20]}


def cmd_delta(a):
    print(json.dumps(classify_delta(a.since), indent=2))


def split_unmatched(paths):
    """Split paths into those `git add -A` can match -- on disk, or with an
    index entry at or under the path, which is how it stages a worktree
    deletion -- and those it would reject with 'pathspec did not match any
    files'. A `git rm`'d file is in the second set: its deletion is already in
    the index, so there is nothing left to add."""
    if not paths:
        return [], []
    indexed = [i for i in git("ls-files", "-z", "--", *paths).split("\0") if i]
    keep, unmatched = [], []
    for p in paths:
        q = p.rstrip("/")
        if os.path.lexists(p) or any(i == q or i.startswith(q + "/") for i in indexed):
            keep.append(p)
        else:
            unmatched.append(p)
    return keep, unmatched


def cmd_stage(a):
    d = compute_changed(a.run_dir)
    to_add, unmatched = split_unmatched(d["changed"] + list(a.extra))
    for p in unmatched:
        print("wf_tree stage: skip %s -- neither on disk nor in the index "
              "(already-staged deletion, or no such path)" % p, file=sys.stderr)
    if to_add:
        git("add", "-A", "--", *to_add)
    print(json.dumps({"staged": d["changed"], "extras": a.extra,
                      "pre_dirty_skipped": d["pre_dirty"],
                      "unmatched_skipped": unmatched}, indent=2))


def selftest():
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as td:
        try:
            os.chdir(td)
            subprocess.run(["git", "init", "-q"], check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "config", "user.name", "t"], check=True)
            with open("tracked.txt", "w") as f:
                f.write("v1\n")
            subprocess.run(["git", "add", "-A"], check=True)
            subprocess.run(["git", "commit", "-qm", "init"], check=True)

            # Pre-run dirt: one modified tracked file, one untracked file.
            with open("tracked.txt", "w") as f:
                f.write("v2\n")
            with open("predirty.txt", "w") as f:
                f.write("x\n")
            run = os.path.join(td, "run1")
            write_baseline(run)

            # Run-time changes: a new file, plus a file under a dir the
            # baseline recorded collapsed (old-format baseline compat).
            with open(os.path.join(run, BASELINE), "a") as f:
                f.write("?? newdir/\n")
            os.makedirs("newdir")
            with open(os.path.join("newdir", "under.txt"), "w") as f:
                f.write("x\n")
            with open("runfile.txt", "w") as f:
                f.write("x\n")
            d = compute_changed(run)
            assert d["changed"] == ["runfile.txt"], d
            assert sorted(d["pre_dirty"]) == ["newdir/under.txt", "predirty.txt",
                                              "tracked.txt"], d

            # Rename detection: both sides of `old -> new` count as baseline paths.
            assert paths_of(["R  a.txt -> b.txt"], both_sides=True) == ["a.txt", "b.txt"]
            assert paths_of(["R  a.txt -> b.txt"]) == ["b.txt"]

            # tree-hash: stable across a commit, changed by a content edit.
            import io
            import contextlib

            def th():
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    cmd_tree_hash(None)
                return buf.getvalue().strip()

            h1 = th()
            subprocess.run(["git", "add", "-A"], check=True)
            subprocess.run(["git", "commit", "-qm", "mid"], check=True)
            assert th() == h1, "a commit moves HEAD, not content"
            # Bookkeeping writes (manifest updates, verify logs) must not move
            # the hash -- the epic skip rule compares across exactly such writes.
            os.makedirs(os.path.join(".claude", "wf", "runs", "e1"))
            with open(os.path.join(".claude", "wf", "runs", "e1", "manifest.json"), "w") as f:
                f.write("{}")
            assert th() == h1, "a .claude/wf write must not change the hash"
            with open("runfile.txt", "w") as f:
                f.write("y\n")
            assert th() != h1, "a content edit must change the hash"
            # delta: a prose/comment-only change classifies as comment_only,
            # a code line does not; untracked additions are seen too.
            h2 = th()
            with open("notes.md", "w") as f:
                f.write("prose\n")
            with open("src.cs", "w") as f:
                f.write("// just a comment\n")
            d = classify_delta(h2)
            assert d["comment_only"] and sorted(d["files"]) == ["notes.md", "src.cs"], d
            with open("src.cs", "a") as f:
                f.write("int x = 1;\n")
            d = classify_delta(h2)
            assert not d["comment_only"] and d["code_lines"] == ["src.cs: +int x = 1;"], d
            assert classify_delta(th())["comment_only"], "no change is comment-only"

            # stage: run-changed file staged, pre-dirty file left alone.
            subprocess.run(["git", "reset", "-q"], check=True)
            with open("predirty2.txt", "w") as f:
                f.write("x\n")
            run2 = os.path.join(td, "run2")
            write_baseline(run2)
            with open("runfile2.txt", "w") as f:
                f.write("x\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["stage", "--run-dir", run2])
            staged = git("diff", "--cached", "--name-only").split()
            assert "runfile2.txt" in staged and "predirty2.txt" not in staged, staged
            assert json.loads(buf.getvalue())["pre_dirty_skipped"], "skips are reported"

            # stage with nothing changed and no extras must not invoke `git add --`.
            subprocess.run(["git", "reset", "-q"], check=True)
            run3 = os.path.join(td, "run3")
            write_baseline(run3)
            with contextlib.redirect_stdout(io.StringIO()):
                main(["stage", "--run-dir", run3])

            # stage with deletions: a `git rm`'d file is in neither worktree nor
            # index, so `git add -- <it>` would die on its pathspec; a plain
            # worktree deletion must still be staged; an added-then-deleted file
            # leaves the index; a path status quotes (space) is unquoted; an
            # --extra that does not exist is skipped, not fatal.
            subprocess.run(["git", "reset", "-q"], check=True)
            run4 = os.path.join(td, "run4")
            write_baseline(run4)
            subprocess.run(["git", "rm", "-q", "predirty.txt"], check=True)
            os.remove(os.path.join("newdir", "under.txt"))
            # Distinct contents: status would otherwise pair the staged
            # deletion with a same-content add as a rename and list only the
            # new side.
            with open("gone.txt", "w") as f:
                f.write("gone\n")
            subprocess.run(["git", "add", "gone.txt"], check=True)
            os.remove("gone.txt")
            with open("a b.txt", "w") as f:
                f.write("space\n")
            buf, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                main(["stage", "--run-dir", run4, "--extra", "no-such-extra.md"])
            z = git("diff", "--cached", "--no-renames", "--name-status", "-z").split("\0")
            idx = set(zip(z[0::2], z[1::2]))
            assert {("D", "predirty.txt"), ("D", "newdir/under.txt"),
                    ("A", "a b.txt")} <= idx, idx
            assert not any(p == "gone.txt" for _, p in idx), idx
            out = json.loads(buf.getvalue())
            assert out["unmatched_skipped"] == ["predirty.txt", "no-such-extra.md"], out
            assert "no-such-extra.md" in err.getvalue(), "skips are logged"

            # From a subdirectory the root-relative porcelain paths miss every
            # pathspec; refuse instead of skipping them all as unmatched.
            os.makedirs("sub")
            os.chdir("sub")
            try:
                compute_changed(run4)
                assert False, "a subdirectory cwd must refuse"
            except SystemExit as e:
                assert "repo root" in str(e), e
            finally:
                os.chdir(td)

            # a run dir without a baseline (e.g. already archived) must refuse,
            # not stage every dirty path in the repo.
            try:
                compute_changed(os.path.join(td, "no-such-run"))
                assert False, "missing baseline must refuse"
            except SystemExit as e:
                assert BASELINE in str(e)
        finally:
            os.chdir(cwd)
    print("wf_tree selftest OK")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--selftest"]:
        selftest()
        return
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("baseline", help="snapshot git status into <run-dir>/%s" % BASELINE)
    p.add_argument("--run-dir", required=True)
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser("changed", help="paths changed since the baseline, pre-dirty split out")
    p.add_argument("--run-dir", required=True)
    p.set_defaults(func=cmd_changed)

    p = sub.add_parser("tree-hash", help="content-only hash of the working tree")
    p.set_defaults(func=cmd_tree_hash)

    p = sub.add_parser("delta", help="files changed since a recorded tree hash, and whether only comments/prose changed")
    p.add_argument("--since", required=True, help="tree hash a sweep recorded")
    p.set_defaults(func=cmd_delta)

    p = sub.add_parser("stage", help="git add the changed-since-baseline paths plus --extra")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--extra", nargs="*", default=[])
    p.set_defaults(func=cmd_stage)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
