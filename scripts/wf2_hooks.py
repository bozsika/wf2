#!/usr/bin/env python3
"""Claude Code hooks for wf2 workers; inert unless env WF2_RUN is set.

`pre` (PreToolUse): the range-read and raw-build denials, the denial of git commands that move
what the driver owns, the role's edit fence, and the soft cap on rounds. `post` (PostToolUse on Edit/Write
and on shell commands): one line per KB doc owning an edited
path, which is how a build agent learns of an implementation-time failure mode before its next
edit there; about 280 bytes per doc. The driver registers both per worker through --settings. Env: WF2_RUN (run dir),
WF2_ROLE, WF2_SOFT_CAP (0 = record only), WF2_EDIT_ONLY / WF2_EDIT_DENY (regex / json file
of forbidden paths), WF2_KB_PATHS (json from the driver)."""
import contextlib
import json
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_retrieve import glob_to_re, norm

MAX_READ_LIMIT = 400
LONG_FILE_LINES = 300
MAX_KB_HITS = 30
CAPTURE_WARN_AT = 4
CAPTURE_DENY_AT = 9
CAPTURE_WARNING = ("capture #%d this session: a drive is for a spec-marked browser symptom or a UI behaviour "
                   "no test can decide; batch the remaining probes into one spec. A shot that failed twice goes "
                   "under gaps: as `needs evidence this run cannot produce`. Capture #%d is refused.")
CAPTURE_DENIAL = ("capture #%d this session is over the budget: stop driving the browser. Report every shot still "
                  "missing under gaps: as `needs evidence this run cannot produce` and under manual:, then return.")
CAPTURE_CMD = re.compile(r"\bwf\.mjs\s+capture\b")
EVIDENCE_EXT = (".png", ".jpg", ".trx", ".pdf")
WRAP_UP = "wrap up: write your summary and return it now, in the shape your prompt asks for"

RAW_COMMANDS = [
    (re.compile(r"\bdotnet\s+(build|test|msbuild)\b"),
     "raw dotnet build/test bypasses build.lock: use the wf2 test command from your prompt"),
    (re.compile(r"\bwf_verify\.py\b|\bwf\.mjs\s+test-(scoped|parallel)\b"),
     "the driver runs the gate after you return; use the wf2 test command for your own tests"),
    (re.compile(r"\bwf\.mjs\s+test(?![\w-])(?!.*--(?:no-build|print-filters)\b)"),
     "wf.mjs test without --no-build builds outside build.lock: use `wf2.py test` from your prompt"),
]
BACKGROUND_REFUSED = ("no background tasks in a worker session: its notification arrives after your return and replaces it. "
                      "Run this in the foreground with a timeout that covers it; `wf2.py test` waits for its own run and "
                      "tells you to call `wf2.py test --wait` when it needs longer")
GIT_REFUSED = ("the driver commits and moves this branch: leave your change in the tree and return. `git %s` is refused; "
               "reads, `git add` and restoring a path are not")
# Verbs that never leave HEAD, the branches and the shared stash as the driver left them.
GIT_NEVER = {"commit", "push", "pull", "rebase", "merge", "cherry-pick", "revert", "am", "switch", "update-ref",
             "filter-branch", "replace", "bisect"}
GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
SHELLS = {"bash", "sh", "zsh", "pwsh", "powershell", "cmd"}
COMMAND_PREFIXES = {"then", "do", "else", "if", "elif", "while", "until", "!", "{", "time", "command", "exec", "env", "sudo", "try", "builtin"}
# Commands that run the rest of their line, and the options of each that take a value.
WRAPPERS = {"timeout": {"-s", "-k", "--signal", "--kill-after"}, "nohup": set(), "nice": {"-n", "--adjustment"}, "setsid": set(),
            "xargs": {"-I", "-n", "-L", "-P", "-d", "-s", "-E", "-a"}}
SHELL_COMMAND_FLAG = re.compile(r"-[a-z]*c|/[ck]|-command", re.I)
# A refspec destination that does not move a local branch.
FETCH_SAFE_DST = ("refs/remotes/", "refs/tags/")
WHOLE_FILE = [
    re.compile(r"(?:^|[;&|]\s*)cat\s+(?P<f>[^\s|;&>]+)\s*(?:$|[;&|])"),
    re.compile(r"\bsed\s+-n\s+['\"]?1,\$p['\"]?\s+(?P<f>[^\s|;&>]+)"),
    re.compile(r"\b(?:Get-Content|gc)\s+(?:-Path\s+)?(?P<f>[^\s|;&>]+)(?![^|;&]*-(?:TotalCount|Tail|First|Head))"),
]
# A shell command that may have written a file. Wide on purpose: a false match costs one
# `git status`, a miss costs the KB hit of an edit.
SHELL_WRITE = re.compile(r"<<|>|\bsed\s[^|;&]*-[a-zA-Z]*i|\b(?:tee|cp|mv|rm|patch)\b|\.write\(|\bwf\.mjs\s+add-"
                         r"|\bgit\s+(?:apply|checkout|restore)\b|\b(?:Set|Add)-Content\b|\bOut-File\b")


def line_count(path, stop=LONG_FILE_LINES + 1):
    """Lines in a file, reading no further than `stop`; 0 when it cannot be read."""
    try:
        with open(path, "rb") as f:
            n = 0
            for _ in f:
                n += 1
                if n >= stop:
                    break
            return n
    except OSError:
        return 0


def is_long(path, cwd):
    path = path.strip("'\"")
    return line_count(path if os.path.isabs(path) else os.path.join(cwd or ".", path)) > LONG_FILE_LINES


def must_range(path, cwd, env):
    """A long file must be read by range, except the run's own brief, plan and spec. The brief
    asks for the spec by section, but an agent that needs most of it reads it all either way, and
    a range limit only turns that one read into several rounds."""
    path = path.strip("'\"")
    if path.lower().endswith(EVIDENCE_EXT):
        return False
    full = os.path.abspath(path if os.path.isabs(path) else os.path.join(cwd or ".", path))
    run = env.get("WF2_RUN")
    if run and os.path.basename(full) in ("brief.md", "plan.md", "spec.md") and \
            os.path.normcase(os.path.dirname(full)) == os.path.normcase(os.path.abspath(run)):
        return False
    return is_long(path, cwd)


def rounds_done(transcript, agent_id):
    """Completed API rounds that used a tool, for one agent. The current round's assistant row
    is not in the transcript yet at PreToolUse, and every tool of one batch sees the same
    count. A subagent's rows live in its own file beside the session transcript."""
    path = transcript
    if agent_id:
        path = os.path.join(transcript[:-len(".jsonl")], "subagents", "agent-%s.jsonl" % agent_id)
    seen = set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if '"tool_use"' not in line or '"assistant"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") != "assistant":
                    continue
                msg = row.get("message") or {}
                if any(isinstance(b, dict) and b.get("type") == "tool_use"
                       for b in msg.get("content") or []):
                    seen.add(row.get("requestId") or msg.get("id") or line)
    except OSError:
        return 0
    return len(seen)


def git_moves(args):
    """Whether `git <args>` moves HEAD or a branch, or drops work from the tree."""
    verb, rest = args[0], args[1:]
    if rest[:1] in (["--help"], ["-h"]):
        return False
    if verb in GIT_NEVER:
        return True
    if verb == "checkout":
        if any(a in ("-b", "-B", "--orphan", "-d", "--detach", "-m", "--merge") for a in rest):
            return True
        if "--" in rest:
            return not rest[rest.index("--") + 1:]
        return not any(a in ("--ours", "--theirs", "-p", "--patch") for a in rest)
    if verb == "reset":
        return "--" not in rest or any(a in ("--hard", "--soft", "--mixed", "--merge", "--keep") for a in rest)
    if verb == "branch":
        return any(a in ("-f", "--force", "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy") for a in rest)
    if verb == "stash":
        return not rest or rest[0] not in ("list", "show")
    if verb == "worktree":
        return not rest or rest[0] != "list"
    if verb == "clean":
        return not any(a == "--dry-run" or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a) for a in rest)
    if verb == "symbolic-ref":
        return any(a in ("-d", "--delete") for a in rest) or len([a for a in rest if not a.startswith("-")]) > 1
    if verb == "fetch":
        dsts = [a.split(":", 1)[1] for a in rest if not a.startswith("-") and ":" in a]
        return any(d and not d.startswith(FETCH_SAFE_DST) for d in dsts)
    return False


def lex(cmd):
    """The words of a command line, `;` and its kin as words of their own. An unbalanced quote is
    read as if the quote characters were not there."""
    def run(text):
        lexer = shlex.shlex(text.replace("\r", "").replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", ""
        return list(lexer)
    try:
        return run(cmd)
    except ValueError:
        return run(cmd.replace("'", " ").replace('"', " "))


def unwrap(words):
    """`words` without the leading wrapper commands (`timeout 60`, `nohup`, `xargs -n1`) and the
    assignments and shell keywords that precede the command proper."""
    while words:
        name = re.split(r"[\\/]", words[0])[-1].lower()
        if words[0] in COMMAND_PREFIXES or re.match(r"\w+=", words[0]):
            words = words[1:]
        elif name in WRAPPERS:
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[2:] if words[0] in WRAPPERS[name] else words[1:]
            if name == "timeout" and words:
                words = words[1:]
        else:
            break
    return words


def refused_git(cmd):
    """The first git verb in this command line that `git_moves` refuses, or None. Reads the words the
    shell would run, so a pattern naming `git commit` in a grep or an echo stays allowed. A guard
    rail against an agent's mistakes, not a sandbox: a command the lexer cannot see into (`xargs`
    fed by a pipe, `find -exec`, `iex`) passes."""
    tokens = lex(cmd)
    segments, segment = [], []
    for tok in tokens:
        if tok and all(c in ";&|()" for c in tok):
            segments.append(segment)
            segment = []
        else:
            segment.append(tok.strip("`"))
    segments.append(segment)
    for words in segments:
        words = unwrap(words)
        if not words:
            continue
        name = re.split(r"[\\/]", words[0])[-1].lower()
        name = name[:-4] if name.endswith(".exe") else name
        if name in SHELLS:
            flag = next((i for i, w in enumerate(words) if i and SHELL_COMMAND_FLAG.fullmatch(w)), None)
            inner = [" ".join(words[flag + 1:])] if flag else []
            for text in inner + [w for w in words[1:] if " " in w]:
                if refused_git(text):
                    return refused_git(text)
        if name != "git":
            continue
        args = words[1:]
        while args and args[0].startswith("-"):
            if args[0] == "-c" and len(args) > 1 and args[1].lower().startswith("alias."):
                return "-c alias"
            args = args[2:] if args[0] in GIT_GLOBAL_WITH_VALUE else args[1:]
        if args and git_moves(args):
            return args[0]
    return None


def denial(hook, env):
    """The reason to refuse this tool call, or None."""
    tool, ti, cwd = hook.get("tool_name"), hook.get("tool_input") or {}, hook.get("cwd")
    if ti.get("run_in_background"):
        return BACKGROUND_REFUSED
    if tool == "Read":
        fp = ti.get("file_path") or ""
        limit = ti.get("limit")
        if (limit is None or limit > MAX_READ_LIMIT) and must_range(fp, cwd, env):
            return "%s is over %d lines: read by range, limit %d at most" % (fp, LONG_FILE_LINES, MAX_READ_LIMIT)
    elif tool in ("Bash", "PowerShell"):
        cmd = ti.get("command") or ""
        for pattern, reason in RAW_COMMANDS:
            if pattern.search(cmd):
                return reason
        verb = refused_git(cmd)
        if verb:
            return GIT_REFUSED % verb
        for pattern in WHOLE_FILE:
            m = pattern.search(cmd)
            if m and must_range(m.group("f"), cwd, env):
                return "%s is over %d lines: read by range" % (m.group("f"), LONG_FILE_LINES)
    elif tool == "Write":
        fp = ti.get("file_path") or ""
        target = fp if os.path.isabs(fp) else os.path.join(cwd or ".", fp)
        if os.path.exists(target):
            return "Write over an existing file resends all of it: use Edit"
    if tool in ("Edit", "Write", "NotebookEdit"):
        fp = norm(os.path.relpath(ti.get("file_path") or "", cwd or ".")) if ti.get("file_path") else ""
        only = env.get("WF2_EDIT_ONLY")
        if only and not re.search(only, fp):
            return "%s is out of bounds for the %s agent: it may edit only paths matching %s" % (fp, env.get("WF2_ROLE"), only)
        deny_file = env.get("WF2_EDIT_DENY")
        if deny_file and os.path.exists(deny_file):
            with open(deny_file, encoding="utf-8") as f:
                if fp in json.load(f):
                    return "%s is a test the reviewer edited: it is evidence, and weakening it is not a fix" % fp
    return None


def pre(hook, env):
    run = env["WF2_RUN"]
    reason = denial(hook, env)
    cap = int(env.get("WF2_SOFT_CAP") or 0)
    agent = hook.get("agent_id")
    if not reason and cap and hook.get("transcript_path"):
        if rounds_done(hook["transcript_path"], agent) >= cap:
            reason = WRAP_UP
            if not agent:
                with open(os.path.join(run, "capped-%s" % env.get("WF2_ROLE", "agent")), "w", encoding="utf-8"):
                    pass
    if not reason:
        n = capture_count(hook, env)
        if n < CAPTURE_WARN_AT:
            return None
        if n < CAPTURE_DENY_AT:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "additionalContext": CAPTURE_WARNING % (n, CAPTURE_DENY_AT)}}
        reason = CAPTURE_DENIAL % n
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def capture_count(hook, env):
    """Bump and return this agent's `capture` count for the session when the call is one, else 0."""
    ti = hook.get("tool_input") or {}
    if hook.get("tool_name") not in ("Bash", "PowerShell") or not CAPTURE_CMD.search(ti.get("command") or ""):
        return 0
    state = os.path.join(env["WF2_RUN"], "captures-%s-%s.json" % (hook.get("session_id") or "s", hook.get("agent_id") or "main"))
    n = 0
    try:
        with open(state, encoding="utf-8") as f:
            n = json.load(f)
    except (OSError, ValueError):
        pass
    n += 1
    with open(state, "w", encoding="utf-8") as f:
        json.dump(n, f)
    return n


def shell_edits(hook, env):
    """Paths a shell command just changed: the run's changed files whose size or mtime moved since
    this session last looked. A fix or review session starts on the build's dirty tree, so its
    first look only records what is there."""
    import subprocess
    import wf_tree
    here = os.getcwd()
    try:
        # The session may sit in a subdirectory by now; the changed set is read from the root.
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=hook.get("cwd") or ".",
                             capture_output=True, text=True).stdout.strip()
        os.chdir(top or hook.get("cwd") or ".")
        changed = wf_tree.compute_changed(env["WF2_RUN"])["changed"]
        now = {}
        for p in changed:
            with contextlib.suppress(OSError):
                st = os.stat(p)
                now[p] = [st.st_mtime_ns, st.st_size]
    except (SystemExit, OSError, ValueError):
        return []
    finally:
        os.chdir(here)
    state = os.path.join(env["WF2_RUN"], "kb-tree-%s.json" % (hook.get("session_id") or "s"))
    first, seen = not os.path.exists(state), {}
    if not first:
        with open(state, encoding="utf-8") as f:
            seen = json.load(f)
    with open(state, "w", encoding="utf-8") as f:
        json.dump(dict(seen, **now), f)
    if first and env.get("WF2_ROLE") != "build":
        return []
    return [norm(p) for p in now if seen.get(p) != now[p]]


def post(hook, env):
    """`KB hit: <path> — <description>` as extra context, once per doc, MAX_KB_HITS per session.
    An Edit or Write names its file; a shell command that may write is matched by what it left
    changed in the tree, since agents edit through scripts as often as through Edit."""
    table = env.get("WF2_KB_PATHS")
    ti = hook.get("tool_input") or {}
    if not table or not os.path.exists(table):
        return None
    if hook.get("tool_name") in ("Bash", "PowerShell"):
        edited = shell_edits(hook, env) if SHELL_WRITE.search(ti.get("command") or "") else []
    elif ti.get("file_path"):
        edited = [norm(os.path.relpath(ti["file_path"], hook.get("cwd") or "."))]
    else:
        edited = []
    if not edited:
        return None
    state = os.path.join(env["WF2_RUN"], "kb-hits-%s.json" % (hook.get("session_id") or "s"))
    shown = []
    if os.path.exists(state):
        with open(state, encoding="utf-8") as f:
            shown = json.load(f)
    with open(table, encoding="utf-8") as f:
        docs = json.load(f)
    lines = []
    for doc in docs:
        if len(shown) >= MAX_KB_HITS:
            break
        if doc["path"] not in shown and any(glob_to_re(g).search(p) for g in doc["globs"] for p in edited):
            shown.append(doc["path"])
            lines.append("KB hit: %s — %s" % (doc["path"], doc["description"]))
    if not lines:
        return None
    with open(state, "w", encoding="utf-8") as f:
        json.dump(shown, f)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(lines)}}


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        long_file = os.path.join(td, "long.cs")
        with open(long_file, "w", encoding="utf-8") as f:
            f.write("x\n" * 400)
        short_file = os.path.join(td, "short.cs")
        with open(short_file, "w", encoding="utf-8") as f:
            f.write("x\n")
        env = {"WF2_RUN": td, "WF2_ROLE": "build"}
        call = lambda tool, **ti: {"tool_name": tool, "tool_input": ti, "cwd": td}

        assert denial(call("Read", file_path=long_file), env)
        assert denial(call("Read", file_path=long_file, limit=500), env)
        assert not denial(call("Read", file_path=long_file, limit=100), env)
        assert not denial(call("Read", file_path=short_file), env)
        assert denial(call("Bash", command="dotnet build Ardeidae.slnx"), env)
        assert denial(call("PowerShell", command="dotnet test x --filter y"), env)
        assert denial(call("Bash", command="node tools/workflow/wf.mjs test-scoped"), env)
        assert denial(call("Bash", command="python x/wf_verify.py --detach"), env)
        assert denial(call("Bash", command="node tools/workflow/wf.mjs test --class X"), env)
        assert "wf2.py test" in denial(call("Bash", command="node tools/workflow/wf.mjs test"), env)
        assert not denial(call("Bash", command="node tools/workflow/wf.mjs test --no-build --class X"), env)
        assert not denial(call("Bash", command="node tools/workflow/wf.mjs test --print-filters"), env)
        assert not denial(call("Bash", command="python x/wf2.py build-host"), env)
        assert not denial(call("Bash", command="python x/wf2.py test --class X"), env)
        assert not denial(call("Bash", command="python x/wf2.py test --wait"), env)
        # No background task: its late notification would replace the session's return.
        assert "no background tasks" in denial(call("Bash", command="python x/wf2.py test", run_in_background=True), env)
        assert denial(call("Agent", prompt="look", run_in_background=True), env)
        assert not denial(call("Agent", prompt="look", run_in_background=False), env)
        assert denial(call("Bash", command="cat %s" % long_file.replace("\\", "/")), env)
        assert not denial(call("Bash", command="cat %s" % short_file.replace("\\", "/")), env)
        assert denial(call("PowerShell", command="Get-Content %s" % long_file), env)
        assert not denial(call("PowerShell", command="Get-Content %s -TotalCount 5" % long_file), env)
        assert denial(call("Write", file_path=short_file, content="x"), env)
        for cmd in ("git commit -m x", "git add -A && git commit -qm x", "cd sub; git push", "git -C ../o -c a=b commit",
                    "git reset --hard", "git reset --soft HEAD^", "git reset HEAD~1", "git checkout main", "git checkout -b x",
                    "git branch -f wt/a HEAD", "git cherry-pick --continue", "git rebase main", "git merge x", "git switch y",
                    "git stash", "git stash pop", "git update-ref refs/heads/a b", "git clean -fd", "git worktree add ../w",
                    "bash -c 'git commit -m x'", "FOO=1 git commit", "C:/Git/bin/git.exe commit", "echo $(git commit -m x)", "if true; then git push; fi",
                    "git -c alias.c=commit c", "git checkout main --", "git symbolic-ref HEAD refs/heads/x", "git symbolic-ref -d HEAD",
                    "git fetch . HEAD:refs/heads/x", "git fetch origin main:main", "timeout 60 git commit -m x", "timeout -s KILL 5 git push",
                    "nohup git push", "cmd /c git commit -m x", "pwsh -c git push", "bash -c 'git commit -m x", "git commit -m 'x",
                    "git -C . reset --hard 'x", "git bisect start", "try { git commit -m x }"):
            assert denial(call("Bash", command=cmd), env), cmd
        assert denial(call("PowerShell", command="git commit -m x; echo done"), env)
        for cmd in ("git status --porcelain", "git diff HEAD", "git log -3 --oneline", "git show HEAD:a.txt", "git add a.txt",
                    "git merge-base --is-ancestor a b", "git rev-parse HEAD", "git branch --show-current", "git branch -a",
                    "git checkout -- a.txt", "git reset -- a.txt", "git reset HEAD -- a.txt", "git restore a.txt", "git stash list",
                    "git worktree list", "git clean -n", "git grep commit", "git -C sub log", "git --no-pager log",
                    "grep -rn 'git commit' docs", 'echo "git push"', "rg 'git commit' .", "git log --grep=commit",
                    "python x/wf2.py test --class X", "git checkout --ours a.cs", "git checkout --theirs -- a.cs", "git checkout main -- a.cs",
                    "git symbolic-ref HEAD", "git symbolic-ref -q --short HEAD", "git fetch origin", "git fetch origin +refs/heads/*:refs/remotes/origin/*",
                    "git commit --help", "git clean -nd", "timeout 60 python x/wf2.py test"):
            assert not denial(call("Bash", command=cmd), env), cmd
        assert not denial(call("Bash", command=r"Get-Content C:\Repos\x.txt -TotalCount 5; git status"), env)
        for name in ("shot.png", "SHOT.JPG", "r.trx", "d.PDF"):
            with open(os.path.join(td, name), "w", encoding="utf-8") as f:
                f.write("x\n" * 400)
            assert not denial(call("Read", file_path=os.path.join(td, name)), env), name
        assert not denial(call("Bash", command="cat %s/shot.png" % td.replace("\\", "/")), env)
        with open(os.path.join(td, "big.txt"), "w", encoding="utf-8") as f:
            f.write("x\n" * 400)
        assert denial(call("Read", file_path=os.path.join(td, "big.txt")), env)
        assert not denial(call("Write", file_path=os.path.join(td, "new.cs"), content="x"), env)

        for name in ("brief.md", "plan.md", "spec.md"):
            with open(os.path.join(td, name), "w", encoding="utf-8") as f:
                f.write("x\n" * 400)
        assert not denial(call("Read", file_path=os.path.join(td, "brief.md")), env)
        assert not denial(call("Read", file_path="plan.md"), env)
        assert not denial(call("Bash", command="cat brief.md"), env)
        assert not denial(call("Read", file_path=os.path.join(td, "spec.md")), env), "the run's spec reads whole"
        os.makedirs(os.path.join(td, "other"))
        with open(os.path.join(td, "other", "brief.md"), "w", encoding="utf-8") as f:
            f.write("x\n" * 400)
        assert denial(call("Read", file_path=os.path.join(td, "other", "brief.md")), env), "only this run's"
        with open(os.path.join(td, "other", "spec.md"), "w", encoding="utf-8") as f:
            f.write("x\n" * 400)
        assert denial(call("Read", file_path=os.path.join(td, "other", "spec.md")), env), "an epic's spec, in another run dir, reads by range"

        os.makedirs(os.path.join(td, "tests"))
        fence = dict(env, WF2_ROLE="review", WF2_EDIT_ONLY=r"^tests/")
        assert denial(call("Edit", file_path=short_file), fence)
        assert not denial(call("Edit", file_path=os.path.join(td, "tests", "a.cs")), fence)
        deny = os.path.join(td, "deny.json")
        with open(deny, "w", encoding="utf-8") as f:
            json.dump(["tests/a.cs"], f)
        barred = dict(env, WF2_EDIT_DENY=deny)
        assert denial(call("Edit", file_path=os.path.join(td, "tests", "a.cs")), barred)
        assert not denial(call("Edit", file_path=short_file), barred)

        # A batch of two tools is one round; a row streamed twice counts once; a subagent's rows
        # are its own.
        transcript = os.path.join(td, "s.jsonl")
        row = lambda rid, **kw: json.dumps(dict({"type": "assistant", "requestId": rid, "message": {
            "content": [{"type": "tool_use"}]}}, **kw)) + "\n"
        with open(transcript, "w", encoding="utf-8") as f:
            f.writelines([row("r1"), row("r1"), row("r2")])
            f.write(json.dumps({"type": "assistant", "requestId": "r3", "message": {"content": [
                {"type": "text", "text": "\"tool_use\""}]}}) + "\n")
        assert rounds_done(transcript, None) == 2
        sub = os.path.join(td, "s", "subagents")
        os.makedirs(sub)
        with open(os.path.join(sub, "agent-a1.jsonl"), "w", encoding="utf-8") as f:
            f.write(row("q1"))
        assert rounds_done(transcript, "a1") == 1
        assert rounds_done(transcript, "gone") == 0

        hook = dict(call("Glob", pattern="*"), transcript_path=transcript)
        assert pre(hook, dict(env, WF2_SOFT_CAP="0")) is None, "cap 0 records only"
        assert pre(hook, dict(env, WF2_SOFT_CAP="3")) is None
        out = pre(hook, dict(env, WF2_SOFT_CAP="2"))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert os.path.exists(os.path.join(td, "capped-build"))
        os.remove(os.path.join(td, "capped-build"))
        assert pre(dict(hook, agent_id="a1"), dict(env, WF2_SOFT_CAP="2")) is None, "per agent"
        assert not os.path.exists(os.path.join(td, "capped-build"))

        cap = lambda tool="Bash", agent=None, cmd="node tools/workflow/wf.mjs capture --spec s.json": dict(
            call(tool, command=cmd), session_id="c1", **({"agent_id": agent} if agent else {}))
        outs = [pre(cap(), env) for _ in range(10)]
        assert [bool(o) for o in outs] == [False] * 3 + [True] * 7, "silent until the 4th"
        warn = outs[3]["hookSpecificOutput"]
        assert "permissionDecision" not in warn and "capture #4" in warn["additionalContext"]
        assert "permissionDecision" not in outs[7]["hookSpecificOutput"], "the 8th still runs"
        for n, out in ((9, outs[8]), (10, outs[9])):
            refused = out["hookSpecificOutput"]
            assert refused["permissionDecision"] == "deny" and "capture #%d" % n in refused["permissionDecisionReason"]
        assert pre(cap(agent="a9"), env) is None, "counted per agent"
        assert pre(cap("PowerShell", cmd="node tools/workflow/wf.mjs test --no-build"), env) is None
        assert all(pre(cap("PowerShell", agent="b"), env) is None for _ in range(3))
        assert pre(cap("PowerShell", agent="b"), env), "PowerShell counts too"

        table = os.path.join(td, "kb.json")
        with open(table, "w", encoding="utf-8") as f:
            json.dump([{"path": "d/a.md", "description": "doc a", "globs": ["tests/**"]},
                       {"path": "d/b.md", "description": "doc b", "globs": ["src/**"]}], f)
        kb = dict(env, WF2_KB_PATHS=table)
        edit = dict(call("Edit", file_path=os.path.join(td, "tests", "a.cs")), session_id="s1")
        out = post(edit, kb)
        assert out["hookSpecificOutput"]["additionalContext"] == "KB hit: d/a.md — doc a"
        assert post(edit, kb) is None, "once per doc"
        assert post(edit, env) is None, "no table, no hit"

    # A shell edit is found by what it left changed in the tree, never the run dir's own files.
    import subprocess
    with tempfile.TemporaryDirectory() as repo:
        git = lambda *a: subprocess.run(("git",) + a, cwd=repo, capture_output=True, check=True)
        git("init", "-q")
        os.makedirs(os.path.join(repo, "src"))
        os.makedirs(os.path.join(repo, "tests"))
        run = os.path.join(repo, "run")
        os.makedirs(run)
        with open(os.path.join(run, "pre-run-tree.txt"), "w", encoding="utf-8"):
            pass
        table = os.path.join(run, "kb.json")
        with open(table, "w", encoding="utf-8") as f:
            json.dump([{"path": "d/a.md", "description": "doc a", "globs": ["tests/**"]},
                       {"path": "d/b.md", "description": "doc b", "globs": ["src/**"]},
                       {"path": "d/r.md", "description": "doc r", "globs": ["run/**"]}], f)
        shell = lambda sid, cmd="python - <<'EOF'": {"tool_name": "Bash", "tool_input": {"command": cmd},
                                                      "cwd": repo, "session_id": sid}
        touch = lambda rel, body="x\n": open(os.path.join(repo, rel), "a", encoding="utf-8").write(body)
        build = {"WF2_RUN": run, "WF2_ROLE": "build", "WF2_KB_PATHS": table}
        touch("src/a.cs")
        assert post(shell("b1", "grep -rn x src"), build) is None, "a read looks at nothing"
        out = post(shell("b1"), build)
        assert out["hookSpecificOutput"]["additionalContext"] == "KB hit: d/b.md — doc b", out
        assert post(shell("b1"), build) is None, "an unchanged tree says nothing"
        touch("tests/a.cs")
        assert "d/a.md" in post(shell("b1", "sed -i s/x/y/ tests/a.cs"), build)["hookSpecificOutput"]["additionalContext"]
        fix = dict(build, WF2_ROLE="fix")
        assert post(shell("f1"), fix) is None, "a fix session's first look only records the build's dirt"
        touch("src/a.cs", "more\n")
        assert "d/b.md" in post(shell("f1"), fix)["hookSpecificOutput"]["additionalContext"], "a re-edit counts"
        assert post(shell("n1"), dict(build, WF2_RUN=os.path.join(repo, "gone"))) is None, "no baseline, no hit"
        deep = dict(shell("b2"), cwd=os.path.join(repo, "src"))
        assert "d/b.md" in post(deep, build)["hookSpecificOutput"]["additionalContext"], "from a subdirectory too"
    print("wf2_hooks selftest OK")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--selftest"]:
        selftest()
        return
    env = dict(os.environ)
    if not env.get("WF2_RUN"):
        return
    hook = json.load(sys.stdin)
    out = {"pre": pre, "post": post}[argv[0]](hook, env)
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
