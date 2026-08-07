#!/usr/bin/env python3
"""KB health: staleness, size caps, dedup candidates, resident-context budget.

Detects and reports; /wf:kb applies fixes. Exports check_doc/keywords/keyword_overlap
for wf_gate.py. Python 3 stdlib only. JSON on stdout."""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_retrieve import parse_frontmatter, norm

VALID_FOLDERS = {"decisions", "vocabulary", "guidance", "traps"}
SIZE_CAP_LINES = 150
RESIDENT_CAP_BYTES = 10000
DEDUP_JACCARD = 0.5


def check_doc(fp, kb_root, repo_root="."):
    """Violations for one doc. kb_root is the tree the folder rule is checked
    against (the real KB for kb_check, the staging dir for wf_gate)."""
    with open(fp, encoding="utf-8", errors="replace") as f:
        meta, body = parse_frontmatter(f.read())
    if meta is None:
        return ["no frontmatter"], None
    problems = []
    trig = meta.get("triggers") or {}
    if not isinstance(trig, dict) or not (trig.get("keywords") or trig.get("paths")):
        problems.append("missing triggers")
    if not meta.get("refs"):
        problems.append("missing refs")
    if len(body.strip().splitlines()) > SIZE_CAP_LINES:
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


def scan(kb_dir, repo_root=".", residents=()):
    per_doc, metas = {}, {}
    for root, _dirs, files in os.walk(kb_dir):
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            fp = os.path.join(root, name)
            rel = norm(os.path.relpath(fp, kb_dir))
            if "/" not in rel:
                continue  # files at KB root (e.g. README.md) are not docs
            problems, meta = check_doc(fp, kb_dir, repo_root)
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
    return {"problems": per_doc, "dedup_candidates": dedup, "resident": resident}


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        kb = os.path.join(td, "kb")
        for d in ("traps", "guidance", "misc"):
            os.makedirs(os.path.join(kb, d))
        os.makedirs(os.path.join(td, "src"))
        with open(os.path.join(td, "src", "x.py"), "w", encoding="utf-8") as f:
            f.write("def do_thing():\n    pass\n")

        def doc(rel, name, kws, refs, body="Body.\n"):
            with open(os.path.join(kb, rel), "w", encoding="utf-8") as f:
                f.write("---\nname: %s\ndescription: d\ntriggers:\n  keywords: [%s]\n"
                        "refs: [%s]\n---\n%s"
                        % (name, ", ".join(kws),
                           ", ".join('"%s"' % r for r in refs), body))

        doc("traps/good.md", "good", ["alpha", "beta"], ["src/x.py#do_thing"])
        doc("traps/stale.md", "stale", ["gamma"], ["src/gone.py"])
        doc("misc/lost.md", "lost", ["delta"], ["src/x.py"])
        doc("guidance/dup1.md", "dup1", ["one", "two", "three"], ["src/x.py"])
        doc("guidance/dup2.md", "dup2", ["one", "two", "four"], ["src/x.py"])
        doc("traps/fat.md", "fat", ["epsilon"], ["src/x.py"], body="x\n" * 200)
        with open(os.path.join(kb, "README.md"), "w", encoding="utf-8") as f:
            f.write("format doc, not a KB doc\n")
        with open(os.path.join(td, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write("resident\n")

        # Edge cases for complete branch coverage
        # no frontmatter
        with open(os.path.join(kb, "traps", "nofm.md"), "w", encoding="utf-8") as f:
            f.write("Just body, no frontmatter\n")
        # missing refs
        doc("guidance/norefs.md", "norefs", ["norefs_kw"], [])
        # symbol not in file
        doc("guidance/badsym.md", "badsym", ["badsym_kw"], ["src/x.py#missing_symbol"])
        # missing triggers (empty keywords and no paths)
        with open(os.path.join(kb, "traps", "notrig.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: notrig\ndescription: d\ntriggers:\nrefs: [\"src/x.py\"]\n---\nBody.\n")
        # large resident file
        with open(os.path.join(td, "LARGE.md"), "w", encoding="utf-8") as f:
            f.write("x" * 11000)
        # non-UTF-8 bytes in a doc body must not abort the scan (errors="replace")
        with open(os.path.join(kb, "traps", "badenc.md"), "wb") as f:
            f.write(b"---\nname: badenc\ndescription: d\ntriggers:\n  keywords: [badenc_kw]\n"
                     b"refs: [\"src/x.py\"]\n---\nbad byte: \xff\xfe end\n")

        r = scan(kb, repo_root=td, residents=[os.path.join(td, "CLAUDE.md"), os.path.join(td, "LARGE.md")])
        assert "traps/good.md" not in r["problems"]
        assert any("stale ref" in p for p in r["problems"]["traps/stale.md"])
        assert any("invalid folder" in p for p in r["problems"]["misc/lost.md"])
        assert any("exceeds" in p for p in r["problems"]["traps/fat.md"])
        assert not any(rel.startswith("README") for rel in r["problems"])
        assert r["dedup_candidates"] == [
            {"a": "guidance/dup1.md", "b": "guidance/dup2.md", "overlap": 0.5}]
        assert r["resident"][0]["oversize"] is False
        # Edge case assertions
        assert any("no frontmatter" in p for p in r["problems"]["traps/nofm.md"])
        assert any("missing refs" in p for p in r["problems"]["guidance/norefs.md"])
        assert any("stale ref" in p for p in r["problems"]["guidance/badsym.md"])
        assert any("missing triggers" in p for p in r["problems"]["traps/notrig.md"])
        assert r["resident"][1]["oversize"] is True
        assert "traps/badenc.md" not in r["problems"]  # scan didn't crash and doc is clean
    print("kb_check selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kb-dir", default=".claude/kb")
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--resident", nargs="*",
                    default=["CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md"])
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    print(json.dumps(scan(args.kb_dir, args.repo_root, args.resident), indent=2))


if __name__ == "__main__":
    main()
