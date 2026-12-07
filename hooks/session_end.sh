#!/usr/bin/env bash
# SessionEnd: best-effort unwatch. Daemon pid-pruning is the backstop.
set -uo pipefail
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The user's own PYTHONPATH is not passed on: an empty or relative entry in
# it would put the working directory (their project) on sys.path. This side
# is stdlib-only and needs nothing from it.
export PYTHONPATH="$PLUGIN_ROOT"

# $PPID = the long-lived Claude process that launched this hook (matches the
# pid session_start.sh registered the watch under). python's own
# os.getppid() would instead see this transient bash shell's pid — see
# session_start.sh for the full explanation. Using the wrong pid here makes
# unwatch a silent no-op against a pid that was never registered.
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

from engine import registry

payload = json.load(sys.stdin)
session_pid = int(os.environ["CODE_SEARCH_SESSION_PID"])
# Usage capture first: it depends only on the session state file.
try:
    from engine import capture
    capture.session_ended(payload, session_pid)
except Exception:
    pass
cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
r = registry.resolve(Path(cwd))
if not r.registered:
    sys.exit(0)

if not os.environ.get("CODE_SEARCH_SKIP_DAEMON"):   # test escape hatch
    from engine import client
    client.unwatch(cwd, session_pid)   # swallows DaemonUnavailable internally
else:
    # test-only debug line: exposes the pid that WOULD have been unwatched,
    # so test_hooks.sh can assert it's the long-lived caller pid and not
    # python's transient getppid().
    print(f"code-search: [skip-daemon] session_pid={session_pid}",
          file=sys.stderr)
PYEOF
python3 -c "$SCRIPT"
exit 0
