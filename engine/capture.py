"""Usage capture for the Claude Code hooks. Stdlib only.

`python3 -m engine.capture` handles UserPromptSubmit, PostToolUse and
PostToolUseFailure (see hooks/capture.sh). session_started and session_ended
are called by the two session hooks.

What is kept is decided here, because it cannot be decided later: prompt text
becomes two booleans, a Bash command becomes sanitized segments, paths become
repo-relative or null. Nothing else of the payload is written anywhere.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import sys

from engine import paths, usagelog

# This module starts once per tool call, so what only some events need
# (subprocess, shlex, hashlib, the registry) is imported where it is used.

SYNTHETIC_TAGS = ("agent-message", "task-notification")
TOOLS = ("Bash", "Read", "Grep", "Glob", "Edit", "Write", "MultiEdit",
         "NotebookEdit")

GREPS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
READERS = {"cat", "head", "tail", "less", "wc", "ls", "tree", "awk", "sed"}
FINDERS = {"find", "fd"}
GREP_VALUE_FLAGS = {"-A", "-B", "-C", "-m", "-g", "-t", "-f", "--glob",
                    "--type", "--include", "--exclude", "--exclude-dir",
                    "--max-count"}

HARD_TIMEOUT_S = 5             # async hooks have no enforced timeout
PATTERN_MAX = 1000
PROMPT_SCAN_CHARS = 20000
BASENAME_CHECKS = 5
SCAN_MAX_BYTES = 2 * 1024 * 1024
ERROR_LOG_MAX_BYTES = 1024 * 1024

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PROMPT_TOKEN_RE = re.compile(r"[A-Za-z0-9_@~./\\-]+")
_PUNCT = "();<>|&\n"           # shlex punctuation_chars=True, plus newline
_OPERATORS = ("&&", "||", ";", "|", "&")


# ---- small helpers ---------------------------------------------------------
def _str(value, limit=200):
    """A string copied from stdin, or None."""
    return value if isinstance(value, str) and len(value) <= limit else None


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) \
        else None


def _under(path, root):
    """Repo-relative form of an absolute path, or None when it is outside."""
    root = str(root)
    for cand in (os.path.normpath(path), os.path.realpath(path)):
        if cand == root:
            return "."
        if cand.startswith(root + os.sep):
            return cand[len(root) + 1:].replace(os.sep, "/")
    return None


def rel_path(path, root, cwd=None):
    """Path rule: repo-relative with forward slashes, or None when the path is
    outside the repo root. A relative path is taken from cwd (default root)."""
    if not isinstance(path, str) or not path:
        return None
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        p = os.path.join(str(cwd or root), p)
    return _under(p, root)


def clean_pattern(s, root):
    """Pattern rule: a string that starts like a path is made repo-relative
    or replaced by <abs>. Anything else is kept, truncated."""
    if not isinstance(s, str):
        return None
    if s.startswith(("/", "~")):
        rel = _under(os.path.expanduser(s), root)
        return rel[:PATTERN_MAX] if rel is not None else "<abs>"
    return s[:PATTERN_MAX]


def _log_error(exc):
    """One content-free line per failure: time, exception type, code location.
    Never the exception message, which could carry payload text."""
    try:
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        where = "?" if tb is None else "%s:%d" % (
            os.path.basename(tb.tb_frame.f_code.co_filename), tb.tb_lineno)
        log = paths.logs_dir() / "capture_errors.log"
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            if os.fstat(fd).st_size < ERROR_LOG_MAX_BYTES:
                os.write(fd, ("%s %s %s\n" % (
                    usagelog.now_ts(), type(exc).__name__, where)).encode())
        finally:
            os.close(fd)
    except Exception:
        pass


# ---- prompt ----------------------------------------------------------------
def is_synthetic(prompt):
    """True when the harness, not the user, produced the prompt."""
    if not isinstance(prompt, str):
        return False
    text = prompt.lstrip()
    for tag in SYNTHETIC_TAGS:
        if text.startswith("<" + tag) \
                and text[len(tag) + 1:len(tag) + 2] in (" ", ">"):
            return True
    return False


def named_file(prompt, cwd, root):
    """True when the prompt names a file of this repo. The prompt is only
    looked at here, never kept."""
    if not isinstance(prompt, str):
        return False
    from engine.classify import LANG_MAP
    root = str(root)
    cwd = os.path.realpath(str(cwd))
    basenames = []
    for tok in _PROMPT_TOKEN_RE.findall(prompt[:PROMPT_SCAN_CHARS]):
        tok = tok.lstrip("@").rstrip(".,:;")
        if not tok:
            continue
        if "/" in tok:
            bases = [""] if os.path.isabs(tok) else [cwd, root]
            for base in bases:
                p = os.path.normpath(os.path.join(base, tok))
                # outside the repo: skipped without touching the filesystem
                if p.startswith(root + os.sep) and os.path.isfile(p):
                    return True
        elif os.path.splitext(tok)[1].lower() in LANG_MAP \
                and tok not in basenames:
            basenames.append(tok)
    basenames = basenames[:BASENAME_CHECKS]
    if not basenames:
        return False
    import subprocess
    try:
        r = subprocess.run(["git", "-C", root, "ls-files"],
                           capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    tracked = {line.rsplit("/", 1)[-1] for line in r.stdout.splitlines()}
    return any(b in tracked for b in basenames)


# ---- edit line range ---------------------------------------------------------
def _patch_lines(patch):
    """(first, last) changed line of the file after the edit, from a
    structuredPatch. None when the patch is not in the known shape."""
    if not isinstance(patch, list) or not patch:
        return None
    marked = []
    for hunk in patch:
        if not isinstance(hunk, dict) or _int(hunk.get("newStart")) is None \
                or not isinstance(hunk.get("lines"), list):
            return None
        n = hunk["newStart"]
        for line in hunk["lines"]:
            if not isinstance(line, str):
                return None
            if line.startswith("+"):
                marked.append(n)
                n += 1
            elif line.startswith("-"):
                marked.append(n)
            elif not line.startswith("\\"):   # "\ No newline at end of file"
                n += 1
    if not marked:
        return None
    return min(marked), max(marked)


def _scan_lines(file_path, new_string):
    try:
        if os.path.getsize(file_path) > SCAN_MAX_BYTES:
            return None
        with open(file_path, "rb") as f:
            data = f.read(SCAN_MAX_BYTES + 1)
    except OSError:
        return None
    needle = new_string.encode("utf-8", "replace")
    at = data.find(needle)
    if at < 0:
        return None
    start = 1 + data.count(b"\n", 0, at)
    inner = needle.count(b"\n") - (1 if needle.endswith(b"\n") else 0)
    return start, start + inner


def edit_lines(tool_name, tool_input, tool_response):
    """The `edit` object of a tool event. Lines refer to the file after the
    edit. Strings from the payload are used in memory only."""
    out = {"start_line": None, "end_line": None, "lines_source": None,
           "created": None}
    ti = tool_input if isinstance(tool_input, dict) else {}
    tr = tool_response if isinstance(tool_response, dict) else {}
    if tool_name == "Write" and isinstance(tr.get("type"), str):
        out["created"] = tr["type"] == "create"
    span, source = _patch_lines(tr.get("structuredPatch")), "patch"
    if span is None and tool_name == "Write":
        content = ti.get("content")
        if isinstance(content, str):
            lines = content.count("\n") + \
                (0 if content.endswith("\n") or not content else 1)
            span, source = (1, max(1, lines)), "whole"
    elif span is None and tool_name == "Edit":
        new = ti.get("new_string")
        if ti.get("replace_all") is not True and isinstance(new, str) and new \
                and isinstance(ti.get("file_path"), str):
            span, source = _scan_lines(ti["file_path"], new), "scan"
    if span is not None:
        out["start_line"], out["end_line"] = span
        out["lines_source"] = source
    return out


# ---- bash ------------------------------------------------------------------
def _repo_path(tok, cwd, root):
    """Repo-relative form of a token that names an existing in-repo path."""
    if "$" in tok:
        return None
    p = os.path.expanduser(tok)
    if not os.path.isabs(p):
        p = os.path.join(str(cwd), p)
    p = os.path.normpath(p)
    rel = _under(p, root)
    if rel is None or not os.path.exists(p):
        return None
    return rel


def _pattern(tok, root):
    if tok is None or "$" in tok:
        return None
    return clean_pattern(tok, root)


def _segment(words, piped, cwd, root):
    """Classify one command segment. Returns the stored dict or None."""
    # stop rule: nothing at or after a redirect or parenthesis is looked at
    for i, w in enumerate(words):
        if w and all(c in _PUNCT for c in w):
            words = words[:i]
            if words and words[-1].isdigit():
                words = words[:-1]       # the fd number of "2>file"
            break
    while words and _ASSIGNMENT_RE.match(words[0]):
        words = words[1:]
    if not words:
        return None
    w1 = os.path.basename(words[0])
    w2 = words[1] if len(words) > 1 else None

    if w1 == "code-search" and w2 == "search":
        terms = []
        skip = False
        for tok in words[2:]:
            if skip:
                skip = False
            elif tok == "--top":
                skip = True
            elif not tok.startswith("-"):
                terms.append(tok)
        pattern = None
        if terms and not any("$" in t for t in terms):
            pattern = clean_pattern(" ".join(terms), root)
        return {"type": "search", "cmd": "code-search search",
                "pattern": pattern, "paths": []}
    if piped:
        return None

    two = w1 == "git" and w2 in ("grep", "ls-files")
    cmd = "git " + w2 if two else w1
    rest = words[2:] if two else words[1:]

    if cmd == "git grep" or (not two and w1 in GREPS):
        e_pattern = None
        nonflags = []
        take = None
        for tok in rest:
            if take == "e":
                e_pattern = tok
                take = None
            elif take == "skip":
                take = None
            elif tok == "-e":
                take = "e"
            elif tok in GREP_VALUE_FLAGS:
                take = "skip"
            elif not tok.startswith("-"):
                nonflags.append(tok)
        if e_pattern is not None:
            pattern, cands = e_pattern, nonflags
        else:
            pattern, cands = (nonflags[0] if nonflags else None), nonflags[1:]
        found = [_repo_path(t, cwd, root) for t in cands]
        return {"type": "grep", "cmd": cmd, "pattern": _pattern(pattern, root),
                "paths": [p for p in found if p is not None]}

    if cmd == "git ls-files" or (not two and w1 in FINDERS):
        pattern = None
        found = []
        take = False
        for tok in rest:
            if take:
                pattern = tok
                take = False
            elif w1 == "find" and tok in ("-name", "-iname"):
                take = True
            elif not tok.startswith("-"):
                p = _repo_path(tok, cwd, root)
                if p is not None:
                    found.append(p)
                elif w1 == "fd" and pattern is None:
                    pattern = tok
        return {"type": "find", "cmd": cmd, "pattern": _pattern(pattern, root),
                "paths": found}

    if not two and w1 in READERS:
        if w1 == "sed" and any(t.startswith("-i") for t in rest):
            return None
        nonflags = [t for t in rest if not t.startswith("-")]
        found = [_repo_path(t, cwd, root) for t in nonflags]
        found = [p for p in found if p is not None]
        if found or (w1 in ("ls", "tree") and not nonflags):
            return {"type": "read", "cmd": w1, "pattern": None, "paths": found}
    return None


def bash_segments(command, cwd, root):
    """(kind, segments) for a Bash command. The command itself is never
    stored: only what the segment rules of the design keep."""
    if not isinstance(command, str):
        return "other", []
    if "$(" in command or "`" in command or "<<" in command:
        # command substitution or heredoc: no segment text is trusted
        words = command.split()
        if any(a == "code-search" and b == "search"
               for a, b in zip(words, words[1:])):
            return "search", [{"type": "search", "cmd": "code-search search",
                               "pattern": None, "paths": []}]
        return "other", []
    import shlex
    try:
        # A newline ends a command like ";" does, so it is tokenized as
        # punctuation, not as whitespace: the next line never becomes
        # arguments of this one.
        lex = shlex.shlex(command.replace("\\\n", " "), posix=True,
                          punctuation_chars=_PUNCT)
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return "other", []
    segments = []
    words = []
    piped = False
    for tok in tokens + [";"]:
        if tok in _OPERATORS or ("\n" in tok and all(c in _PUNCT for c in tok)):
            seg = _segment(words, piped, cwd, root)
            if seg is not None:
                segments.append(seg)
            words = []
            piped = tok.replace("\n", "") == "|"
        else:
            words.append(tok)
    if any(s["type"] == "search" for s in segments):
        return "search", segments
    if segments:
        return "locate", segments
    return "other", []


# ---- session state file ------------------------------------------------------
def _state_path(claude_pid):
    return paths.sessions_dir() / ("%d.json" % int(claude_pid))


@contextlib.contextmanager
def _state_lock():
    fd = os.open(paths.sessions_dir() / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _load_state(claude_pid):
    try:
        state = json.loads(_state_path(claude_pid).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) \
            or not isinstance(state.get("sessions"), dict):
        return None
    return state


def _write_state(claude_pid, state):
    path = _state_path(claude_pid)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, json.dumps(state).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _remove_dead_states():
    for f in paths.sessions_dir().glob("*.json"):
        try:
            os.kill(int(f.stem), 0)
        except ProcessLookupError:
            with contextlib.suppress(OSError):
                f.unlink()
        except (ValueError, OSError):
            pass


def _resolve_repo(cwd):
    """(root, repo_id, family_id) when cwd is in an enabled repo, else None."""
    from pathlib import Path
    from engine import registry, repoident
    r = registry.resolve(Path(cwd))
    if not r.family_enabled:
        return None
    root = repoident.repo_root(Path(cwd))
    if root is None:
        return None
    return str(root), r.repo_id, r.family_id


def _base(event_type, ts, session_id, repo_id, family_id):
    return {"v": usagelog.SCHEMA_VERSION, "type": event_type, "ts": ts,
            "session_id": session_id, "repo_id": repo_id,
            "family_id": family_id}


def session_started(payload, claude_pid, protocol_text):
    """SessionStart: add the session to the state file of this Claude
    process and log session_start. Never raises."""
    try:
        if not usagelog.capture_enabled():
            return
        ts = usagelog.now_ts()
        session_id = _str(payload.get("session_id"))
        if not session_id:
            return
        cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") \
            or os.getcwd()
        repo = _resolve_repo(cwd)
        if repo is None:
            return
        root, repo_id, family_id = repo
        usagelog.secure_dirs()
        with _state_lock():
            _remove_dead_states()
            state = _load_state(claude_pid) or {}
            state["v"] = 1
            state["claude_pid"] = int(claude_pid)
            state.setdefault("sessions", {})[session_id] = {
                "started": ts, "cwd": str(cwd), "root": root,
                "repo_id": repo_id, "family_id": family_id}
            _write_state(claude_pid, state)
        env_file = os.environ.get("CLAUDE_ENV_FILE")
        # the env file is run as shell code: only a validated id goes in
        if env_file and _SESSION_ID_RE.fullmatch(session_id):
            with open(env_file, "a") as f:
                f.write("export CODE_SEARCH_SESSION_ID=%s\n" % session_id)
        event = _base("session_start", ts, session_id, repo_id, family_id)
        event["source"] = _str(payload.get("source"))
        event["model"] = _str(payload.get("model"))
        import hashlib
        event["protocol_version"] = hashlib.sha256(
            protocol_text.encode("utf-8")).hexdigest()[:8]
        event["build"] = usagelog.build_info()
        usagelog.append(event)
    except Exception as e:
        _log_error(e)


def session_ended(payload, claude_pid):
    """SessionEnd: remove the session from the state file and log
    session_end. No state entry, no event. Never raises."""
    try:
        ts = usagelog.now_ts()
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) \
                or not _state_path(claude_pid).exists():
            return
        with _state_lock():
            state = _load_state(claude_pid)
            entry = state["sessions"].pop(session_id, None) if state else None
            if state is None or not state["sessions"]:
                with contextlib.suppress(OSError):
                    _state_path(claude_pid).unlink()
            elif entry is not None:
                _write_state(claude_pid, state)
        if not isinstance(entry, dict):
            return
        event = _base("session_end", ts, session_id, entry.get("repo_id"),
                      entry.get("family_id"))
        event["reason"] = _str(payload.get("reason"))
        usagelog.append(event)
    except Exception as e:
        _log_error(e)


# ---- prompt and tool events ----------------------------------------------------
def _prompt_event(payload, base, cwd, root):
    prompt = payload.get("prompt")
    synthetic = is_synthetic(prompt)
    base["prompt_id"] = _str(payload.get("prompt_id"))
    base["synthetic"] = synthetic
    base["named_file"] = None if synthetic else named_file(prompt, cwd, root)
    return base


def _tool_event(payload, base, cwd, root):
    tool = payload.get("tool_name")
    if tool not in TOOLS:
        return None
    failed = payload.get("hook_event_name") == "PostToolUseFailure"
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        ti = {}
    if tool in ("Grep", "Glob"):
        named = ti.get("path")
    elif tool == "NotebookEdit":
        named = ti.get("notebook_path")
    elif tool == "Bash":
        named = None
    else:
        named = ti.get("file_path")
    named = named if isinstance(named, str) and named else None
    path = rel_path(named, root, cwd) if named else None
    outside = named is not None and path is None
    interrupted = payload.get("is_interrupt") if failed else None
    base.update({
        "prompt_id": _str(payload.get("prompt_id")),
        "agent_id": _str(payload.get("agent_id")),
        "agent_type": _str(payload.get("agent_type")),
        "tool_use_id": _str(payload.get("tool_use_id")),
        "tool": tool,
        "ok": not failed,
        "interrupted": interrupted if isinstance(interrupted, bool) else None,
        "duration_ms": _int(payload.get("duration_ms")),
        "path": path,
        "outside_repo": outside,
    })
    if tool == "Read":
        base["read"] = {"offset": _int(ti.get("offset")),
                        "limit": _int(ti.get("limit"))}
    elif tool == "Grep":
        base["grep"] = {"pattern": clean_pattern(ti.get("pattern"), root),
                        "glob": clean_pattern(ti.get("glob"), root),
                        "output_mode": _str(ti.get("output_mode"), 32)}
    elif tool == "Glob":
        base["glob"] = {"pattern": clean_pattern(ti.get("pattern"), root)}
    elif tool == "Bash":
        kind, segments = bash_segments(ti.get("command"), cwd, root)
        base["bash"] = {"kind": kind, "segments": segments}
    elif outside:
        # a file outside the repo is not ours to read, not even for a count
        base["edit"] = {"start_line": None, "end_line": None,
                        "lines_source": None, "created": None}
    else:
        base["edit"] = edit_lines(tool, ti, payload.get("tool_response"))
    return base


def handle(payload, claude_pid, ts=None):
    """Build and append the event for one hook payload. Returns the event, or
    None when nothing is logged (unknown session, repo not enabled)."""
    state = _load_state(claude_pid)
    if state is None or not isinstance(payload, dict):
        return None
    session_id = payload.get("session_id")
    entry = state["sessions"].get(session_id) \
        if isinstance(session_id, str) else None
    if not isinstance(entry, dict):
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd or cwd == entry.get("cwd"):
        cwd = entry["cwd"]
        root, repo_id, family_id = \
            entry["root"], entry["repo_id"], entry["family_id"]
    else:
        repo = _resolve_repo(cwd)
        if repo is None:
            return None
        root, repo_id, family_id = repo
    base = _base(None, ts or usagelog.now_ts(), session_id, repo_id, family_id)
    name = payload.get("hook_event_name")
    if name == "UserPromptSubmit":
        base["type"] = "prompt"
        event = _prompt_event(payload, base, cwd, root)
    elif name in ("PostToolUse", "PostToolUseFailure"):
        base["type"] = "tool"
        event = _tool_event(payload, base, cwd, root)
    else:
        return None
    if event is not None:
        usagelog.append(event)
    return event


def _give_up(signum, frame):
    os._exit(0)


def main():
    ts = usagelog.now_ts()
    try:
        signal.signal(signal.SIGALRM, _give_up)
        signal.alarm(HARD_TIMEOUT_S)
        # capture.sh exec'd this process, so its parent is the Claude process
        claude_pid = os.getppid()
        if _state_path(claude_pid).exists():
            handle(json.loads(sys.stdin.buffer.read()), claude_pid, ts)
    except BaseException as e:
        _log_error(e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
