#!/usr/bin/env python3
"""Writeback gate: validate staged KB docs, write passing ones into the KB.

Mechanical only -- no model judgment. Python 3 stdlib only. JSON on stdout."""
import argparse
import contextlib
import io
import json
import os
import shutil
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_retrieve import parse_frontmatter, norm
from kb_check import check_doc, keywords, keyword_overlap, tracked_files, DEDUP_JACCARD


def load_kb(kb_dir):
    docs = {}
    for root, _dirs, files in os.walk(kb_dir):
        for name in files:
            if not name.endswith(".md"):
                continue
            fp = os.path.join(root, name)
            rel = norm(os.path.relpath(fp, kb_dir))
            if "/" not in rel:
                continue  # KB-root files (README.md) are not docs
            with open(fp, encoding="utf-8", errors="replace") as f:
                meta, _ = parse_frontmatter(f.read())
            if meta:
                docs[rel] = meta
    return docs


def gate(staged_dir, kb_dir, repo_root=".", today=None):
    existing = load_kb(kb_dir) if os.path.isdir(kb_dir) else {}
    # The gate is where a dead path glob would enter the KB -- check liveness
    # here, not only in the after-the-fact health scan.
    tracked = tracked_files(repo_root)
    written, rejected = [], []
    for root, _dirs, files in os.walk(staged_dir):
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            fp = os.path.join(root, name)
            rel = norm(os.path.relpath(fp, staged_dir))
            problems, meta = check_doc(fp, staged_dir, repo_root, today, tracked)
            if meta:
                for erel, emeta in existing.items():
                    if erel == rel:
                        continue  # update of an existing doc: not compared with itself
                    if meta.get("name") and meta.get("name") == emeta.get("name"):
                        problems.append(
                            "name collision with %s -- update that doc instead" % erel)
                    ov = keyword_overlap(keywords(meta), keywords(emeta))
                    if ov >= DEDUP_JACCARD:
                        problems.append(
                            "keyword overlap %.2f with %s -- merge instead" % (ov, erel))
            if problems:
                rejected.append({"path": rel, "reasons": problems})
            else:
                target = os.path.join(kb_dir, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(fp, target)
                written.append(rel)
                existing[rel] = meta  # later staged docs must gate against this one too
    return {"written": written, "rejected": rejected}


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        kb = os.path.join(td, "kb")
        staged = os.path.join(td, "staged")
        for base in (kb, staged):
            for d in ("failure-modes", "conventions"):
                os.makedirs(os.path.join(base, d))
        with open(os.path.join(td, "a.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")

        # Pinned clock + stamp so the staleness rule never expires these fixtures.
        now = date(2026, 6, 1)

        def write(base, rel, name, kws):
            with open(os.path.join(base, rel), "w", encoding="utf-8") as f:
                f.write('---\nname: %s\ndescription: d\ntriggers:\n  keywords: [%s]\n'
                        'refs: ["a.py"]\nverified: 2026-05-01\n---\nBody.\n' % (name, kws))

        write(kb, "failure-modes/existing.md", "existing", "red, green, blue")
        write(staged, "conventions/fresh.md", "fresh", "totally, different")
        write(staged, "conventions/clash.md", "existing", "unrelated, words")
        write(staged, "conventions/overlap.md", "overlappy", "red, green, blue, cyan")
        write(staged, "failure-modes/existing.md", "existing", "red, green, blue, dark")
        # two NEW staged docs overlapping each other (not the KB): second must be rejected
        write(staged, "conventions/pair1.md", "pair1", "aaa, bbb, ccc")
        write(staged, "conventions/pair2.md", "pair2", "aaa, bbb, ddd")
        with open(os.path.join(staged, "conventions", "bad.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: bad\ndescription: d\n---\nno triggers or refs\n")
        # non-UTF-8 bytes in an existing KB doc must not abort load_kb (errors="replace")
        with open(os.path.join(kb, "failure-modes", "badenc.md"), "wb") as f:
            f.write(b"---\nname: badenc\ndescription: d\ntriggers:\n  keywords: [zzz]\n"
                     b"refs: [\"a.py\"]\n---\nbad byte: \xff\xfe end\n")

        r = gate(staged, kb, repo_root=td, today=now)  # would raise UnicodeDecodeError pre-fix
        assert "conventions/fresh.md" in r["written"]
        assert "failure-modes/existing.md" in r["written"]  # update of existing path allowed
        rej = {x["path"]: x["reasons"] for x in r["rejected"]}
        assert any("name collision" in p for p in rej["conventions/clash.md"])
        assert any("overlap" in p for p in rej["conventions/overlap.md"])
        assert any("missing triggers" in p for p in rej["conventions/bad.md"])
        assert "conventions/pair1.md" in r["written"]
        assert any("overlap" in p for p in rej["conventions/pair2.md"])
        assert os.path.isfile(os.path.join(kb, "conventions", "fresh.md"))
        with open(os.path.join(kb, "failure-modes", "existing.md"), encoding="utf-8") as f:
            assert "dark" in f.read()  # update actually landed

        # Test CLI no-staged-dir behavior: flag omitted
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main([])
        result = json.loads(out.getvalue())
        assert result == {"written": [], "rejected": [], "note": "no staged dir"}

        # Test CLI no-staged-dir behavior: flag points to non-existent directory
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--staged-dir", os.path.join(td, "nonexistent")])
        result = json.loads(out.getvalue())
        assert result == {"written": [], "rejected": [], "note": "no staged dir"}

    print("wf_gate selftest OK")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--staged-dir", default=None)
    ap.add_argument("--kb-dir", default=".claude/kb")
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--today", help="YYYY-MM-DD; override the staleness clock (testing)")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        selftest()
        return
    if not args.staged_dir or not os.path.isdir(args.staged_dir):
        print(json.dumps({"written": [], "rejected": [], "note": "no staged dir"}))
        return
    today = date.fromisoformat(args.today) if args.today else None
    print(json.dumps(gate(args.staged_dir, args.kb_dir, args.repo_root, today), indent=2))


if __name__ == "__main__":
    main()
