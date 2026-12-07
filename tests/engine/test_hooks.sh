#!/usr/bin/env bash
# tests/engine/test_hooks.sh — hook contract tests with stdin JSON fixtures.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export CODE_SEARCH_HOME="$TMP/csh"

fail() { echo "FAIL: $1"; exit 1; }

# fixture repo
REPO="$TMP/repo"
mkdir -p "$REPO" && cd "$REPO"
git init -q && git -c user.email=t@t -c user.name=t commit -q --allow-empty -m i

# Test 1: unregistered repo -> exit 0, empty stdout
OUT=$(echo "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
      | "$ROOT/hooks/session_start.sh") || fail "hook exited non-zero"
[ -z "$OUT" ] || fail "expected no output for unregistered repo, got: $OUT"

# Test 2: registered repo, no venv -> stderr warning, still exit 0, no context
PYTHONPATH="$ROOT" python3 -c "
from pathlib import Path
from engine import registry
registry.enable(Path('$REPO'))
"
ERR=$(echo "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
      | "$ROOT/hooks/session_start.sh" 2>&1 >/dev/null) || fail "hook non-zero"
echo "$ERR" | grep -q "code-search setup" || fail "expected setup warning, got: $ERR"

# Test 3: registered repo, venv.ok faked -> emits additionalContext JSON
# (venv_ok() also requires the venv interpreter to exist, so fake that too)
mkdir -p "$CODE_SEARCH_HOME/venv/bin"
touch "$CODE_SEARCH_HOME/venv/bin/python3"
python3 - <<EOF
import hashlib, pathlib
req = pathlib.Path("$ROOT/engine/requirements.txt").read_bytes()
pathlib.Path("$CODE_SEARCH_HOME/venv.ok").write_text(
    hashlib.sha256(req).hexdigest())
EOF
OUT=$(echo "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
      | CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_start.sh")
echo "$OUT" | python3 -c "
import json, sys
d = json.load(sys.stdin)
ctx = d['hookSpecificOutput']['additionalContext']
assert 'Precision Protocol' in ctx and 'code-search search' in ctx
assert d['hookSpecificOutput']['hookEventName'] == 'SessionStart'
" || fail "additionalContext malformed"

# Test 5: session pid handshake — session_start.sh must pass the long-lived
# caller pid (its own $PPID) into python, NOT python's transient
# os.getppid(). Under CODE_SEARCH_SKIP_DAEMON the hook still resolves and
# logs the session pid it WOULD have registered; invoked as a plain foreground
# command (here-string, no pipe/subshell) session_start.sh's direct parent is
# this test script process, so the logged pid must equal $$.
# This fails against the old os.getppid()-based code: os.getppid() would
# instead report the wrapping bash script's own (transient) pid, not $$.
CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_start.sh" \
    <<< "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
    2>"$TMP/err5.log" >/dev/null
grep -qE "session_pid=$$\$" "$TMP/err5.log" \
    || fail "expected session_pid=$$ (this test's pid), got: $(cat "$TMP/err5.log")"

# Test 6: same pid-handshake regression, but for session_end.sh — it has its
# own $PPID-vs-os.getppid() footgun (see the comment in session_end.sh) and
# had no test covering it; a revert to os.getppid() there would go
# undetected. REPO is already registered (Test 2), so session_end.sh's
# `if not r.registered` guard won't early-exit before reaching the pid line
# (unlike session_start, session_end does not gate on venv.ok).
CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_end.sh" \
    <<< "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
    2>"$TMP/err6.log" >/dev/null
grep -qE "session_pid=$$\$" "$TMP/err6.log" \
    || fail "expected session_pid=$$ (this test's pid), got: $(cat "$TMP/err6.log")"

# Test 4: session_end on unregistered repo -> silent success
echo "{\"session_id\":\"s1\",\"cwd\":\"$TMP\"}" \
    | "$ROOT/hooks/session_end.sh" || fail "session_end non-zero"

# Test 7: hooks.json must declare every hook in exec form (an "args" array).
# Claude Code runs a shell-form hook through `sh -c`; where sh does not exec
# its last command (dash: Ubuntu, WSL2) the hook's $PPID is then that
# transient sh, the watch is registered under a pid that is already gone,
# and the daemon prunes it within a minute. In exec form Claude Code spawns
# the script directly, so $PPID is the long-lived Claude process. Each script
# must also be directly executable for that: executable bit and a shebang.
python3 - "$ROOT" <<'PYEOF' || fail "hooks.json is not exec form, or a hook script is not executable"
import json, os, sys
root = sys.argv[1]
cfg = json.load(open(os.path.join(root, "hooks", "hooks.json")))
entries = [h for groups in cfg["hooks"].values() for g in groups
           for h in g["hooks"]]
assert len(entries) >= 2, entries
for h in entries:
    assert isinstance(h.get("args"), list), f"shell-form hook: {h}"
    script = h["command"].replace("${CLAUDE_PLUGIN_ROOT}", root)
    assert os.access(script, os.X_OK), f"not executable: {script}"
    with open(script, "rb") as f:
        assert f.read(2) == b"#!", f"no shebang: {script}"
PYEOF

# Test 8: the failure Test 7 guards against, shown on this machine. Run the
# hook the way the shell form does (`sh -c <path>`). Where sh does not exec,
# the pid the hook would register is NOT this test's pid, unlike the direct
# (exec form) call of Test 5. Where sh does exec (bash as sh, macOS) the two
# forms agree and there is nothing to show.
printf '#!/bin/sh\necho "$PPID"\n' > "$TMP/ppid.sh" && chmod +x "$TMP/ppid.sh"
sh -c "$TMP/ppid.sh" > "$TMP/probe.out"
if [ "$(cat "$TMP/probe.out")" != "$$" ]; then
    CODE_SEARCH_SKIP_DAEMON=1 sh -c "$ROOT/hooks/session_start.sh" \
        <<< "{\"session_id\":\"s1\",\"cwd\":\"$REPO\"}" \
        2>"$TMP/err8.log" >/dev/null
    grep -qE "session_pid=[0-9]+\$" "$TMP/err8.log" \
        || fail "shell-form run logged no session pid: $(cat "$TMP/err8.log")"
    if grep -qE "session_pid=$$\$" "$TMP/err8.log"; then
        fail "expected the shell form to see a transient sh pid, not $$"
    fi
else
    echo "note: sh execs its command here; shell and exec form agree"
fi

# ---- usage capture -----------------------------------------------------
# Hooks are spawned here as plain foreground commands with stdin from a file
# (no pipe, no subshell, no command substitution), the way Claude Code's exec
# form spawns them: the hook's $PPID is then this script's pid, $$, which
# plays the Claude process.
unset CLAUDE_ENV_FILE CLAUDE_CODE_SESSION_ID CODE_SEARCH_SESSION_ID
STATE="$CODE_SEARCH_HOME/state/sessions/$$.json"
USAGE="$CODE_SEARCH_HOME/logs/search_usage.jsonl"
SID="0c9c1d6e-3f0a-4d7e-9a53-000000000001"
SID2="0c9c1d6e-3f0a-4d7e-9a53-000000000002"
echo "x = 1" > "$REPO/mod.py"
cat > "$TMP/start.json" <<EOF
{"session_id":"$SID","cwd":"$REPO","hook_event_name":"SessionStart","source":"startup","transcript_path":"$TMP/t.jsonl"}
EOF
cat > "$TMP/start2.json" <<EOF
{"session_id":"$SID2","cwd":"$REPO","hook_event_name":"SessionStart","source":"resume","transcript_path":"$TMP/t.jsonl"}
EOF
cat > "$TMP/tool.json" <<EOF
{"session_id":"$SID","cwd":"$REPO","hook_event_name":"PostToolUse","tool_name":"Read","tool_input":{"file_path":"$REPO/mod.py"},"tool_response":{"file":{"content":"FILECANARY"}},"tool_use_id":"toolu_1","duration_ms":3,"prompt_id":"p1","effort":"medium","transcript_path":"$TMP/t.jsonl"}
EOF
cat > "$TMP/end.json" <<EOF
{"session_id":"$SID","cwd":"$REPO","hook_event_name":"SessionEnd","reason":"other","prompt_id":"p1","transcript_path":"$TMP/t.jsonl"}
EOF

# count_events <type>: number of v2 events of that type in the usage log
count_events() {
    PYTHONPATH="$ROOT" python3 -c "
import sys
from engine import usagelog
events, skipped = usagelog.read_events()
assert skipped == 0, skipped
print(sum(1 for e in events if e['type'] == sys.argv[1]))
" "$1"
}

# Test 9: every hook entry is exec form (an \"args\" list). In shell form the
# hook's parent is a transient sh, and the gate below could never open.
python3 -c "
import json, sys
hooks = json.load(open(sys.argv[1]))['hooks']
n = 0
for event, groups in hooks.items():
    for group in groups:
        for h in group['hooks']:
            assert isinstance(h.get('args'), list), (event, h)
            n += 1
for event in ('UserPromptSubmit', 'PostToolUse', 'PostToolUseFailure'):
    (h,) = hooks[event][0]['hooks']
    assert h['async'] is True and h['command'].endswith('/hooks/capture.sh'), h
assert n == 5, n
" "$ROOT/hooks/hooks.json" || fail "hooks.json: an entry is not exec form"

# Test 10: gate miss. With no state file for the caller, capture.sh exits 0,
# prints nothing, creates no file and never starts python.
mkdir -p "$TMP/fakebin"
cat > "$TMP/fakebin/python3" <<EOF
#!/bin/sh
echo started >> "$TMP/python-started"
EOF
chmod +x "$TMP/fakebin/python3"
[ ! -e "$STATE" ] || fail "state file should not exist before session start"
CODE_SEARCH_HOME="$TMP/csh-none" PATH="$TMP/fakebin:$PATH" \
    "$ROOT/hooks/capture.sh" < "$TMP/tool.json" > "$TMP/out8" 2>&1 \
    || fail "capture.sh non-zero on gate miss"
[ ! -s "$TMP/out8" ] || fail "capture.sh printed on gate miss: $(cat "$TMP/out8")"
[ ! -e "$TMP/csh-none" ] || fail "capture.sh created files on gate miss"
[ ! -e "$TMP/python-started" ] || fail "capture.sh started python on gate miss"

# Test 11: a gate miss costs about what a bash script that does nothing
# costs. Relative, so a slow runner does not fail it: N calls of capture.sh
# against N calls of a no-op script, best of 3 rounds each. Starting python
# on this path would cost several times more (Test 10 is the exact check
# that it does not). The only absolute bound is a 5 s sanity bound.
cat > "$TMP/noop.sh" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$TMP/noop.sh"
python3 - "$ROOT/hooks/capture.sh" "$TMP/noop.sh" "$TMP/tool.json" <<'PYEOF' \
    || fail "a gate miss costs much more than a bash no-op"
import subprocess
import sys
import time

hook, noop, stdin = sys.argv[1:4]
N = 100


def total(cmd):
    start = time.time()
    for _ in range(N):
        with open(stdin, "rb") as f:
            subprocess.call([cmd], stdin=f)
    return time.time() - start


# the rounds alternate, so a busy moment hits both
rounds = [(total(noop), total(hook)) for _ in range(3)]
base, gate = min(r[0] for r in rounds), min(r[1] for r in rounds)
if gate > 3 * base + 0.05 or gate > 5.0:
    sys.exit("%d gate misses: %.3fs, %d no-ops: %.3fs" % (N, gate, N, base))
PYEOF

# Test 12: session start in an enabled repo records the session for the
# caller pid and logs session_start, also when the watch fails. The venv
# interpreter faked in Test 3 cannot run, so the daemon cannot start here.
BEFORE=$(count_events session_start)
"$ROOT/hooks/session_start.sh" < "$TMP/start.json" >/dev/null 2>&1 || true
[ -e "$STATE" ] || fail "no state file after session_start with a failing watch"
python3 -c "
import json, sys
st = json.load(open(sys.argv[1]))
e = st['sessions'][sys.argv[2]]
assert st['v'] == 1 and st['claude_pid'] == int(sys.argv[3]), st
assert e['cwd'] == sys.argv[4] and len(e['repo_id']) == 16, e
" "$STATE" "$SID" "$$" "$REPO" || fail "state entry malformed"
[ "$(count_events session_start)" = "$((BEFORE + 1))" ] \
    || fail "session_start not logged when the watch failed"
[ "$(stat -c %a "$STATE" 2>/dev/null || stat -f %Lp "$STATE")" = "600" ] \
    || fail "state file is not 0600"
[ "$(stat -c %a "$USAGE" 2>/dev/null || stat -f %Lp "$USAGE")" = "600" ] \
    || fail "usage log is not 0600"
[ "$(stat -c %a "$CODE_SEARCH_HOME" 2>/dev/null || stat -f %Lp "$CODE_SEARCH_HOME")" = "700" ] \
    || fail "home is not 0700"

# the gate now opens: the fake python3 is reached (control for Test 10)
PATH="$TMP/fakebin:$PATH" "$ROOT/hooks/capture.sh" < "$TMP/tool.json"
[ -e "$TMP/python-started" ] || fail "gate did not open after session start"

# Test 13: capture.sh spawned directly by that same parent appends a tool event
"$ROOT/hooks/capture.sh" < "$TMP/tool.json" > "$TMP/out11" 2>&1 \
    || fail "capture.sh non-zero"
[ ! -s "$TMP/out11" ] || fail "capture.sh printed: $(cat "$TMP/out11")"
[ "$(count_events tool)" = "1" ] || fail "tool event not logged"
PYTHONPATH="$ROOT" python3 -c "
import sys
from engine import usagelog
(e,) = [e for e in usagelog.read_events()[0] if e['type'] == 'tool']
assert e['tool'] == 'Read' and e['path'] == 'mod.py' and e['ok'] is True, e
assert e['session_id'] == sys.argv[1] and e['prompt_id'] == 'p1', e
" "$SID" || fail "tool event malformed"
if grep -rq "FILECANARY" "$CODE_SEARCH_HOME"; then
    fail "tool_response content reached CODE_SEARCH_HOME"
fi

# Test 13b: a project with its own top-level "engine" package. The hook runs
# with the project as its working directory and must still import the
# plugin's engine, never run the project's code.
mkdir -p "$REPO/engine"
echo "open('$TMP/project-code-ran', 'w').close()" > "$REPO/engine/__init__.py"
"$ROOT/hooks/capture.sh" < "$TMP/tool.json" > "$TMP/out13b" 2>&1 \
    || fail "capture.sh non-zero in a project with an engine package"
rm -rf "$REPO/engine"
[ ! -s "$TMP/out13b" ] || fail "capture.sh printed: $(cat "$TMP/out13b")"
[ ! -e "$TMP/project-code-ran" ] \
    || fail "capture.sh imported the project's own engine package"
[ "$(count_events tool)" = "2" ] || fail "tool event not logged from such a project"

# Test 14: sh -c invocation (shell form). It must exit 0 and print nothing
# whether or not it logs: dash does not exec the script, so its \$PPID is a
# transient sh and the gate stays shut; bash-as-sh execs and logs. This is
# why exec form is required, and shell form must never error.
sh -c "$ROOT/hooks/capture.sh" < "$TMP/tool.json" > "$TMP/out12" 2>&1 \
    || fail "sh -c capture.sh non-zero"
[ ! -s "$TMP/out12" ] || fail "sh -c capture.sh printed: $(cat "$TMP/out12")"

# Test 15: CLAUDE_ENV_FILE receives the export line for a valid session id;
# an invalid one writes nothing (the file is run as shell code).
CLAUDE_ENV_FILE="$TMP/envfile" CODE_SEARCH_SKIP_DAEMON=1 \
    "$ROOT/hooks/session_start.sh" < "$TMP/start2.json" >/dev/null 2>&1 \
    || fail "session_start non-zero"
[ "$(cat "$TMP/envfile")" = "export CODE_SEARCH_SESSION_ID=$SID2" ] \
    || fail "env file content: $(cat "$TMP/envfile" 2>&1)"
cat > "$TMP/start-bad.json" <<EOF
{"session_id":"x; touch $TMP/pwned","cwd":"$REPO","hook_event_name":"SessionStart","source":"startup"}
EOF
CLAUDE_ENV_FILE="$TMP/envfile-bad" CODE_SEARCH_SKIP_DAEMON=1 \
    "$ROOT/hooks/session_start.sh" < "$TMP/start-bad.json" >/dev/null 2>&1 \
    || fail "session_start non-zero"
[ ! -s "$TMP/envfile-bad" ] || fail "invalid session id reached the env file"

# Test 16: session_end removes its own entry and logs session_end; the
# second session id in the file survives.
CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_end.sh" < "$TMP/end.json" \
    >/dev/null 2>&1 || fail "session_end non-zero"
python3 -c "
import json, sys
s = json.load(open(sys.argv[1]))['sessions']
assert sys.argv[2] not in s and sys.argv[3] in s, sorted(s)
" "$STATE" "$SID" "$SID2" || fail "session_end did not remove only its entry"
PYTHONPATH="$ROOT" python3 -c "
import sys
from engine import usagelog
ends = [e for e in usagelog.read_events()[0]
        if e['type'] == 'session_end' and e['session_id'] == sys.argv[1]]
assert len(ends) == 1 and ends[0]['reason'] == 'other', ends
" "$SID" || fail "session_end not logged"
# the ended session no longer captures
BEFORE=$(count_events tool)
"$ROOT/hooks/capture.sh" < "$TMP/tool.json"
[ "$(count_events tool)" = "$BEFORE" ] || fail "ended session still captured"

# Test 16b: both session hooks, run in a project that has its own top-level
# "engine" package and a "json.py", import the plugin's engine and the
# standard library, never the project's files, and still do their work,
# also when the user's own PYTHONPATH has a relative and an empty entry.
BEFORE_START=$(count_events session_start)
BEFORE_END=$(count_events session_end)
mkdir -p "$REPO/engine"
echo "open('$TMP/project-code-ran', 'w').close()" > "$REPO/engine/__init__.py"
cp "$REPO/engine/__init__.py" "$REPO/json.py"
SID3="0c9c1d6e-3f0a-4d7e-9a53-000000000003"
echo "{\"session_id\":\"$SID3\",\"cwd\":\"$REPO\",\"hook_event_name\":\"SessionStart\",\"source\":\"startup\"}" > "$TMP/start3.json"
echo "{\"session_id\":\"$SID3\",\"cwd\":\"$REPO\",\"hook_event_name\":\"SessionEnd\",\"reason\":\"other\"}" > "$TMP/end3.json"
PYTHONPATH=".:" \
CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_start.sh" < "$TMP/start3.json" \
    > "$TMP/out16b" 2> "$TMP/err16b" || fail "session_start non-zero in such a project"
grep -q "Precision Protocol" "$TMP/out16b" \
    || fail "session_start gave no protocol in a project with an engine package"
grep -q "session_pid=$$" "$TMP/err16b" || fail "session_start did not reach the watch"
PYTHONPATH=".:" \
CODE_SEARCH_SKIP_DAEMON=1 "$ROOT/hooks/session_end.sh" < "$TMP/end3.json" \
    > "$TMP/out16b" 2> "$TMP/err16b" || fail "session_end non-zero in such a project"
grep -q "session_pid=$$" "$TMP/err16b" || fail "session_end did not reach the unwatch"
rm -rf "$REPO/engine" "$REPO/json.py"
[ ! -e "$TMP/project-code-ran" ] \
    || fail "a session hook imported the project's own engine package or json.py"
[ "$(count_events session_start)" = "$((BEFORE_START + 1))" ] \
    || fail "session_start not logged from such a project"
[ "$(count_events session_end)" = "$((BEFORE_END + 1))" ] \
    || fail "session_end not logged from such a project"

# Test 16c: a session start in a repo that is not enabled removes a state
# file left under the caller's pid (a dead Claude process whose pid was
# reused), so capture.sh stops at its gate again.
[ -e "$STATE" ] || fail "expected the state file to still exist before Test 16c"
mkdir -p "$TMP/plain"
echo "{\"session_id\":\"s9\",\"cwd\":\"$TMP/plain\"}" > "$TMP/start9.json"
"$ROOT/hooks/session_start.sh" < "$TMP/start9.json" > "$TMP/out16c" 2>&1 \
    || fail "session_start non-zero in a repo that is not enabled"
[ ! -s "$TMP/out16c" ] || fail "session_start printed: $(cat "$TMP/out16c")"
[ ! -e "$STATE" ] || fail "stale state file survived a not-enabled session start"

# Test 17: capture.sh parses and stays bash 3.2 safe
bash -n "$ROOT/hooks/capture.sh" || fail "capture.sh does not parse"
if grep -q -e '\[\[' -e 'declare' -e '<(' "$ROOT/hooks/capture.sh"; then
    fail "capture.sh uses [[, declare or <("
fi
[ -x "$ROOT/hooks/capture.sh" ] || fail "capture.sh is not executable"

echo "ALL HOOK TESTS PASSED"
