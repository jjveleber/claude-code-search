# tests/engine/test_capture.py
"""Usage capture: what the hooks store, and above all what they never store.
Payload shapes follow the key sets observed on Claude Code 2.1.337."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from engine import capture, paths, registry, repoident, usagelog
from tests.engine.test_repoident import make_repo, _git

ROOT = Path(__file__).resolve().parents[2]
SID = "0c9c1d6e-3f0a-4d7e-9a53-aaaaaaaaaaaa"
PID = os.getpid()          # stands in for the Claude process: it is alive
PROTOCOL = "## Precision Protocol\ntext"


@pytest.fixture
def home(monkeypatch, tmp_path):
    h = tmp_path / "csh"
    monkeypatch.setenv("CODE_SEARCH_HOME", str(h))
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    return h


@pytest.fixture
def repo(home, tmp_path):
    """An enabled repo with a started session for PID."""
    r = make_repo(tmp_path).resolve()
    (r / "engine").mkdir()
    (r / "engine" / "daemon.py").write_text("a = 1\nb = 2\nc = 3\n")
    (r / "src").mkdir()
    (r / "src" / "app.py").write_text("x\ny\nx\n")
    (r / ".env").write_text("API_KEY=sk-live-ENVFILECONTENT\n")
    (r / "f").write_text("a\n")
    _git("add", "engine", "src", "f", cwd=r)
    registry.enable(r)
    capture.session_started(_start(r), PID, PROTOCOL)
    return r


def _start(repo, sid=SID, **extra):
    return dict({"session_id": sid, "cwd": str(repo),
                 "hook_event_name": "SessionStart", "source": "startup",
                 "transcript_path": "/home/u/.claude/projects/x/TRANSCRIPTCANARY.jsonl"},
                **extra)


def _tool(repo, tool, tool_input, tool_response=None, sid=SID, **extra):
    p = {"session_id": sid, "cwd": str(repo),
         "transcript_path": "/home/u/.claude/projects/x/TRANSCRIPTCANARY.jsonl",
         "hook_event_name": "PostToolUse", "permission_mode": "default",
         "tool_name": tool, "tool_input": tool_input,
         "tool_response": tool_response if tool_response is not None else {},
         "tool_use_id": "toolu_01", "duration_ms": 12,
         "prompt_id": "p-1", "effort": "medium"}
    p.update(extra)
    return p


def _failure(repo, tool, tool_input, **extra):
    p = _tool(repo, tool, tool_input)
    del p["tool_response"]
    p.update({"hook_event_name": "PostToolUseFailure",
              "error": "Exit code 2\nNo results found. SECRETERRORTEXT",
              "is_interrupt": False})
    p.update(extra)
    return p


def _prompt(repo, text, sid=SID, prompt_id="p-1"):
    return {"session_id": sid, "cwd": str(repo),
            "transcript_path": "/home/u/.claude/projects/x/TRANSCRIPTCANARY.jsonl",
            "hook_event_name": "UserPromptSubmit",
            "permission_mode": "default", "prompt": text,
            "prompt_id": prompt_id}


def _events(event_type=None):
    events, skipped = usagelog.read_events()
    assert skipped == 0
    return [e for e in events if event_type in (None, e["type"])]


def _tree_bytes(home):
    """Every byte stored under CODE_SEARCH_HOME, file names included."""
    blob = b""
    for dirpath, _dirs, files in os.walk(home):
        for name in files:
            blob += name.encode() + b"\n"
            blob += (Path(dirpath) / name).read_bytes() + b"\n"
    return blob


def _bash(repo, command, **extra):
    return capture.handle(
        _tool(repo, "Bash", {"command": command, "description": "run it"},
              {"stdout": "OUTPUTCANARY", "stderr": "", "interrupted": False,
               "isImage": False, "noOutputExpected": False}, **extra), PID)


# ---- exact events, one fixture per tool ------------------------------------
def test_read_event_is_exact(repo):
    ev = capture.handle(_tool(
        repo, "Read", {"file_path": str(repo / "engine" / "daemon.py")},
        {"type": "text", "file": {"content": "FILECONTENTCANARY"}}), PID,
        ts="2026-12-06T18:00:00.123Z")
    r = registry.resolve(repo)
    assert ev == {
        "v": 2, "type": "tool", "ts": "2026-12-06T18:00:00.123Z",
        "session_id": SID, "repo_id": r.repo_id, "family_id": r.family_id,
        "prompt_id": "p-1", "agent_id": None, "agent_type": None,
        "tool_use_id": "toolu_01", "tool": "Read", "ok": True,
        "interrupted": None, "duration_ms": 12,
        "path": "engine/daemon.py", "outside_repo": False,
        "read": {"offset": None, "limit": None}}
    assert _events("tool") == [ev]
    assert len(r.repo_id) == 16 and len(r.family_id) == 16


def test_read_offset_limit(repo):
    ev = capture.handle(_tool(
        repo, "Read", {"file_path": str(repo / "src" / "app.py"),
                       "offset": 10, "limit": 40}), PID)
    assert ev["read"] == {"offset": 10, "limit": 40}
    assert ev["path"] == "src/app.py"


def test_grep_event(repo):
    ev = capture.handle(_tool(
        repo, "Grep", {"pattern": "def handle", "path": str(repo / "src"),
                       "glob": "*.py", "output_mode": "content"},
        "GREPRESULTCANARY"), PID)
    assert ev["tool"] == "Grep" and ev["path"] == "src"
    assert ev["outside_repo"] is False
    assert ev["grep"] == {"pattern": "def handle", "glob": "*.py",
                          "output_mode": "content"}
    assert "read" not in ev and "glob" not in ev and "bash" not in ev


def test_grep_without_path(repo):
    ev = capture.handle(_tool(repo, "Grep", {"pattern": "foo"}), PID)
    assert ev["path"] is None and ev["outside_repo"] is False
    assert ev["grep"] == {"pattern": "foo", "glob": None, "output_mode": None}


def test_glob_event(repo):
    ev = capture.handle(_tool(repo, "Glob", {"pattern": "**/*.py"}), PID)
    assert ev["path"] is None and ev["glob"] == {"pattern": "**/*.py"}


def test_edit_event_with_structured_patch(repo):
    ev = capture.handle(_tool(
        repo, "Edit",
        {"file_path": str(repo / "src" / "app.py"), "old_string": "OLDCANARY",
         "new_string": "NEWCANARY", "replace_all": False},
        {"filePath": str(repo / "src" / "app.py"), "oldString": "OLDCANARY",
         "newString": "NEWCANARY", "originalFile": "ORIGINALCANARY",
         "replaceAll": False, "userModified": False,
         "structuredPatch": [{"oldStart": 1, "oldLines": 3, "newStart": 1,
                              "newLines": 3,
                              "lines": [" x", "-y", "+z", " x"]}]}), PID)
    assert ev["path"] == "src/app.py"
    assert ev["edit"] == {"start_line": 2, "end_line": 2,
                          "lines_source": "patch", "created": None}


def test_write_event(repo):
    ev = capture.handle(_tool(
        repo, "Write",
        {"file_path": str(repo / "new.py"), "content": "a\nb\nCONTENTCANARY\n"},
        {"type": "create", "filePath": str(repo / "new.py"),
         "content": "a\nb\nCONTENTCANARY\n", "originalFile": None,
         "structuredPatch": [], "userModified": False}), PID)
    assert ev["path"] == "new.py"
    assert ev["edit"] == {"start_line": 1, "end_line": 3,
                          "lines_source": "whole", "created": True}


def test_multiedit_and_notebookedit_events(repo):
    ev = capture.handle(_tool(
        repo, "MultiEdit", {"file_path": str(repo / "src" / "app.py"),
                            "edits": [{"old_string": "a", "new_string": "b"}]}),
        PID)
    assert ev["path"] == "src/app.py"
    assert ev["edit"] == {"start_line": None, "end_line": None,
                          "lines_source": None, "created": None}
    ev = capture.handle(_tool(
        repo, "NotebookEdit", {"notebook_path": str(repo / "nb.ipynb"),
                               "new_source": "CELLCANARY"}), PID)
    assert ev["tool"] == "NotebookEdit" and ev["path"] == "nb.ipynb"
    assert ev["edit"]["lines_source"] is None


def test_bash_event_shape(repo):
    ev = _bash(repo, "code-search search daemon idle exit")
    assert ev["path"] is None and ev["outside_repo"] is False
    assert ev["bash"] == {"kind": "search", "segments": [
        {"type": "search", "cmd": "code-search search",
         "pattern": "daemon idle exit", "paths": []}]}


def test_outside_repo_path_is_null_with_flag(repo, home):
    ev = capture.handle(_tool(
        repo, "Read", {"file_path": "/home/somebody/secret-dir/notes.txt"}),
        PID)
    assert ev["path"] is None and ev["outside_repo"] is True
    ev = capture.handle(_tool(
        repo, "Edit", {"file_path": "/home/somebody/secret-dir/notes.txt",
                       "old_string": "a", "new_string": "b"},
        {"structuredPatch": [{"newStart": 4, "lines": ["+b"]}]}), PID)
    assert ev["path"] is None and ev["outside_repo"] is True
    assert ev["edit"]["start_line"] is None
    assert b"secret-dir" not in _tree_bytes(home)
    assert b"somebody" not in _tree_bytes(home)


def test_repo_root_path_is_dot(repo):
    ev = capture.handle(_tool(
        repo, "Grep", {"pattern": "x", "path": str(repo)}), PID)
    assert ev["path"] == "." and ev["outside_repo"] is False


def test_failure_event_gives_ok_false(repo, home):
    ev = capture.handle(_failure(
        repo, "Bash", {"command": 'code-search search "nothing matches"',
                       "description": "search"}), PID)
    assert ev["ok"] is False and ev["interrupted"] is False
    assert ev["duration_ms"] == 12
    assert ev["bash"]["kind"] == "search"
    assert ev["bash"]["segments"][0]["pattern"] == "nothing matches"
    assert b"SECRETERRORTEXT" not in _tree_bytes(home)
    ev = capture.handle(_failure(
        repo, "Read", {"file_path": str(repo / "gone.py")},
        is_interrupt=True), PID)
    assert ev["ok"] is False and ev["interrupted"] is True
    assert ev["path"] == "gone.py"


def test_subagent_event_carries_agent_id(repo):
    ev = capture.handle(_tool(
        repo, "Read", {"file_path": str(repo / "src" / "app.py")},
        agent_id="a1b2c3", agent_type="Explore"), PID)
    assert ev["agent_id"] == "a1b2c3" and ev["agent_type"] == "Explore"
    assert ev["prompt_id"] == "p-1"


def test_tools_outside_the_matcher_are_not_logged(repo):
    assert capture.handle(_tool(repo, "WebFetch", {"url": "https://x"}),
                          PID) is None
    assert _events("tool") == []


def test_transcript_path_and_tool_response_never_stored(repo, home):
    capture.handle(_tool(
        repo, "Read", {"file_path": str(repo / "src" / "app.py")},
        {"type": "text", "file": {"content": "FILECONTENTCANARY"}}), PID)
    blob = _tree_bytes(home)
    assert b"FILECONTENTCANARY" not in blob
    assert b"TRANSCRIPTCANARY" not in blob and b".claude/projects" not in blob


# ---- Bash scenarios ----------------------------------------------------------
SEARCH_NULL = [{"type": "search", "cmd": "code-search search",
                "pattern": None, "paths": []}]

BASH_CASES = [
    # (command, kind, segments, strings that must appear nowhere)
    ('curl -H "Authorization: Bearer TOKEN123SECRET" https://x.example | head',
     "other", [], ["TOKEN123SECRET", "Authorization", "x.example", "curl"]),
    ("psql postgres://dbuser:DBPASSW0RD@dbhost/db -c q | grep foo",
     "other", [], ["DBPASSW0RD", "dbuser", "dbhost", "psql"]),
    ("export TOKEN=abcSECRETabc; make | tail",
     "other", [], ["abcSECRETabc", "TOKEN"]),
    ("cat .env", "locate",
     [{"type": "read", "cmd": "cat", "pattern": None, "paths": [".env"]}],
     ["ENVFILECONTENT"]),
    ("cat ~/.ssh/id_rsa", "other", [], ["id_rsa", ".ssh"]),
    ('git commit -m "fix; find the bug SECRETMSG"', "other", [],
     ["SECRETMSG", "find the bug"]),
    ("cd /Users/name/proj && code-search search foo", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "foo",
       "paths": []}], ["/Users/name"]),
    ("rg -n pattern src/", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "pattern", "paths": ["src"]}],
     []),
    ("grep -e pat f", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "pat", "paths": ["f"]}], []),
    ("git grep foo", "locate",
     [{"type": "grep", "cmd": "git grep", "pattern": "foo", "paths": []}], []),
    ('find . -name "*.py"', "locate",
     [{"type": "find", "cmd": "find", "pattern": "*.py", "paths": ["."]}], []),
    ("code-search search $(cat /tmp/SECRETQ.txt)", "search", SEARCH_NULL,
     ["SECRETQ"]),
    ("echo `whoami` SECRETARG", "other", [], ["SECRETARG", "whoami"]),
    ("cat <<EOF > out.txt\nHEREDOCSECRET\nEOF", "other", [],
     ["HEREDOCSECRET"]),
    ("python3 - <<'PY'\ncode-search search inside heredoc HSECRET\nPY",
     "search", SEARCH_NULL, ["HSECRET"]),
    ('grep "unbalanced SECRETQUOTE src', "other", [], ["SECRETQUOTE"]),
    ('q=x; code-search search "$q"', "search", SEARCH_NULL, []),
    ("a | grep foo", "other", [], ["foo"]),
    ("sed -i s/a/b/ f", "other", [], ["s/a/b/"]),
    ('code-search search "daemon idle" 2>&1 | head', "search",
     [{"type": "search", "cmd": "code-search search",
       "pattern": "daemon idle", "paths": []}], []),
    ("grep foo src 2>/dev/null", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": ["src"]}],
     ["/dev/null", "dev/null"]),
    # more of the rules
    ("code-search search --top 10 --all idle exit", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "idle exit",
       "paths": []}], []),
    ("FOO=SECRETENV /usr/bin/grep -rn -A 3 --include '*.py' needle src f",
     "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "needle",
       "paths": ["src", "f"]}], ["SECRETENV", "/usr/bin"]),
    ("grep needle /etc/passwd src/app.py", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "needle",
       "paths": ["src/app.py"]}], ["/etc/passwd"]),
    ("grep /home/alice/private/thing src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "<abs>", "paths": ["src"]}],
     ["alice"]),
    ("git ls-files src", "locate",
     [{"type": "find", "cmd": "git ls-files", "pattern": None,
       "paths": ["src"]}], []),
    ("fd daemon engine", "locate",
     [{"type": "find", "cmd": "fd", "pattern": "daemon",
       "paths": ["engine"]}], []),
    ("ls", "locate",
     [{"type": "read", "cmd": "ls", "pattern": None, "paths": []}], []),
    ("ls -la /etc/secretdir", "other", [], ["secretdir"]),
    ("sed -n 1,20p engine/daemon.py", "locate",
     [{"type": "read", "cmd": "sed", "pattern": None,
       "paths": ["engine/daemon.py"]}], ["1,20p"]),
    ("awk '{print $1 \"AWKSECRET\"}' f", "locate",
     [{"type": "read", "cmd": "awk", "pattern": None, "paths": ["f"]}],
     ["AWKSECRET"]),
    ("head -5 src/app.py > /tmp/outSECRET.txt", "locate",
     [{"type": "read", "cmd": "head", "pattern": None,
       "paths": ["src/app.py"]}], ["outSECRET"]),
    ("grep foo$BAR src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None, "paths": ["src"]}],
     ["BAR"]),
    ("cat src/app.py | wc -l && rg -t py thing", "locate",
     [{"type": "read", "cmd": "cat", "pattern": None, "paths": ["src/app.py"]},
      {"type": "grep", "cmd": "rg", "pattern": "thing", "paths": []}], []),
    # a newline ends a command: the next line is never taken as arguments
    ("code-search search first query\ncurl -H 'X-Key: NEXTLINESECRET' https://h",
     "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "first query",
       "paths": []}], ["NEXTLINESECRET", "curl"]),
    ("cat src/app.py \\\n  f", "locate",
     [{"type": "read", "cmd": "cat", "pattern": None,
       "paths": ["src/app.py", "f"]}], []),
    ("make test", "other", [], ["make"]),
    # a "#" comment ends at the newline: the next line is never arguments
    ("code-search search 'daemon idle' # try this first\n"
     "curl -H 'Authorization: Bearer S3CR3T' https://x", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "daemon idle",
       "paths": []}], ["S3CR3T", "Authorization", "curl", "try this"]),
    ("code-search search foo # note\nexport TOKEN=S3CR3T", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "foo",
       "paths": []}], ["S3CR3T", "note", "TOKEN"]),
    ("grep -e # c\nS3CR3T", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None, "paths": []}],
     ["S3CR3T"]),
    ("echo hi # x\ngrep foo src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": ["src"]}],
     []),
    # an apostrophe inside a comment must not open a quote
    ("code-search search foo # don't worry\n"
     "curl -H 'Authorization: Bearer S3CR3T' https://x\n"
     "echo 'a; grep QUOTEDSECRET src'", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "foo",
       "paths": []}], ["S3CR3T", "QUOTEDSECRET", "worry"]),
    ("# only a comment; grep COMMENTSECRET src", "other", [],
     ["COMMENTSECRET"]),
    # "#" inside a word or inside quotes is not a comment
    ("grep '#include' src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "#include",
       "paths": ["src"]}], []),
    ("grep foo#bar src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo#bar",
       "paths": ["src"]}], []),
    # ANSI-C and locale strings: shlex and bash disagree, so nothing is kept
    ("git commit -m $'don\\'t; grep TOKEN_abc src #x'", "other", [],
     ["TOKEN_abc"]),
    ('echo $"x"; grep LOCSECRET src', "other", [], ["LOCSECRET"]),
    ("code-search search $'a\\'b' ANSISECRET", "search", SEARCH_NULL,
     ["ANSISECRET"]),
    # values of flags are not patterns
    ("rg -j 4 foo src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "foo", "paths": ["src"]}], []),
    ("rg --type-not js X src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "X", "paths": ["src"]}], []),
    # rg reads -rA as --replace A, so 3 is the pattern
    ("rg -rA 3 X src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "3", "paths": ["src"]}], []),
    ("rg -nr A X src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "X", "paths": ["src"]}], []),
    # a value attached to its short flag
    ("rg -tmd TODO src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "TODO", "paths": ["src"]}],
     []),
    ("rg -g'*.md' TODO src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "TODO", "paths": ["src"]}],
     []),
    ("rg -g'*.d' foo", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "foo", "paths": []}], []),
    ("fd -td foo src", "locate",
     [{"type": "find", "cmd": "fd", "pattern": "foo", "paths": ["src"]}], []),
    ("fd -te X", "locate",
     [{"type": "find", "cmd": "fd", "pattern": "X", "paths": []}], []),
    ("grep -efoo src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": ["src"]}],
     []),
    ("grep -rnA3 foo src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": ["src"]}],
     []),
    ("ag -t X src", "locate",
     [{"type": "grep", "cmd": "ag", "pattern": "X", "paths": ["src"]}], []),
    ("ag -f X src", "locate",
     [{"type": "grep", "cmd": "ag", "pattern": "X", "paths": ["src"]}], []),
    ("ag -A 3 X src", "locate",
     [{"type": "grep", "cmd": "ag", "pattern": "X", "paths": ["src"]}], []),
    # a "$" before a closing quote is an end anchor, not an ANSI-C string:
    # the segment is kept (pattern null by the "$" rule, paths kept)
    ("grep 'foo$' src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None, "paths": ["src"]}],
     []),
    ('grep "foo$" src', "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None, "paths": ["src"]}],
     []),
    ("rg 'TODO$'", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": None, "paths": []}], []),
    ("grep -E '^(a|b)$' src/app.py", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None,
       "paths": ["src/app.py"]}], []),
    ("grep 'a$' src; echo $'x'; grep ANSITAIL src", "other", [],
     ["ANSITAIL"]),
    ("grep \\$'x; grep ESCSECRET src'", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": None, "paths": []}],
     ["ESCSECRET"]),
    # after "--" every word is a query term, as argparse reads it
    ("code-search search -- --flag=/abs q", "search",
     [{"type": "search", "cmd": "code-search search",
       "pattern": "--flag=/abs q", "paths": []}], []),
    ("grep -rne needle src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "needle",
       "paths": ["src"]}], []),
    ("rg --regexp=needle src", "locate",
     [{"type": "grep", "cmd": "rg", "pattern": "needle", "paths": ["src"]}],
     []),
    ("grep -E 'a|b' src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "a|b", "paths": ["src"]}],
     []),
    ("grep -- -x src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "-x", "paths": ["src"]}],
     []),
    ("fd -e py . /x", "locate",
     [{"type": "find", "cmd": "fd", "pattern": None, "paths": ["."]}], []),
    ("fd -t f daemon engine", "locate",
     [{"type": "find", "cmd": "fd", "pattern": "daemon",
       "paths": ["engine"]}], []),
    ("fd daemon -x rm EXECSECRET", "locate",
     [{"type": "find", "cmd": "fd", "pattern": "daemon", "paths": []}],
     ["EXECSECRET"]),
    ("find . -type f -maxdepth 2 -name '*.py'", "locate",
     [{"type": "find", "cmd": "find", "pattern": "*.py", "paths": ["."]}],
     []),
    ("grep 2 > x", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "2", "paths": []}], []),
    ("grep foo src 2> /tmp/errSECRET", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": ["src"]}],
     ["errSECRET"]),
    ("(grep foo src); grep bar src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "bar", "paths": ["src"]}],
     []),
    ("make |& grep PIPEDTERM", "other", [], ["PIPEDTERM"]),
    # paths outside the repo never pass through the pattern rule
    ("fd . ../../outside_X", "locate",
     [{"type": "find", "cmd": "fd", "pattern": None, "paths": ["."]}],
     ["outside_X"]),
    ("fd some/other/place", "locate",
     [{"type": "find", "cmd": "fd", "pattern": None, "paths": []}],
     ["other/place"]),
    ("grep ../../outside/secretdir src", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "<abs>", "paths": ["src"]}],
     ["secretdir"]),
    ("code-search search q /home/alice/X", "search",
     [{"type": "search", "cmd": "code-search search", "pattern": "q <abs>",
       "paths": []}], ["alice"]),
    ("code-search search q ~/notes ../up 'two /home/bob/y'", "search",
     [{"type": "search", "cmd": "code-search search",
       "pattern": "q <abs> <abs> two <abs>", "paths": []}],
     ["notes", "bob"]),
    # a subshell: the "(" stops the first segment, the ")" ends the second
    ("(cd src && grep foo SUBSHELLARG)", "locate",
     [{"type": "grep", "cmd": "grep", "pattern": "foo", "paths": []}],
     ["SUBSHELLARG"]),
]


@pytest.mark.parametrize("command,kind,segments,secrets", BASH_CASES)
def test_bash_scenarios(repo, home, command, kind, segments, secrets):
    ev = _bash(repo, command)
    assert ev["bash"] == {"kind": kind, "segments": segments}
    assert ev["path"] is None and ev["outside_repo"] is False
    blob = _tree_bytes(home).replace(str(repo).encode(), b"")
    for secret in secrets + ["OUTPUTCANARY", "run it"]:
        assert secret.encode() not in blob, secret
    for seg in ev["bash"]["segments"]:
        assert seg["type"] in ("search", "grep", "find", "read")
        assert set(seg) == {"type", "cmd", "pattern", "paths"}


def test_raw_bash_command_is_never_a_field(repo):
    ev = _bash(repo, "grep foo src")
    assert "command" not in json.dumps(ev) and "description" not in ev


def test_bash_paths_resolve_against_hook_cwd(repo, home):
    assert capture.bash_segments("cat app.py", str(repo / "src"), str(repo)) \
        == ("locate", [{"type": "read", "cmd": "cat", "pattern": None,
                        "paths": ["src/app.py"]}])
    assert capture.bash_segments("cat app.py", str(repo), str(repo)) \
        == ("other", [])
    assert capture.bash_segments(None, str(repo), str(repo)) == ("other", [])


# ---- pattern rule ------------------------------------------------------------
def test_pattern_rule(repo, home):
    assert capture.clean_pattern(str(repo / "src" / "**" / "*.py"),
                                 str(repo)) == "src/**/*.py"
    assert capture.clean_pattern("/Users/alice/other/**/*.py",
                                 str(repo)) == "<abs>"
    assert capture.clean_pattern("~/notes/*.md", str(repo)) == "<abs>"
    assert capture.clean_pattern("**/*.py", str(repo)) == "**/*.py"
    assert capture.clean_pattern("x" * 5000, str(repo)) == "x" * 1000
    assert capture.clean_pattern(None, str(repo)) is None
    for outside in ("../../X/**", "..", "../x", "a/../../x", "./../x"):
        assert capture.clean_pattern(outside, str(repo)) == "<abs>", outside
    assert capture.clean_pattern("..foo", str(repo)) == "..foo"
    assert capture.clean_pattern("a/../b", str(repo)) == "a/../b"
    ev = capture.handle(_tool(repo, "Glob", {"pattern": "../../X/**"}), PID)
    assert ev["glob"] == {"pattern": "<abs>"}
    ev = capture.handle(_tool(
        repo, "Glob", {"pattern": "/Users/alice/other/**/*.py"}), PID)
    assert ev["glob"] == {"pattern": "<abs>"}
    ev = capture.handle(_tool(
        repo, "Grep", {"pattern": "/Users/alice/x", "glob":
                       str(repo / "src" / "*.py")}), PID)
    assert ev["grep"]["pattern"] == "<abs>"
    assert ev["grep"]["glob"] == "src/*.py"
    assert b"alice" not in _tree_bytes(home)


def test_rel_path(repo):
    root = str(repo)
    assert capture.rel_path(str(repo / "src" / "app.py"), root) == "src/app.py"
    assert capture.rel_path(root, root) == "."
    assert capture.rel_path("/etc/hosts", root) is None
    assert capture.rel_path(str(repo) + "-sibling/x.py", root) is None
    assert capture.rel_path(str(repo / "src" / ".." / ".." / "x"), root) is None
    assert capture.rel_path("app.py", root, str(repo / "src")) == "src/app.py"
    assert capture.rel_path(None, root) is None


# ---- prompts -----------------------------------------------------------------
@pytest.mark.parametrize("prompt,expected", [
    ('<agent-message from="x">done</agent-message>', True),
    ("<task-notification>\n<task-id>1</task-id>", True),
    ('  \n\t<agent-message from="x">', True),
    ("<div>make this a component</div>", False),
    ("<agent-messages>", False),
    ("fix the bug in <agent-message>", False),
    ("", False),
    (None, False),
])
def test_is_synthetic(prompt, expected):
    assert capture.is_synthetic(prompt) is expected


def test_named_file(repo):
    cwd, root = str(repo), str(repo)
    assert capture.named_file("fix the bug in src/app.py please", cwd, root)
    assert capture.named_file("look at daemon.py.", cwd, root)       # basename
    assert capture.named_file("see @engine/daemon.py, then go", cwd, root)
    assert capture.named_file("open %s now" % (repo / "f"), cwd, root)
    assert capture.named_file("app.py", str(repo / "src"), root)
    assert capture.named_file("look at DAEMON.PY", cwd, root)  # like the suffix
    assert not capture.named_file("make the search faster", cwd, root)
    assert not capture.named_file("edit nosuchfile.py and no/such/dir.py",
                                  cwd, root)
    assert not capture.named_file("the src/ directory", cwd, root)
    assert not capture.named_file(None, cwd, root)


def test_named_file_outside_repo_is_not_a_hit_and_not_stated(repo, monkeypatch):
    touched = []
    real = os.path.isfile
    monkeypatch.setattr(capture.os.path, "isfile",
                        lambda p: touched.append(str(p)) or real(p))
    assert not capture.named_file(
        "check /etc/hosts and ../../../etc/passwd and ~/x/y.py",
        str(repo), str(repo))
    assert not any("etc" in p for p in touched), touched
    assert all(p.startswith(str(repo) + os.sep) for p in touched), touched


def test_prompt_events(repo):
    ev = capture.handle(_prompt(repo, "fix src/app.py"), PID)
    r = registry.resolve(repo)
    assert ev == {"v": 2, "type": "prompt", "ts": ev["ts"], "session_id": SID,
                  "repo_id": r.repo_id, "family_id": r.family_id,
                  "prompt_id": "p-1", "synthetic": False, "named_file": True}
    ev = capture.handle(_prompt(repo, "make it faster", prompt_id="p-2"), PID)
    assert ev["synthetic"] is False and ev["named_file"] is False
    ev = capture.handle(_prompt(
        repo, '<agent-message from="worker">see src/app.py</agent-message>',
        prompt_id="p-3"), PID)
    assert ev["synthetic"] is True and ev["named_file"] is None


def test_synthetic_prompt_sequence(repo):
    """A background subagent's result arrives as a synthetic prompt with a new
    prompt_id; later main-thread tool calls carry the new id."""
    capture.handle(_prompt(repo, "find the daemon idle exit", prompt_id="p-1"),
                   PID)
    capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")},
                         agent_id="ag1", agent_type="general-purpose",
                         prompt_id="p-1"), PID)
    capture.handle(_prompt(
        repo, '<agent-message from="ag1">result</agent-message>',
        prompt_id="p-2"), PID)
    capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")},
                         prompt_id="p-2"), PID)
    got = [(e["type"], e["prompt_id"], e.get("synthetic"), e.get("agent_id"))
           for e in _events() if e["type"] in ("prompt", "tool")]
    assert got == [("prompt", "p-1", False, None), ("tool", "p-1", None, "ag1"),
                   ("prompt", "p-2", True, None), ("tool", "p-2", None, None)]


@pytest.mark.parametrize("prompt", [
    "PROMPTCANARY please fix src/app.py using secret PROMPTCANARY2",
    '<agent-message from="x">PROMPTCANARY result PROMPTCANARY2</agent-message>',
])
def test_prompt_text_is_stored_nowhere(repo, home, prompt):
    out = subprocess.run(
        [sys.executable, "-c",
         "import os, sys\n"
         "os.execv(sys.argv[1], [sys.argv[1]])\n",
         str(ROOT / "hooks" / "capture.sh")],
        input=json.dumps(_prompt(repo, prompt)).encode(),
        capture_output=True, preexec_fn=None,
        env=dict(os.environ, CODE_SEARCH_HOME=str(home)))
    # the exec'd script's parent is this pytest process: PID
    assert out.returncode == 0 and out.stdout == b"" and out.stderr == b""
    assert [e["type"] for e in _events()] == ["session_start", "prompt"]
    blob = _tree_bytes(home)
    assert b"PROMPTCANARY" not in blob
    assert b"result" not in blob and b"please" not in blob


# ---- edit lines --------------------------------------------------------------
def _patch(*hunks):
    return {"structuredPatch": [
        {"oldStart": s, "oldLines": 0, "newStart": s, "newLines": 0,
         "lines": lines} for s, lines in hunks]}


def test_edit_lines_observed_patch_is_2_to_2():
    out = capture.edit_lines("Edit", {}, _patch((1, [" x", "-y", "+z", " x"])))
    assert out == {"start_line": 2, "end_line": 2, "lines_source": "patch",
                   "created": None}


def test_edit_lines_multi_hunk():
    out = capture.edit_lines("MultiEdit", {}, _patch(
        (10, [" a", " b", "+c", "+d", " e"]),
        (40, [" a", "-b", "-c", "+d", " e", "+f"])))
    assert (out["start_line"], out["end_line"]) == (12, 43)
    assert out["lines_source"] == "patch"


def test_edit_lines_pure_deletion():
    out = capture.edit_lines("Edit", {}, _patch((5, [" a", "-b", "-c", " d"])))
    assert (out["start_line"], out["end_line"], out["lines_source"]) \
        == (6, 6, "patch")


def test_edit_lines_write_create_is_whole():
    out = capture.edit_lines(
        "Write", {"content": "a\nb\nc"},
        {"type": "create", "structuredPatch": [], "originalFile": None})
    assert out == {"start_line": 1, "end_line": 3, "lines_source": "whole",
                   "created": True}
    out = capture.edit_lines(
        "Write", {"content": "a\nb\n"},
        {"type": "update", "structuredPatch": [
            {"oldStart": 1, "oldLines": 2, "newStart": 1, "newLines": 2,
             "lines": [" a", "-x", "+b"]}]})
    assert out == {"start_line": 2, "end_line": 2, "lines_source": "patch",
                   "created": False}


def test_edit_lines_scan_fallback(tmp_path):
    f = tmp_path / "t.py"
    f.write_text("one\ntwo\nthree\nfour\nfive\n")
    ti = {"file_path": str(f), "old_string": "x", "new_string": "three\nfour"}
    out = capture.edit_lines("Edit", ti, None)       # no tool_response at all
    assert out == {"start_line": 3, "end_line": 4, "lines_source": "scan",
                   "created": None}
    out = capture.edit_lines("Edit", dict(ti, new_string="two\nthree\n"), {})
    assert (out["start_line"], out["end_line"]) == (2, 3)
    # rule 4: nothing to go on
    for bad in (dict(ti, replace_all=True), dict(ti, new_string=""),
                dict(ti, new_string="not in the file"),
                dict(ti, file_path=str(tmp_path / "missing.py"))):
        out = capture.edit_lines("Edit", bad, None)
        assert out["start_line"] is None and out["lines_source"] is None
    big = tmp_path / "big.py"
    big.write_bytes(b"three\n" + b"x" * (2 * 1024 * 1024))
    out = capture.edit_lines("Edit", dict(ti, file_path=str(big),
                                          new_string="three"), None)
    assert out["lines_source"] is None


@pytest.mark.parametrize("response", [
    "The file was updated", 17, None, [], {"unknown": 1},
    {"structuredPatch": "nope"}, {"structuredPatch": [{"newStart": "1"}]},
    {"structuredPatch": [{"newStart": 1, "lines": [3]}]},
    {"structuredPatch": [{"newStart": 1, "lines": [" only context"]}]},
    {"type": 5},
])
def test_edit_lines_odd_tool_response_never_raises(response):
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        out = capture.edit_lines(tool, {"file_path": "/nonexistent/x"},
                                 response)
        assert out["lines_source"] in (None, "whole")
        assert set(out) == {"start_line", "end_line", "lines_source", "created"}
    assert capture.edit_lines("Edit", "not a dict", response)["start_line"] \
        is None


def test_no_edit_content_reaches_the_log(repo, home):
    target = repo / "src" / "app.py"
    target.write_text("x\nNEWSTRINGCANARY\nx\n")
    capture.handle(_tool(
        repo, "Edit",
        {"file_path": str(target), "old_string": "OLDSTRINGCANARY",
         "new_string": "NEWSTRINGCANARY"},
        {"filePath": str(target), "oldString": "OLDSTRINGCANARY",
         "newString": "NEWSTRINGCANARY",
         "originalFile": "x\nOLDSTRINGCANARY\nORIGINALFILECANARY\n",
         "structuredPatch": [{"oldStart": 1, "oldLines": 3, "newStart": 1,
                              "newLines": 3, "lines": [
                                  " x", "-OLDSTRINGCANARY",
                                  "+NEWSTRINGCANARY", " x"]}]}), PID)
    capture.handle(_tool(
        repo, "Edit", {"file_path": str(target), "old_string": "q",
                       "new_string": "NEWSTRINGCANARY"}, "updated"), PID)
    capture.handle(_tool(
        repo, "Write", {"file_path": str(target),
                        "content": "WRITECONTENTCANARY\n"},
        {"type": "update", "content": "WRITECONTENTCANARY\n",
         "originalFile": "ORIGINALFILECANARY", "structuredPatch": []}), PID)
    evs = _events("tool")
    assert [e["edit"]["lines_source"] for e in evs] == ["patch", "scan", "whole"]
    assert [e["edit"]["start_line"] for e in evs] == [2, 2, 1]
    blob = _tree_bytes(home)
    for canary in (b"OLDSTRINGCANARY", b"NEWSTRINGCANARY", b"WRITECONTENTCANARY",
                   b"ORIGINALFILECANARY"):
        assert canary not in blob


# ---- session state -------------------------------------------------------------
def _state(pid=PID):
    return json.loads((paths.sessions_dir() / f"{pid}.json").read_text())


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_session_started_writes_state_and_event(repo, home):
    st = _state()
    r = registry.resolve(repo)
    assert st["v"] == 1 and st["claude_pid"] == PID
    assert list(st["sessions"]) == [SID]
    entry = st["sessions"][SID]
    assert entry["cwd"] == str(repo) and entry["root"] == str(repo)
    assert entry["repo_id"] == r.repo_id and entry["family_id"] == r.family_id
    assert entry["started"].endswith("Z")
    (ev,) = _events()
    assert ev == {"v": 2, "type": "session_start", "ts": entry["started"],
                  "session_id": SID, "repo_id": r.repo_id,
                  "family_id": r.family_id, "source": "startup", "model": None,
                  "protocol_version": ev["protocol_version"],
                  "build": usagelog.build_info()}
    import hashlib
    assert ev["protocol_version"] == \
        hashlib.sha256(PROTOCOL.encode()).hexdigest()[:8]
    assert _mode(paths.sessions_dir() / f"{PID}.json") == 0o600
    assert _mode(paths.usage_log_path()) == 0o600
    for d in (home, home / "logs", home / "state", paths.sessions_dir()):
        assert _mode(d) == 0o700


def test_session_start_copies_model_when_present(repo):
    capture.session_started(_start(repo, sid="s-model", model="claude-x",
                                   source="resume"), PID, PROTOCOL)
    ev = _events("session_start")[-1]
    assert ev["model"] == "claude-x" and ev["source"] == "resume"


def test_unknown_session_logs_nothing(repo):
    assert capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")},
                                sid="some-other-session"), PID) is None
    assert capture.handle(_prompt(repo, "hi", sid="some-other-session"),
                          PID) is None
    assert [e["type"] for e in _events()] == ["session_start"]


def test_no_state_file_logs_nothing(repo):
    assert capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")}),
                          PID + 1) is None
    assert [e["type"] for e in _events()] == ["session_start"]


def test_two_sessions_in_one_pid_file_both_capture(repo):
    capture.session_started(_start(repo, sid="second-session"), PID, PROTOCOL)
    assert sorted(_state()["sessions"]) == sorted([SID, "second-session"])
    a = capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")}), PID)
    b = capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")},
                             sid="second-session"), PID)
    assert a["session_id"] == SID and b["session_id"] == "second-session"


def test_session_ended_removes_only_its_entry_then_the_file(repo):
    capture.session_started(_start(repo, sid="second-session"), PID, PROTOCOL)
    capture.session_ended({"session_id": SID, "cwd": str(repo),
                           "hook_event_name": "SessionEnd", "reason": "other",
                           "prompt_id": "p-9"}, PID)
    assert list(_state()["sessions"]) == ["second-session"]
    ev = _events("session_end")[-1]
    r = registry.resolve(repo)
    assert ev == {"v": 2, "type": "session_end", "ts": ev["ts"],
                  "session_id": SID, "repo_id": r.repo_id,
                  "family_id": r.family_id, "reason": "other"}
    # ended session no longer captures; the other one still does
    assert capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")}),
                          PID) is None
    capture.session_ended({"session_id": "second-session",
                           "reason": "clear"}, PID)
    assert not (paths.sessions_dir() / f"{PID}.json").exists()
    assert len(_events("session_end")) == 2
    # no entry, no event
    capture.session_ended({"session_id": SID, "reason": "other"}, PID)
    assert len(_events("session_end")) == 2


def test_session_started_removes_state_of_dead_pids(repo):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    stale = paths.sessions_dir() / f"{dead.pid}.json"
    stale.write_text(json.dumps({"v": 1, "claude_pid": dead.pid,
                                 "sessions": {"old": {}}}))
    capture.session_started(_start(repo, sid="again"), PID, PROTOCOL)
    assert not stale.exists()
    assert (paths.sessions_dir() / f"{PID}.json").exists()


def test_session_in_repo_that_is_not_enabled_gets_nothing(home, tmp_path):
    other = make_repo(tmp_path, "notenabled")
    capture.session_started(_start(other), PID, PROTOCOL)
    assert not paths.sessions_dir().exists() or \
        list(paths.sessions_dir().iterdir()) == []
    assert not paths.usage_log_path().exists()
    assert capture.handle(_tool(other, "Read", {"file_path": str(other / "a.py")}),
                          PID) is None
    assert not paths.usage_log_path().exists()


def test_cwd_in_a_repo_that_is_not_enabled_logs_nothing(repo, tmp_path):
    other = make_repo(tmp_path, "notenabled")
    assert capture.handle(_tool(other, "Read",
                                {"file_path": str(other / "a.py")}), PID) is None
    assert capture.handle(_tool(tmp_path, "Read",
                                {"file_path": str(tmp_path / "x")}), PID) is None
    assert capture.handle(_prompt(other, "fix a.py"), PID) is None
    assert [e["type"] for e in _events()] == ["session_start"]


def test_cwd_in_another_worktree_of_the_enabled_repo_is_captured(repo, tmp_path):
    wt = tmp_path / "wt"
    _git("worktree", "add", "-q", str(wt), "-b", "side", cwd=repo)
    ev = capture.handle(_tool(wt, "Read", {"file_path": str(wt / "a.py")}), PID)
    r = registry.resolve(repo)
    assert ev["path"] == "a.py" and ev["family_id"] == r.family_id
    assert ev["repo_id"] == repoident.repo_id(wt.resolve()) != r.repo_id


def test_capture_false_disables_session_start(home, tmp_path):
    r = make_repo(tmp_path)
    registry.enable(r)
    paths.config_path().write_text(json.dumps({"capture": False}))
    capture.session_started(_start(r), PID, PROTOCOL)
    assert not (paths.sessions_dir() / f"{PID}.json").exists()
    assert not paths.usage_log_path().exists()
    assert capture.handle(_tool(r, "Read", {"file_path": str(r / "a.py")}),
                          PID) is None


def test_env_file_gets_export_only_for_a_valid_session_id(repo, tmp_path,
                                                          monkeypatch):
    env_file = tmp_path / "claude_env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
    capture.session_started(_start(repo), PID, PROTOCOL)
    assert env_file.read_text() == f"export CODE_SEARCH_SESSION_ID={SID}\n"
    for bad in ("x; rm -rf ~", "$(reboot)", "a b", "a\n", "x" * 129):
        capture.session_started(_start(repo, sid=bad), PID, PROTOCOL)
    assert env_file.read_text() == f"export CODE_SEARCH_SESSION_ID={SID}\n"


# ---- failures stay silent ------------------------------------------------------
def _run_capture_sh(home, stdin):
    """Run hooks/capture.sh the way exec form does: spawned directly, so the
    script's parent (its $PPID) is this process."""
    return subprocess.run(
        [str(ROOT / "hooks" / "capture.sh")], input=stdin,
        capture_output=True, env=dict(os.environ, CODE_SEARCH_HOME=str(home)))


def test_garbage_stdin_exits_zero_silently_and_logs_an_error_line(repo, home):
    for stdin in (b"GARBAGECANARY not json", b"", b"[1, 2]", b'"str"'):
        out = _run_capture_sh(home, stdin)
        assert (out.returncode, out.stdout, out.stderr) == (0, b"", b"")
    assert [e["type"] for e in _events()] == ["session_start"]
    err = (home / "logs" / "capture_errors.log")
    text = err.read_text()
    assert "JSONDecodeError" in text and "GARBAGECANARY" not in text
    assert _mode(err) == 0o600


def test_corrupt_state_file_exits_zero_silently(repo, home):
    (paths.sessions_dir() / f"{PID}.json").write_text("{broken")
    out = _run_capture_sh(home, json.dumps(
        _tool(repo, "Read", {"file_path": str(repo / "f")})).encode())
    assert (out.returncode, out.stdout, out.stderr) == (0, b"", b"")
    assert [e["type"] for e in _events()] == ["session_start"]


def test_session_functions_never_raise(home, tmp_path):
    capture.session_started({}, PID, PROTOCOL)
    capture.session_started({"session_id": 5, "cwd": 7}, PID, PROTOCOL)
    capture.session_started(None, PID, PROTOCOL)
    capture.session_ended(None, PID)
    capture.session_ended({"session_id": None}, PID)


def test_hang_is_cut_by_the_alarm(repo, home, tmp_path):
    # a stdin that never closes: the hook must give up on its own, silently
    r, w = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import engine.capture as c, os, sys\n"
         "c.HARD_TIMEOUT_S = 1\n"
         "os.getppid = lambda: %d\n"
         "sys.exit(c.main())\n" % PID],
        stdin=r, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
        env=dict(os.environ, CODE_SEARCH_HOME=str(home)))
    try:
        out, err = proc.communicate(timeout=10)
    finally:
        os.close(w)
        os.close(r)
    assert (proc.returncode, out, err) == (0, b"", b"")


# ---- review round ----------------------------------------------------------
def test_failed_edits_get_an_all_null_edit(repo):
    null = {"start_line": None, "end_line": None, "lines_source": None,
            "created": None}
    target = repo / "src" / "app.py"
    ev = capture.handle(_failure(
        repo, "Write", {"file_path": str(target), "content": "a\nb\nc\n"}),
        PID)
    assert ev["ok"] is False and ev["edit"] == null
    ev = capture.handle(_failure(
        repo, "Edit", {"file_path": str(target), "old_string": "nope",
                       "new_string": "y"}), PID)       # "y" is in the file
    assert ev["ok"] is False and ev["edit"] == null and ev["path"] == "src/app.py"


def test_fields_copied_from_stdin_are_validated(repo, home):
    ev = capture.handle(_tool(
        repo, "Grep", {"pattern": "x", "output_mode": "MODECANARY weird"},
        agent_id="id with CANARYID", agent_type="type; CANARYTYPE",
        tool_use_id="tool CANARYTOOL", prompt_id="p CANARYPROMPT"), PID)
    assert ev["grep"]["output_mode"] is None
    assert ev["agent_id"] is None and ev["agent_type"] is None
    assert ev["tool_use_id"] is None and ev["prompt_id"] is None
    ev = capture.handle(_tool(
        repo, "Grep", {"pattern": "x", "output_mode": "files_with_matches"},
        agent_id="a1b2", agent_type="plugin:general-purpose"), PID)
    assert ev["grep"]["output_mode"] == "files_with_matches"
    assert ev["agent_id"] == "a1b2"
    assert ev["agent_type"] == "plugin:general-purpose"
    capture.session_started(_start(repo, sid="s-odd", source="src CANARYSRC",
                                   model="claude-x-1[1m]"), PID, PROTOCOL)
    ev = _events("session_start")[-1]
    assert ev["source"] is None and ev["model"] == "claude-x-1[1m]"
    capture.session_ended({"session_id": "s-odd",
                           "reason": "why CANARYREASON"}, PID)
    assert _events("session_end")[-1]["reason"] is None
    assert b"CANARY" not in _tree_bytes(home)


def test_session_with_an_odd_session_id_is_not_captured(repo, home):
    for bad in ("has space SIDCANARY", "semi;SIDCANARY", "x" * 129):
        capture.session_started(_start(repo, sid=bad), PID, PROTOCOL)
        assert capture.handle(_tool(repo, "Read", {"file_path": str(repo / "f")},
                                    sid=bad), PID) is None
    assert list(_state()["sessions"]) == [SID]
    assert b"SIDCANARY" not in _tree_bytes(home)


def test_off_switch_stops_a_running_session(repo):
    read = _tool(repo, "Read", {"file_path": str(repo / "f")})
    assert capture.handle(read, PID) is not None
    paths.config_path().write_text(json.dumps({"capture": False}))
    assert capture.handle(read, PID) is None
    assert capture.handle(_prompt(repo, "fix src/app.py"), PID) is None
    assert [e["type"] for e in _events()] == ["session_start", "tool"]
    # the session still ends cleanly, without an event
    capture.session_ended({"session_id": SID, "reason": "other"}, PID)
    assert not (paths.sessions_dir() / f"{PID}.json").exists()
    assert _events("session_end") == []


def test_disable_stops_a_running_session(repo):
    read = _tool(repo, "Read", {"file_path": str(repo / "f")})
    assert capture.handle(read, PID) is not None
    registry.disable(repo)
    assert capture.handle(read, PID) is None
    assert capture.handle(_prompt(repo, "fix src/app.py"), PID) is None
    registry.enable(repo)
    assert capture.handle(read, PID) is not None


def test_capture_git_calls_take_no_optional_locks(repo, monkeypatch):
    """A plain `git status` or `ls-files` can take .git/index.lock and make
    the user's own `git add` fail."""
    import subprocess
    real = subprocess.run
    seen = []

    def spy(argv, *a, **kw):
        if argv and argv[0] == "git":
            seen.append((list(argv), kw.get("env")))
        return real(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    assert capture.named_file("look at daemon.py", str(repo), str(repo))
    assert usagelog.git_out(repo, "status", "--porcelain") is not None
    usagelog.build_info()
    assert len(seen) == 3
    for argv, env in seen:
        assert argv[1] == "--no-optional-locks", argv
        assert env["GIT_OPTIONAL_LOCKS"] == "0", argv


def test_capture_main_turns_optional_locks_off_for_its_process(repo, home):
    out = subprocess.run(
        [sys.executable, "-c",
         "import os, sys\n"
         "import engine.capture as c\n"
         "os.getppid = lambda: %d\n"
         "c.main()\n"
         "print(os.environ.get('GIT_OPTIONAL_LOCKS'))\n" % PID],
        input=json.dumps(_tool(repo, "Read", {"file_path": str(repo / "f")})),
        capture_output=True, text=True, cwd=ROOT,
        env=dict({k: v for k, v in os.environ.items()
                  if k != "GIT_OPTIONAL_LOCKS"}, CODE_SEARCH_HOME=str(home)))
    assert out.stdout.strip() == "0", out.stderr


def _fake_venv_ok(home):
    """What session_start.sh needs to get past its venv check."""
    import hashlib
    (home / "venv" / "bin").mkdir(parents=True, exist_ok=True)
    (home / "venv" / "bin" / "python3").touch()
    req = (ROOT / "engine" / "requirements.txt").read_bytes()
    (home / "venv.ok").write_text(hashlib.sha256(req).hexdigest())


def _hold_lock(path):
    """A process that holds an exclusive flock on path until killed."""
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, sys, time\n"
         "f = open(sys.argv[1], 'a')\n"
         "fcntl.flock(f, fcntl.LOCK_EX)\n"
         "print('held', flush=True)\n"
         "time.sleep(60)\n", str(path)], stdout=subprocess.PIPE)
    assert proc.stdout.readline().strip() == b"held"
    return proc


@pytest.mark.parametrize("lock", ["usage", "state"])
def test_session_hooks_do_not_wait_for_a_held_lock(repo, home, lock):
    """Both session hooks are synchronous: a stuck lock holder must cost them
    a bounded wait, and the rest of the hook (protocol text, watch, unwatch)
    must still happen."""
    import time
    _fake_venv_ok(home)
    env = dict(os.environ, CODE_SEARCH_HOME=str(home), CODE_SEARCH_SKIP_DAEMON="1")
    env.pop("CLAUDE_ENV_FILE", None)
    path = paths.usage_lock_path() if lock == "usage" \
        else paths.sessions_dir() / ".lock"
    holder = _hold_lock(path)
    try:
        t0 = time.monotonic()
        out = subprocess.run(
            [str(ROOT / "hooks" / "session_start.sh")], capture_output=True,
            input=json.dumps(_start(repo, sid="held-1")).encode(), env=env,
            timeout=30)
        took = time.monotonic() - t0
        assert out.returncode == 0, out.stderr
        ctx = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "Precision Protocol" in ctx
        assert b"[skip-daemon] session_pid=" in out.stderr   # reached the watch
        assert took < 1.5, f"session_start waited {took:.2f}s on a held lock"

        t0 = time.monotonic()
        out = subprocess.run(
            [str(ROOT / "hooks" / "session_end.sh")], capture_output=True,
            input=json.dumps({"session_id": SID, "cwd": str(repo),
                              "hook_event_name": "SessionEnd",
                              "reason": "other"}).encode(),
            env=env, timeout=30, preexec_fn=None)
        took = time.monotonic() - t0
        assert out.returncode == 0, out.stderr
        assert b"[skip-daemon] session_pid=" in out.stderr  # reached the unwatch
        assert took < 1.5, f"session_end waited {took:.2f}s on a held lock"
    finally:
        holder.kill()
        holder.wait()


def test_state_lock_wait_is_bounded(repo):
    import time
    holder = _hold_lock(paths.sessions_dir() / ".lock")
    try:
        t0 = time.monotonic()
        capture.session_started(_start(repo, sid="late"), PID, PROTOCOL)
        capture.session_ended({"session_id": SID, "reason": "other"}, PID)
        assert time.monotonic() - t0 < 1.0
    finally:
        holder.kill()
        holder.wait()
    assert list(_state()["sessions"]) == [SID]      # untouched, not corrupted
