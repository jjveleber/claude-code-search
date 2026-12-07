#!/usr/bin/env bash
# SessionStart: gate on registry, ensure daemon+watch, inject Precision Protocol.
set -uo pipefail
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The user's own PYTHONPATH is not passed on: an empty or relative entry in
# it would put the working directory (their project) on sys.path. This side
# is stdlib-only and needs nothing from it.
export PYTHONPATH="$PLUGIN_ROOT"

# $PPID here is THIS script's parent — the long-lived Claude process that
# launched the hook. We must NOT use python's own os.getppid() below: since
# python runs as a child of this script, its parent is this transient bash shell,
# which exits as soon as the hook finishes. Registering the watch under that
# pid causes the daemon's prune_loop to reap it within one prune cycle
# (<=60s), even though the real session is still running.
export CODE_SEARCH_SESSION_PID="$PPID"

# The script is passed to python as an argument, so stdin stays the hook
# payload. Not a heredoc inside <(...) or $(...): bash 3.2 (macOS) cannot
# parse one that contains quotes. Not on an extra file descriptor either:
# under the stock macOS /usr/bin/python3 the script was not read that way.
IFS= read -r -d '' SCRIPT <<'PYEOF'
import sys
# `python3 -c` puts the working directory (the user's project) first on
# sys.path as "": drop it before any other import, so a project's own
# `engine` package or `json.py` is never imported in place of ours.
sys.path[:] = [p for p in sys.path if p]
import json
import os
from pathlib import Path

from engine import registry, setup_venv

payload = json.load(sys.stdin)
cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
session_id = payload.get("session_id", "unknown")

r = registry.resolve(Path(cwd))
if not r.family_enabled:
    # A capture state file for this pid can only be left over from a dead
    # Claude process whose pid was reused: remove it, or capture.sh would
    # start python on every tool call of this session.
    try:
        from engine import paths
        (paths.sessions_dir()
         / (os.environ["CODE_SEARCH_SESSION_PID"] + ".json")).unlink()
    except Exception:
        pass
    sys.exit(0)                     # silent for unregistered repos

if not r.registered:
    # inherited enablement: auto-register this worktree
    r = registry.register_worktree(Path(cwd))

if not setup_venv.venv_ok():
    print("code-search: central venv missing or stale — run: code-search setup",
          file=sys.stderr)
    sys.exit(0)                     # session proceeds without search

protocol = """## Precision Protocol

**Rule:** Before using `Read`, `Grep`, or `Glob` — if the exact file path was \
not given to you in the current task, run `code-search search "<query>"` first.

1. **File path given in task?**
   - **Yes** -> go to step 2
   - **No** -> run `code-search search "<query>"`, then go to step 2
2. **Grep** the exact location, then **Read** to confirm context.
3. If wrong spot, refine and repeat from step 2.
4. **Edit** only after verified.

**Never use `code-search` when the file is already known — that is what \
`Grep` is for.**

**Search scope:** Production and test code by default; results are labeled \
`[prod]`, `[test]`, `[doc]`, or `[generated]`. Use `--all` to include docs \
and generated files. Use `--top N` for more results."""

# The long-lived session pid, captured by the wrapping bash script as its
# own $PPID (see comment there for why python's os.getppid() is wrong).
session_pid = int(os.environ["CODE_SEARCH_SESSION_PID"])

# Usage capture: record the session before the watch call, so a daemon
# hiccup at session start does not disable capture for the session.
try:
    from engine import capture
    capture.session_started(payload, session_pid, protocol)
except Exception:
    pass

if not os.environ.get("CODE_SEARCH_SKIP_DAEMON"):   # test escape hatch
    from engine import client
    try:
        resp = client.watch(cwd, session_pid)
        if not resp.get("ok"):
            print(f"code-search: watch failed: {resp.get('error')}",
                  file=sys.stderr)
            sys.exit(0)
    except client.DaemonUnavailable as e:
        print(f"code-search: daemon unavailable: {e}", file=sys.stderr)
        sys.exit(0)
else:
    # test-only debug line: exposes the pid that WOULD have been registered,
    # so test_hooks.sh can assert it's the long-lived caller pid and not
    # python's transient getppid().
    print(f"code-search: [skip-daemon] session_pid={session_pid}",
          file=sys.stderr)

print(json.dumps({"hookSpecificOutput": {
    "hookEventName": "SessionStart",
    "additionalContext": protocol,
}}))
PYEOF
python3 -c "$SCRIPT"
