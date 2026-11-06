#!/usr/bin/env python3
"""KB health: staleness, size caps, dedup candidates, resident-context budget.

Detects and reports; /wf:kb applies fixes. Exports check_doc/keywords/keyword_overlap
for wf_gate.py. Python 3 stdlib only. JSON on stdout."""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_retrieve import parse_frontmatter, norm, glob_to_re, is_broad

VALID_FOLDERS = {"decisions", "domain", "conventions", "failure-modes"}
SIZE_CAP_LINES = 150
RESIDENT_CAP_BYTES = 10000
DEDUP_JACCARD = 0.5
STALE_AFTER_DAYS = 180
BROAD_RATIO = 0.20   # path globs matching more of the window's commits than this are broad
BROAD_WINDOW = 150   # most recent non-merge commits replayed

DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")


def verified_age_days(meta, today=None):
    """Days since the doc's `verified:` date, or None when it is absent or
    unparseable — those are reported as their own problem, not as staleness."""
    raw = meta.get("verified")
    if not isinstance(raw, str) or not DATE_RE.match(raw.strip()):
        return None
    try:
        stamped = date.fromisoformat(raw.strip())
    except ValueError:
        return None
    return ((today or date.today()) - stamped).days


def tracked_files(repo_root):
    """Repo-relative tracked paths from git, or None when git is unavailable --
    the glob-liveness check is skipped then, never guessed."""
    try:
        out = subprocess.run(["git", "-C", repo_root, "ls-files"],
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return [norm(l) for l in out.stdout.splitlines() if l]


def commit_files(repo_root, window=BROAD_WINDOW):
    """Changed-file sets of the last `window` non-merge commits (empty commits
    dropped), from one git call; None when git is unavailable."""
    try:
        out = subprocess.run(
            ["git", "-C", repo_root, "-c", "core.quotepath=off", "log", "-%d" % window,
             "--no-merges", "--name-only", "--pretty=format:%x01"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    commits = []
    for chunk in out.stdout.split("\x01"):
        files = {norm(l) for l in chunk.splitlines() if l.strip()}
        if files:
            commits.append(files)
    return commits


def broad_report(metas, commits):
    """(candidates, stale): docs whose path globs match more than BROAD_RATIO of
    commits and are not flagged, and docs flagged `broad: true` that no longer
    exceed it. A doc matches a commit when any changed file matches any glob."""
    if not commits:
        return [], []
    every = set().union(*commits)
    cand, stale = [], []
    for rel in sorted(metas):
        meta = metas[rel]
        trig = meta.get("triggers")
        pats = trig.get("paths") if isinstance(trig, dict) else None
        if not pats:
            continue
        rxs = [glob_to_re(p) for p in pats]
        hit = {f for f in every if any(rx.match(f) for rx in rxs)}
        ratio = sum(1 for c in commits if c & hit) / len(commits)
        entry = {"path": rel, "ratio": round(ratio, 2)}
        if is_broad(meta):
            if ratio <= BROAD_RATIO:
                stale.append(entry)
        elif ratio > BROAD_RATIO:
            cand.append(entry)
    return cand, stale


def add_broad_flag(raw):
    """Bytes of a doc with `broad: true` inserted right after its `triggers:`
    block, using that block's line ending. Everything else is byte-identical.
    Returns None when the doc has no frontmatter, no triggers block, or is
    already flagged."""
    text = raw.decode("utf-8", errors="surrogateescape")
    lines = text.splitlines(keepends=True)
    start = 1 if lines and lines[0].lstrip("﻿").rstrip("\r\n").rstrip() == "---" else None
    if start is None:
        return None
    end = next((i for i in range(start, len(lines))
                if lines[i].rstrip("\r\n").rstrip() == "---"), None)
    if end is None:
        return None
    trig = None
    for i in range(start, end):
        key = lines[i]
        if key[:1] in (" ", "\t") or not key.strip():
            continue
        if key.startswith("broad:"):
            return None
        if key.startswith("triggers:"):
            trig = i
    if trig is None:
        return None
    last = trig
    for i in range(trig + 1, end):
        if not lines[i].strip():
            continue
        if lines[i][:1] not in (" ", "\t"):
            break
        last = i
    eol = lines[last][len(lines[last].rstrip("\r\n")):] or "\n"
    lines.insert(last + 1, "broad: true" + eol)
    return "".join(lines).encode("utf-8", errors="surrogateescape")


def fix_broad(kb_dir, candidates):
    """Write `broad: true` into every candidate doc; returns the paths changed."""
    changed = []
    for c in candidates:
        fp = os.path.join(kb_dir, c["path"])
        with open(fp, "rb") as f:
            raw = f.read()
        new = add_broad_flag(raw)
        if new is not None and new != raw:
            with open(fp, "wb") as f:
                f.write(new)
            changed.append(c["path"])
    return changed


def check_doc(fp, kb_root, repo_root=".", today=None, tracked=None):
    """Violations for one doc. kb_root is the tree the folder rule is checked
    against (the real KB for kb_check, the staging dir for wf_gate). tracked,
    when given, is the repo file list for glob liveness -- a trigger glob
    matching zero tracked files is dead (the classic case: a bare directory
    glob with no trailing /**, which the anchored regex matches against
    nothing)."""
    with open(fp, encoding="utf-8", errors="replace") as f:
        meta, body = parse_frontmatter(f.read())
    if meta is None:
        return ["no frontmatter"], None
    problems = []
    trig = meta.get("triggers") or {}
    if not isinstance(trig, dict) or not (trig.get("keywords") or trig.get("paths")):
        problems.append("missing triggers")
    if isinstance(trig, dict) and tracked is not None:
        for pat in trig.get("paths") or []:
            rx = glob_to_re(pat)
            if not any(rx.match(p) for p in tracked):
                problems.append("dead path glob: %s (matches no tracked file -- "
                                "a bare directory needs a trailing /**)" % pat)
    if not meta.get("refs"):
        problems.append("missing refs")
    if not meta.get("verified"):
        problems.append("missing verified date")
    elif verified_age_days(meta, today) is None:
        problems.append("unparseable verified date: %s" % meta.get("verified"))
    else:
        age = verified_age_days(meta, today)
        if age > STALE_AFTER_DAYS:
            problems.append("stale: verified %d days ago (cap %d) -- re-confirm "
                            "against the code, then restamp" % (age, STALE_AFTER_DAYS))
        elif age < 0:
            problems.append("verified date is in the future: %s" % meta.get("verified"))
    if len(body.strip().splitlines()) > SIZE_CAP_LINES:
        # `size_exempt: <reason>` opts a doc out of the cap. A doc whose body IS a
        # machine-read contract -- embedded as a test resource and parsed row by row --
        # has no prose left to tighten: the lines ARE the data, and cutting them changes
        # what the test asserts. The reason is required so the exemption stays reviewable.
        reason = meta.get("size_exempt")
        if not (isinstance(reason, str) and reason.strip()):
            problems.append("body exceeds %d lines" % SIZE_CAP_LINES)
    folder = norm(os.path.relpath(fp, kb_root)).split("/")[0]
    if folder not in VALID_FOLDERS:
        problems.append("invalid folder: %s" % folder)
    for ref in meta.get("refs") or []:
        path, _, symbol = ref.partition("#")
        full = os.path.join(repo_root, path)
        if not os.path.isfile(full):
            problems.append("stale ref: %s" % ref)
            continue
        if symbol:
            with open(full, encoding="utf-8", errors="replace") as f:
                if symbol not in f.read():
                    problems.append("stale ref: %s" % ref)
    return problems, meta


def keywords(meta):
    trig = meta.get("triggers") or {}
    if not isinstance(trig, dict):
        return set()
    return {k.lower() for k in (trig.get("keywords") or [])}


def keyword_overlap(a, b):
    """Jaccard overlap of two keyword sets."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def scan(kb_dir, repo_root=".", residents=(), today=None):
    per_doc, metas = {}, {}
    tracked = tracked_files(repo_root)
    for root, _dirs, files in os.walk(kb_dir):
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            fp = os.path.join(root, name)
            rel = norm(os.path.relpath(fp, kb_dir))
            if "/" not in rel:
                continue  # files at KB root (e.g. README.md) are not docs
            problems, meta = check_doc(fp, kb_dir, repo_root, today, tracked)
            if problems:
                per_doc[rel] = problems
            if meta:
                metas[rel] = meta
    dedup = []
    rels = sorted(metas)
    for i, a in enumerate(rels):
        for b in rels[i + 1:]:
            ov = keyword_overlap(keywords(metas[a]), keywords(metas[b]))
            if ov >= DEDUP_JACCARD:
                dedup.append({"a": a, "b": b, "overlap": round(ov, 2)})
    resident = []
    for rp in residents:
        if os.path.isfile(rp):
            size = os.path.getsize(rp)
            resident.append({"path": norm(rp), "bytes": size,
                             "oversize": size > RESIDENT_CAP_BYTES})
    cand, stale = broad_report(metas, commit_files(repo_root))
    return {"problems": per_doc, "dedup_candidates": dedup, "resident": resident,
            "broad_candidates": cand, "broad_stale": stale}


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        kb = os.path.join(td, "kb")
        for d in ("failure-modes", "conventions", "misc"):
            os.makedirs(os.path.join(kb, d))
        os.makedirs(os.path.join(td, "src"))
        with open(os.path.join(td, "src", "x.py"), "w", encoding="utf-8") as f:
            f.write("def do_thing():\n    pass\n")

        # Fixed clock so the staleness assertions never drift with the calendar.
        now = date(2026, 6, 1)
        fresh = "2026-05-01"          # 31 days old
        long_ago = "2025-01-01"       # ~516 days old

        def doc(rel, name, kws, refs, body="Body.\n", verified=fresh, extra=""):
            with open(os.path.join(kb, rel), "w", encoding="utf-8") as f:
                f.write("---\nname: %s\ndescription: d\ntriggers:\n  keywords: [%s]\n"
                        "refs: [%s]\nverified: %s\n%s---\n%s"
                        % (name, ", ".join(kws),
                           ", ".join('"%s"' % r for r in refs), verified, extra, body))

        doc("failure-modes/good.md", "good", ["alpha", "beta"], ["src/x.py#do_thing"])
        doc("failure-modes/stale.md", "stale", ["gamma"], ["src/gone.py"])
        doc("misc/lost.md", "lost", ["delta"], ["src/x.py"])
        doc("conventions/dup1.md", "dup1", ["one", "two", "three"], ["src/x.py"])
        doc("conventions/dup2.md", "dup2", ["one", "two", "four"], ["src/x.py"])
        doc("failure-modes/fat.md", "fat", ["epsilon"], ["src/x.py"], body="x\n" * 200)
        doc("failure-modes/fatok.md", "fatok", ["epsilonok"], ["src/x.py"],
            body="x\n" * 200, extra="size_exempt: body is a machine-parsed contract\n")
        doc("failure-modes/fatblank.md", "fatblank", ["epsilonblank"], ["src/x.py"],
            body="x\n" * 200, extra='size_exempt: "  "\n')
        with open(os.path.join(kb, "README.md"), "w", encoding="utf-8") as f:
            f.write("format doc, not a KB doc\n")
        with open(os.path.join(td, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write("resident\n")

        # Edge cases for complete branch coverage
        # no frontmatter
        with open(os.path.join(kb, "failure-modes", "nofm.md"), "w", encoding="utf-8") as f:
            f.write("Just body, no frontmatter\n")
        # missing refs
        doc("conventions/norefs.md", "norefs", ["norefs_kw"], [])
        # symbol not in file
        doc("conventions/badsym.md", "badsym", ["badsym_kw"], ["src/x.py#missing_symbol"])
        # missing triggers (empty keywords and no paths)
        with open(os.path.join(kb, "failure-modes", "notrig.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: notrig\ndescription: d\ntriggers:\nrefs: [\"src/x.py\"]\n"
                    "verified: %s\n---\nBody.\n" % fresh)
        # staleness: past the cap, unparseable, absent, and in the future
        doc("conventions/old.md", "old", ["old_kw"], ["src/x.py"], verified=long_ago)
        doc("conventions/baddate.md", "baddate", ["baddate_kw"], ["src/x.py"],
            verified="last Tuesday")
        with open(os.path.join(kb, "conventions", "noverified.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: noverified\ndescription: d\ntriggers:\n"
                    "  keywords: [noverified_kw]\nrefs: [\"src/x.py\"]\n---\nBody.\n")
        doc("conventions/future.md", "future", ["future_kw"], ["src/x.py"],
            verified="2027-01-01")
        # large resident file
        with open(os.path.join(td, "LARGE.md"), "w", encoding="utf-8") as f:
            f.write("x" * 11000)
        # non-UTF-8 bytes in a doc body must not abort the scan (errors="replace")
        with open(os.path.join(kb, "failure-modes", "badenc.md"), "wb") as f:
            f.write(b"---\nname: badenc\ndescription: d\ntriggers:\n  keywords: [badenc_kw]\n"
                     b"refs: [\"src/x.py\"]\nverified: 2026-05-01\n---\nbad byte: \xff\xfe end\n")

        r = scan(kb, repo_root=td, residents=[os.path.join(td, "CLAUDE.md"), os.path.join(td, "LARGE.md")],
                 today=now)
        assert "failure-modes/good.md" not in r["problems"]
        assert any("stale ref" in p for p in r["problems"]["failure-modes/stale.md"])
        assert any("invalid folder" in p for p in r["problems"]["misc/lost.md"])
        assert any("exceeds" in p for p in r["problems"]["failure-modes/fat.md"])
        assert not any("exceeds" in p
                       for p in r["problems"].get("failure-modes/fatok.md", []))
        assert any("exceeds" in p for p in r["problems"]["failure-modes/fatblank.md"])
        assert not any(rel.startswith("README") for rel in r["problems"])
        assert r["dedup_candidates"] == [
            {"a": "conventions/dup1.md", "b": "conventions/dup2.md", "overlap": 0.5}]
        assert r["resident"][0]["oversize"] is False
        # Edge case assertions
        assert any("no frontmatter" in p for p in r["problems"]["failure-modes/nofm.md"])
        assert any("missing refs" in p for p in r["problems"]["conventions/norefs.md"])
        assert any("stale ref" in p for p in r["problems"]["conventions/badsym.md"])
        assert any("missing triggers" in p for p in r["problems"]["failure-modes/notrig.md"])
        assert r["resident"][1]["oversize"] is True
        assert "failure-modes/badenc.md" not in r["problems"]  # scan didn't crash and doc is clean
        # Staleness
        assert any("stale: verified" in p for p in r["problems"]["conventions/old.md"])
        assert any("unparseable verified date" in p
                   for p in r["problems"]["conventions/baddate.md"])
        assert any("missing verified date" in p
                   for p in r["problems"]["conventions/noverified.md"])
        assert any("future" in p for p in r["problems"]["conventions/future.md"])
        # A doc inside the cap is not flagged stale
        assert not any("stale: verified" in p
                       for p in r["problems"].get("failure-modes/good.md", []))
        # verified_age_days: fixed clock, and the None paths
        assert verified_age_days({"verified": "2026-05-01"}, now) == 31
        assert verified_age_days({"verified": "nonsense"}, now) is None
        assert verified_age_days({}, now) is None
        assert verified_age_days({"verified": "2026-13-45"}, now) is None

        # Glob liveness: a bare directory glob is dead, a /** glob is live;
        # tracked=None (no git) skips the check entirely.
        gd = os.path.join(kb, "failure-modes", "globs.md")
        with open(gd, "w", encoding="utf-8") as f:
            f.write("---\nname: globs\ndescription: d\ntriggers:\n"
                    "  keywords: [globs_kw]\n  paths: [\"src\", \"src/**\"]\n"
                    "refs: [\"src/x.py\"]\nverified: %s\n---\nBody.\n" % fresh)
        probs, _ = check_doc(gd, kb, td, now, tracked=["src/x.py"])
        assert any("dead path glob: src " in p for p in probs), probs
        assert not any("dead path glob: src/**" in p for p in probs), probs
        probs, _ = check_doc(gd, kb, td, now, tracked=None)
        assert not any("dead path glob" in p for p in probs), probs

        # broad: replay over a throwaway repo -- 9 of 10 commits touch src/, 1 touches rare/
        rp = os.path.join(td, "repo")
        os.makedirs(os.path.join(rp, "src"))
        os.makedirs(os.path.join(rp, "rare"))
        git = ["git", "-C", rp, "-c", "user.name=t", "-c", "user.email=t@t",
               "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
               "-c", "core.safecrlf=false"]
        subprocess.run(git + ["init", "-q"], check=True)
        for i in range(10):
            target = os.path.join(rp, "rare" if i == 5 else "src", "f.txt")
            with open(target, "a", encoding="utf-8") as f:
                f.write("%d\n" % i)
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-q", "-m", "c%d" % i], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "empty"], check=True)
        commits = commit_files(rp)
        assert len(commits) == 10, commits   # empty commit dropped

        def bmeta(glob, flagged=False):
            m = {"triggers": {"paths": [glob]}}
            if flagged:
                m["broad"] = "true"
            return m
        cand, stale = broad_report({
            "conventions/over.md": bmeta("src/**"),
            "conventions/under.md": bmeta("rare/**"),
            "conventions/flagged.md": bmeta("src/**", True),
            "conventions/stale.md": bmeta("rare/**", True),
            "conventions/nopaths.md": {"triggers": {"keywords": ["k"]}}}, commits)
        assert cand == [{"path": "conventions/over.md", "ratio": 0.9}], cand
        assert stale == [{"path": "conventions/stale.md", "ratio": 0.1}], stale
        assert broad_report({"x.md": bmeta("src/**")}, None) == ([], [])  # no git: fail open
        assert commit_files(os.path.join(td, "nogit")) is None

        # --fix-broad: one inserted line after the triggers block, all else byte-identical
        raw = (b"---\nname: o\ndescription: d\ntriggers:\n  keywords: [k]\n"
               b"  paths: [\"src/**\"]\nrefs: [\"src/x.py\"]\nverified: 2026-05-01\n---\nBody")
        new = add_broad_flag(raw)
        assert new == raw.replace(b"refs:", b"broad: true\nrefs:", 1), new
        assert add_broad_flag(new) is None
        crlf = raw.replace(b"\n", b"\r\n")
        assert add_broad_flag(crlf) == crlf.replace(b"refs:", b"broad: true\r\nrefs:", 1)
        last = b"---\nname: o\ntriggers:\n  paths: [\"src/**\"]\n---\nBody\n"
        assert add_broad_flag(last) == last.replace(b"---\nBody", b"broad: true\n---\nBody")
        assert add_broad_flag(b"no frontmatter\n") is None
        doc("conventions/over.md", "over", ["k"], ["src/x.py"])
        fixed = fix_broad(kb, [{"path": "conventions/over.md"}])
        assert fixed == ["conventions/over.md"]
        with open(os.path.join(kb, "conventions", "over.md"), encoding="utf-8") as f:
            assert "triggers:\n  keywords: [k]\nbroad: true\nrefs:" in f.read()
    print("kb_check selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kb-dir", default=".claude/kb")
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--resident", nargs="*",
                    default=["CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md"])
    ap.add_argument("--today", help="YYYY-MM-DD; override the staleness clock (testing)")
    ap.add_argument("--fix-broad", action="store_true",
                    help="write `broad: true` into every broad candidate, then report")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    today = date.fromisoformat(args.today) if args.today else None
    report = scan(args.kb_dir, args.repo_root, args.resident, today)
    if args.fix_broad:
        report["broad_fixed"] = fix_broad(args.kb_dir, report["broad_candidates"])
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
