#!/usr/bin/env python3
"""KB retrieval: the full-index listing a selection agent picks docs from,
plus the mechanical helpers (path-glob matching, per-phase filtering, retry
doc lists). The old keyword scorer remains for --top-n callers.

Home of the shared frontmatter parser (imported by kb_check.py and wf_gate.py).
Python 3 stdlib only. Output: JSON on stdout, except --index (plain text)."""
import argparse
import json
import os
import re
import sys

FRONT_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n?", re.DOTALL)


def _value(v):
    v = v.strip()
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [p.strip().strip("'\"") for p in inner.split(",")] if inner else []
    return v.strip("'\"")


def parse_frontmatter(text):
    """Parse the KB frontmatter subset: `key: scalar`, `key: [a, b]` inline lists,
    one nesting level (`triggers:` with indented children). Inline lists only --
    that is the format the writeback gate enforces. Returns (meta, body); meta is
    None when there is no frontmatter block."""
    m = FRONT_RE.match(text)
    if not m:
        return None, text
    meta, nested = {}, None
    for line in m.group(1).split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, val = line.strip().partition(":")
        if not sep:
            continue
        val = val.strip()
        if line[0] in " \t" and nested is not None:
            nested[key] = _value(val)
        elif val == "":
            meta[key] = nested = {}
        else:
            meta[key] = _value(val)
            nested = None
    return meta, text[m.end():]


def norm(path):
    p = path.replace("\\", "/")
    return p[2:] if p.startswith("./") else p


def glob_to_re(pat):
    """Glob -> compiled regex with ** support (fnmatch has none). Anchored both ends."""
    pat, out, i = norm(pat), [], 0
    while i < len(pat):
        if pat[i:i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif pat[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def is_broad(meta):
    """`broad: true` -- the doc's path globs cover too much of the repo to be a
    signal, so it never fires by path. The parser yields the scalar as a string."""
    v = meta.get("broad")
    return isinstance(v, str) and v.strip().lower() == "true"


def score(meta, task_text, paths):
    """Returns (score, path_hit). path_hit rides into the output so a
    description-level second filter knows which docs matched on the task's own
    files -- those must never be dropped on prose judgment alone."""
    trig = meta.get("triggers") or {}
    if not isinstance(trig, dict):
        return 0, False
    text = task_text.lower()
    # Keywords >= 5 chars match as word prefixes: agglutinative spec languages
    # (Hungarian: raktar -> raktarban/raktarrol) never match their stem whole-word.
    # Short keywords stay whole-word so "ui" cannot match "uint".
    s = 0
    for kw in trig.get("keywords") or []:
        k = re.escape(kw.lower())
        pat = r"\b%s" % k if len(kw) >= 5 else r"\b%s\b" % k
        if re.search(pat, text):
            s += 1
    # A path-trigger hit means the task touches the doc's own files -- a stronger
    # signal than one keyword in prose, so it must not lose a top-n tie to one.
    path_hit = False
    for pat in [] if is_broad(meta) else trig.get("paths") or []:
        rx = glob_to_re(pat)
        if any(rx.match(norm(p)) for p in paths):
            s += 2
            path_hit = True
    return s, path_hit


def wanted_by(meta, phase):
    """A doc with no `phases:` key is wanted by every phase -- tagging is opt-in,
    so an untagged KB behaves exactly as it did before phase filtering existed."""
    if not phase:
        return True
    declared = meta.get("phases")
    if not declared:
        return True
    if not isinstance(declared, list):
        declared = [declared]
    return phase in declared


def restrict(doc_paths, phase):
    """Filter an already-selected doc list by `phases:` frontmatter -- no
    scanning, no scoring. A doc without frontmatter (or without the key) was
    selected on judgment already and goes to every phase; only an explicit
    `phases:` that omits this phase drops it. Deleted files are reported, not
    silently skipped."""
    docs, missing = [], []
    for p in doc_paths:
        if not os.path.isfile(p):
            missing.append(norm(p))
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            meta, _ = parse_frontmatter(f.read())
        if meta is None or wanted_by(meta, phase):
            docs.append(norm(p))
    return {"docs": docs, "missing": missing}


def select_default(docs, cap=8):
    """Mechanical default selection over scored candidates: path_hit docs are
    protected (dropped last, and only to hold the cap), the rest fill by the
    existing score order. The caller's remaining job is judgment only -- veto or
    add by description. Dropped path_hits are surfaced so the report can name
    them instead of a silent drop losing a failure-mode doc."""
    hits = [d for d in docs if d["path_hit"]]
    rest = [d for d in docs if not d["path_hit"]]
    sel = (hits + rest)[:cap]
    return {"default_selection": [d["path"] for d in sel],
            "dropped_path_hits": [d["path"] for d in hits if d not in sel]}


def narrow(kb_line, appended):
    """The loop gate's retry doc lists, scripted. The review `KB:` line rides
    as-is into both phases (the reviewer's explicit call beats the `phases:`
    slice); newly appended docs filter per phase. Missing files are reported,
    never silently included."""
    toks = kb_line.replace(",", " ").split()
    explicit = [] if [t.lower() for t in toks] in ([], ["none"]) else [norm(t) for t in toks]
    out = {"explicit_missing": [p for p in explicit if not os.path.isfile(p)]}
    explicit = [p for p in explicit if os.path.isfile(p)]
    for ph in ("implement", "review"):
        r = restrict(appended, ph)
        out["appended_missing"] = r["missing"]
        out[ph] = explicit + [p for p in r["docs"] if p not in explicit]
    return out


HARVEST_RE = re.compile(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]{1,7}")


def harvest_paths(text):
    """Repo-relative file paths named in task text, kept only when they exist on
    disk -- a spec's prose names real seams, and a stale or invented path must
    not fire path triggers."""
    return sorted({norm(p) for p in HARVEST_RE.findall(text) if os.path.isfile(norm(p))})


def index(kb_dir, paths, phase=None, restrict_to=None, with_keywords=False, exclude=None):
    """The selection agent's input: one line per doc -- `path :: phases ::
    description`, with `[PATH-HIT]` appended when a path trigger matches one of
    the run's files. No scoring, no cap: the KB is small enough to read whole,
    and every mechanical cut this replaces has silently dropped a doc a run
    needed. phase filters by the `phases:` key (untagged docs always pass);
    restrict_to switches from a KB walk to the given already-selected files
    (missing ones become `# missing:` comment lines); with_keywords appends the
    trigger keywords as a fourth column -- the per-phase lazy doc lists use
    them as read-triggers against the symbols and errors in front of the agent.
    exclude drops already-selected docs, so a rerun agent reads only candidates."""
    if restrict_to is not None:
        files, missing = [], []
        for p in restrict_to:
            (files if os.path.isfile(p) else missing).append(norm(p))
    else:
        files, missing = [], []
        for root, _dirs, names in os.walk(kb_dir):
            files += [norm(os.path.join(root, n)) for n in sorted(names)]
    skip = {norm(p) for p in exclude or []}
    lines = []
    for fp in files:
        if not fp.endswith(".md") or fp in skip:
            continue
        with open(fp, encoding="utf-8", errors="replace") as f:
            meta, _ = parse_frontmatter(f.read())
        if not meta:
            continue  # README etc. -- not a doc
        if not wanted_by(meta, phase):
            continue
        trig = meta.get("triggers") or {}
        hit = False
        if isinstance(trig, dict) and paths and not is_broad(meta):
            for pat in trig.get("paths") or []:
                rx = glob_to_re(pat)
                if any(rx.match(norm(p)) for p in paths):
                    hit = True
                    break
        declared = meta.get("phases")
        if isinstance(declared, list):
            phases = ",".join(declared)
        else:
            phases = declared or "all"
        kw = ""
        if with_keywords:
            kws = trig.get("keywords") if isinstance(trig, dict) else None
            kw = " :: %s" % ", ".join(kws or [])
        lines.append("%s :: %s :: %s%s%s" % (
            fp, phases, meta.get("description", ""), kw,
            "  [PATH-HIT]" if hit else ""))
    return lines + ["# missing: %s" % p for p in missing]


def retrieve(kb_dir, task_text, paths, top_n=8, phase=None):
    scored = []
    for root, _dirs, files in os.walk(kb_dir):
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            fp = os.path.join(root, name)
            with open(fp, encoding="utf-8", errors="replace") as f:
                meta, _ = parse_frontmatter(f.read())
            if not meta or not wanted_by(meta, phase):
                continue
            s, path_hit = score(meta, task_text, paths)
            if s > 0:
                scored.append({"path": norm(fp), "score": s, "path_hit": path_hit,
                               "description": meta.get("description", ""),
                               "bytes": os.path.getsize(fp)})
    # Ties break by ascending size, not path: path-alphabetical made directory
    # names decide (failure-modes/ always lost to conventions/ in a score tie).
    scored.sort(key=lambda d: (-d["score"], d["bytes"], d["path"]))
    docs = scored[:top_n]
    # Surfaced, not silent: a hot area can match more docs than top_n; the caller
    # should know the cut happened rather than believe coverage was complete.
    return {"coverage": "matched" if docs else "none", "docs": docs,
            "dropped": max(0, len(scored) - top_n)}


def selftest():
    import tempfile
    doc = ("---\n"
           "name: session-token-refresh\n"
           "description: Why sessions refresh eagerly\n"
           "triggers:\n"
           '  paths: ["src/auth/**"]\n'
           "  keywords: [session, token]\n"
           'refs: ["src/auth/session.ts"]\n'
           "---\n"
           "Body.\n")
    meta, body = parse_frontmatter(doc)
    assert meta["name"] == "session-token-refresh"
    assert meta["triggers"]["keywords"] == ["session", "token"]
    assert meta["triggers"]["paths"] == ["src/auth/**"]
    assert meta["refs"] == ["src/auth/session.ts"]
    assert body == "Body.\n"
    assert parse_frontmatter("no frontmatter")[0] is None

    assert glob_to_re("src/auth/**").match("src/auth/session.ts")
    assert glob_to_re("src/auth/**").match("src/auth/deep/session.ts")
    assert not glob_to_re("src/auth/**").match("src/other/session.ts")
    assert glob_to_re("**/*.ts").match("a/b/c.ts")
    assert glob_to_re("**/*.ts").match("c.ts")
    assert glob_to_re("*.ts").match("c.ts") and not glob_to_re("*.ts").match("a/c.ts")

    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "failure-modes"))
        with open(os.path.join(td, "failure-modes", "auth.md"), "w", encoding="utf-8") as f:
            f.write(doc)
        r = retrieve(td, "fix the session bug", [])
        assert r["coverage"] == "matched" and r["docs"][0]["score"] == 1
        assert r["docs"][0]["bytes"] > 0
        assert r["docs"][0]["description"] == "Why sessions refresh eagerly"
        assert r["docs"][0]["path_hit"] is False
        assert r["dropped"] == 0
        # Prefix match for >=5-char keywords (agglutinative suffixes)
        r = retrieve(td, "sessions keep expiring", [])
        assert r["coverage"] == "matched" and r["docs"][0]["score"] == 1
        r = retrieve(td, "unrelated text", ["src\\auth\\session.ts"])  # backslash input
        assert r["coverage"] == "matched" and r["docs"][0]["score"] == 2  # path hit weighs 2
        assert r["docs"][0]["path_hit"] is True
        assert retrieve(td, "nothing relevant here", [])["coverage"] == "none"

        # Test score-desc/path-asc sort order and top-n cap
        doc2 = ("---\n"
                "name: z-doc\n"
                "triggers:\n"
                '  keywords: [session, token]\n'
                "---\n"
                "Body.\n")
        doc3 = ("---\n"
                "name: a-doc\n"
                "triggers:\n"
                '  keywords: [session, token]\n'
                "---\n"
                "Body.\n")
        with open(os.path.join(td, "failure-modes", "z.md"), "w", encoding="utf-8") as f:
            f.write(doc2)
        with open(os.path.join(td, "failure-modes", "a.md"), "w", encoding="utf-8") as f:
            f.write(doc3)
        # Test score-desc: all have score 2 now, verify bytes-asc tie-break --
        # z.md and a.md are identical in size and smaller than auth.md, so the
        # order must be (a, z, auth): bytes first, path only as a final tie.
        r = retrieve(td, "session token", [])
        assert len(r["docs"]) == 3
        assert r["docs"][0]["score"] == 2
        names = [os.path.basename(d["path"]) for d in r["docs"]]
        assert names == ["a.md", "z.md", "auth.md"], names
        # Test top-n cap: add more docs and cap at top_n=2
        for i in range(10):
            with open(os.path.join(td, "failure-modes", f"doc{i}.md"), "w", encoding="utf-8") as f:
                f.write(f"---\nname: doc{i}\ntriggers:\n  keywords: [token]\n---\nBody.\n")
        r = retrieve(td, "token", [], top_n=2)
        assert len(r["docs"]) == 2  # capped at top_n
        assert r["dropped"] > 0  # the cut is reported, not silent

        # Phase filtering: untagged docs are returned for every phase, so a KB
        # that has never been tagged retrieves identically with and without --phase.
        untagged = retrieve(td, "session token", [])
        assert retrieve(td, "session token", [], phase="review") == untagged
        with open(os.path.join(td, "failure-modes", "reviewonly.md"), "w",
                  encoding="utf-8") as f:
            f.write("---\nname: reviewonly\nphases: [review]\n"
                    "triggers:\n  keywords: [zzphase]\n---\nBody.\n")
        assert retrieve(td, "zzphase", [], phase="review")["docs"]
        assert not retrieve(td, "zzphase", [], phase="implement")["docs"]
        assert retrieve(td, "zzphase", [])["docs"]  # no --phase: no filtering

        # Non-UTF-8 bytes in a doc body must not abort the scan (errors="replace")
        bad = os.path.join(td, "failure-modes", "badenc.md")
        with open(bad, "wb") as f:
            f.write(b"---\nname: badenc\ntriggers:\n  keywords: [zzzscan]\n---\n"
                     b"body with a bad byte: \xff\xfe end\n")
        r = retrieve(td, "zzzscan", [])  # would raise UnicodeDecodeError pre-fix
        assert any(d["path"].endswith("badenc.md") for d in r["docs"])

        # restrict: pure frontmatter filter over an already-selected list.
        tagged = os.path.join(td, "failure-modes", "reviewonly.md")
        untagged = os.path.join(td, "failure-modes", "auth.md")
        bare = os.path.join(td, "bare.md")
        with open(bare, "w", encoding="utf-8") as f:
            f.write("no frontmatter at all\n")
        r = restrict([tagged, untagged, bare, os.path.join(td, "gone.md")], "implement")
        assert norm(tagged) not in r["docs"], "phases: [review] must drop implement"
        assert norm(untagged) in r["docs"], "untagged docs go to every phase"
        assert norm(bare) in r["docs"], "a selected doc without frontmatter stays"
        assert r["missing"] == [norm(os.path.join(td, "gone.md"))]
        r = restrict([tagged], "review")
        assert r["docs"] == [norm(tagged)]
        assert restrict([tagged, untagged], None)["docs"] == [norm(tagged), norm(untagged)]

        # select_default: path_hits protected past the cap, drops surfaced.
        def cand(path, score, hit):
            return {"path": path, "score": score, "path_hit": hit}
        docs = [cand("h1", 9, True), cand("n1", 8, False), cand("n2", 7, False),
                cand("h2", 1, True)]
        s = select_default(docs, cap=3)
        assert s["default_selection"] == ["h1", "h2", "n1"], s
        assert s["dropped_path_hits"] == [], s
        s = select_default([cand("h%d" % i, 9 - i, True) for i in range(5)], cap=3)
        assert s["default_selection"] == ["h0", "h1", "h2"], s
        assert s["dropped_path_hits"] == ["h3", "h4"], "over-cap path_hit drops are named"

        # narrow: KB line rides as-is into both phases; appended docs filter per
        # phase; 'none' means empty; missing files are reported, not included.
        s = narrow("none", [tagged, untagged])
        assert s["implement"] == [norm(untagged)], s  # reviewonly drops for implement
        assert s["review"] == [norm(tagged), norm(untagged)], s
        s = narrow("%s, %s" % (tagged, os.path.join(td, "gone.md")), [untagged])
        assert s["implement"] == [norm(tagged), norm(untagged)], \
            "an explicit KB-line doc beats its own phases: slice"
        assert s["explicit_missing"] == [norm(os.path.join(td, "gone.md"))], s
        assert narrow("NONE", [])["implement"] == []

        # index: one line per doc, phases column, [PATH-HIT] marker; README-style
        # files without frontmatter are skipped, nothing is capped or scored.
        lines = index(td, [])
        assert len(lines) >= 15  # every doc above, none dropped
        auth_line = next(l for l in lines if "auth.md" in l)
        assert " :: all :: Why sessions refresh eagerly" in auth_line
        assert "[PATH-HIT]" not in auth_line
        ro_line = next(l for l in lines if "reviewonly.md" in l)
        assert " :: review :: " in ro_line
        lines = index(td, ["src/auth/session.ts"])
        auth_line = next(l for l in lines if "auth.md" in l)
        assert auth_line.endswith("[PATH-HIT]"), auth_line
        with open(os.path.join(td, "README.md"), "w", encoding="utf-8") as f:
            f.write("no frontmatter\n")
        assert not any("README" in l for l in index(td, []))

        # index --phase: tagged docs filter, untagged always pass.
        lines = index(td, [], phase="implement")
        assert not any("reviewonly.md" in l for l in lines)
        assert any("auth.md" in l for l in lines), "untagged docs pass every phase"
        assert any("reviewonly.md" in l for l in index(td, [], phase="review"))

        # index --restrict-to: only the given docs, missing ones as comments.
        lines = index(td, [], restrict_to=[
            os.path.join(td, "failure-modes", "auth.md"),
            os.path.join(td, "gone.md")])
        assert len([l for l in lines if not l.startswith("#")]) == 1
        assert "auth.md ::" in lines[0]
        assert lines[-1].startswith("# missing: ") and "gone.md" in lines[-1]

        # index exclude: already-selected docs never reach a rerun's listing.
        lines = index(td, [], exclude=[os.path.join(td, "failure-modes", "auth.md")])
        assert not any("auth.md" in l for l in lines)
        assert any("reviewonly.md" in l for l in lines)

        # index --with-keywords: fourth column, [PATH-HIT] stays the last token.
        lines = index(td, ["src/auth/session.ts"], with_keywords=True)
        auth_line = next(l for l in lines if "auth.md" in l)
        assert " :: session, token  [PATH-HIT]" in auth_line, auth_line
        assert auth_line.endswith("[PATH-HIT]")
        ro_line = next(l for l in lines if "reviewonly.md" in l)
        assert ro_line.endswith(" :: zzphase"), ro_line

        # broad: true -- listed, never path-hit, never path-scored
        with open(os.path.join(td, "failure-modes", "broadone.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: broadone\ndescription: Broad doc\ntriggers:\n"
                    "  paths: [\"src/auth/**\"]\nbroad: true\n---\nBody.\n")
        lines = index(td, ["src/auth/session.ts"])
        b_line = next(l for l in lines if "broadone.md" in l)
        assert "[PATH-HIT]" not in b_line and "Broad doc" in b_line, b_line
        assert retrieve(td, "nothing", ["src/auth/session.ts"])["docs"] != [] and not any(
            d["path"].endswith("broadone.md")
            for d in retrieve(td, "nothing", ["src/auth/session.ts"])["docs"])
        assert is_broad({"broad": "true"}) and not is_broad({"broad": "false"}) \
            and not is_broad({})

        # harvest_paths: repo-relative only, and only paths that exist on disk
        cwd = os.getcwd()
        os.chdir(td)
        try:
            text = "see failure-modes/auth.md and bogus/never/there.cs plus notes.txt"
            assert harvest_paths(text) == ["failure-modes/auth.md"], harvest_paths(text)
        finally:
            os.chdir(cwd)
    print("kb_retrieve selftest OK")


def main(argv=None):
    # Descriptions carry Hungarian text; a cp125x console must not abort --index.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kb-dir", default=".claude/kb")
    ap.add_argument("--task-file", help="file containing the task text (e.g. the spec)")
    ap.add_argument("--task-text", default="")
    ap.add_argument("--paths", nargs="*", default=[],
                    help="repo-relative edited/target file paths")
    ap.add_argument("--top-n", type=int, default=8)
    ap.add_argument("--phase", help="keep only docs whose `phases:` lists this phase "
                                    "(docs without the key are kept for every phase)")
    ap.add_argument("--restrict-to", nargs="*",
                    help="already-selected doc paths: skip scan and scoring, output "
                         "the subset wanted by --phase")
    ap.add_argument("--select", action="store_true",
                    help="add a mechanical default selection (path_hits protected, "
                         "capped at 8) and the dropped-path_hit list to the output")
    ap.add_argument("--index", action="store_true",
                    help="print the full doc index (path :: phases :: description), "
                         "[PATH-HIT] marking docs whose path triggers match --paths "
                         "or a file path named in the task text; plain text, no "
                         "scoring, no cap. Composes with --phase (filter by the "
                         "phases: key), --restrict-to (index the given selected "
                         "docs instead of walking the KB), and --with-keywords")
    ap.add_argument("--exclude", nargs="*", default=[],
                    help="with --index: leave these doc paths out (a rerun's "
                         "already-selected list)")
    ap.add_argument("--with-keywords", action="store_true",
                    help="with --index: append the trigger keywords as a fourth "
                         ":: column (read-triggers for the per-phase doc lists)")
    ap.add_argument("--kb-line",
                    help="narrow mode: the review return's `KB:` line content "
                         "('none' or doc paths); with --appended, outputs the "
                         "per-phase retry doc lists")
    ap.add_argument("--appended", nargs="*", default=[],
                    help="narrow mode: docs newly appended by the failure retrieval rerun")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    if args.kb_line is not None:
        print(json.dumps(narrow(args.kb_line, args.appended), indent=2))
        return
    text = args.task_text
    if args.task_file:
        with open(args.task_file, encoding="utf-8") as f:
            text += "\n" + f.read()
    if args.index:
        if args.restrict_to is None and not os.path.isdir(args.kb_dir):
            print(json.dumps({"coverage": "none", "docs": [], "note": "kb dir missing"}))
            return
        paths = [norm(p) for p in args.paths] + harvest_paths(text)
        for line in index(args.kb_dir, paths, args.phase, args.restrict_to,
                          args.with_keywords, args.exclude):
            print(line)
        if paths:
            print("# run files: " + " ".join(sorted(set(paths))))
        return
    if args.restrict_to is not None:
        print(json.dumps(restrict(args.restrict_to, args.phase), indent=2))
        return
    if not os.path.isdir(args.kb_dir):
        print(json.dumps({"coverage": "none", "docs": [], "note": "kb dir missing"}))
        return
    out = retrieve(args.kb_dir, text, args.paths, args.top_n, args.phase)
    if args.select:
        out.update(select_default(out["docs"]))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
