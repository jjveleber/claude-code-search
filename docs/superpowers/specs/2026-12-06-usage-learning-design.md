# Usage Learning Design (v2 landing plan, steps 9 to 11)

**Date:** 2026-12-06
**Status:** Draft for adversarial review. Implements step 8 of `docs/v2-landing-plan.md`.
**Scope:** capture (step 9), insights with health check and episode review (step 10),
replay tuning (step 11). Rerank is not designed here. Only its data needs are.

Supersedes section A ("Search usage tracking") of
`docs/superpowers/specs/2026-07-07-central-install-design.md` and the hook design of
`docs/superpowers/specs/2026-04-30-search-usage-tracking-design.md`. The phase model
(observe, warn, block) from those documents is dropped: this design observes only. No hook
ever warns, blocks, or adds context because of what it observed.

## 0. Verified facts this design rests on

From `hooks-research.md` (official hooks reference, fetched 2026-12-06) plus three re-checks
of https://code.claude.com/docs/en/hooks.md made while writing this spec.

| Fact | Status | Used for |
|---|---|---|
| Hooks get JSON on stdin with `session_id`, `cwd`, `hook_event_name` | Confirmed | Everything |
| `prompt_id` (UUID of the prompt being processed, absent before first input) | Confirmed as a common field. Not shown in the per-event examples. | Task boundaries, with a time-based fallback |
| `agent_id`, `agent_type` present when the hook fires inside a subagent | Confirmed | Actor attribution |
| `PostToolUse` fires only after a tool call **succeeds**. `PostToolUseFailure` fires for failures with `tool_name`, `tool_input`, `tool_use_id`, `error`, `is_interrupt`, `duration_ms` | Confirmed (re-check) | Both events are captured. `code-search search` exits 2 on "No results found", so it lands in the failure event. |
| `PostToolUse` carries `tool_name`, `tool_input`, `tool_response`, `tool_use_id`, optional `duration_ms` | Confirmed | Tool events |
| `tool_input` for Read `{file_path, offset, limit}`, Grep `{pattern, path, glob, output_mode}`, Glob `{pattern, path}`, Edit `{file_path, old_string, new_string, replace_all}`, Write `{file_path, content}`, Bash `{command, ...}` | Confirmed | Targets |
| `tool_response` shape for Edit, Read, Grep, Glob, MultiEdit | **Unconfirmed** | Never required. See 2.6 for the fallback. |
| `UserPromptSubmit` delivers the full prompt in `prompt` | Confirmed | `named_file` boolean, computed in memory, text discarded |
| `async: true` command hooks receive the same stdin JSON and never block | Confirmed (re-check: "The hook receives the same JSON input via stdin as a synchronous hook") | All capture hooks except the two session hooks |
| Shell form runs the command through `sh -c`. Exec form (`"args"` present) spawns the command directly with no shell | Confirmed (re-check) | The `$PPID` gate, see 2.2 |
| `CLAUDE_ENV_FILE` is available to SessionStart hooks. Each later Bash command runs the file's contents first | Confirmed. Whether subagent Bash calls see it: not stated. | Session id for the CLI, as a hint only |
| An environment variable carrying the session id inside Bash tool commands | **Not documented.** Observed on this machine on 2026-12-06: `CLAUDE_CODE_SESSION_ID` is set in the Bash tool environment. `CLAUDE_SESSION_ID` (what `engine/cli.py` reads today) is not set. | Hint only, never relied on |
| In `-p` (headless) mode, async hooks still running at teardown are killed | Confirmed | Accepted loss of the last events of a headless run |

Measured on WSL2 on 2026-12-06 (bash 5.2, python 3.14, 200 and 50 runs): a bash script that
does one `[ -e file ]` test and exits costs 2.2 ms wall per call. `python3` startup plus
`import json, os, fcntl` plus parsing stdin costs 16 ms wall per call.

## 1. Overview

```
Claude Code session
  SessionStart hook (sync, exists)     writes state/sessions/<claude_pid>.json, logs session_start
  UserPromptSubmit hook (async)        logs prompt {named_file}            prompt text never stored
  PostToolUse / PostToolUseFailure     logs tool {tool, target, ok}        (async)
     Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit
  SessionEnd hook (sync, exists)       logs session_end, removes the state file

code-search search  ->  daemon cmd_search  ->  logs search {query, settings, every candidate}

All five event types append to one file: ~/.code-search/logs/search_usage.jsonl

code-search insights             reads the log, builds episodes, prints content-free findings + health check
code-search insights --episodes  prints failed and unclear episodes in full, local only
code-search tune [--apply]       replays logged queries against other settings
```

Design rules:

1. **Raw events at capture, classification at analysis.** Hit, miss, skip, thrash, over-use
   and unclear are computed by `engine/insights.py` from raw events. Changing a definition
   never loses data. The few capture-time decisions are listed in 2.9.
2. **Nothing leaves the machine.** No command in this design opens a network connection,
   writes outside `~/.code-search`, or has an export, upload, sync, or "share" option.
3. **Stdlib only** for hooks, `engine/capture.py`, `engine/usagelog.py`, `engine/insights.py`,
   `engine/tune.py` and the CLI. Heavy work (replay) happens in the daemon.
4. **Capture failures are silent.** Every hook path is wrapped so an exception exits 0 with no
   output. Capture must never break or slow a session.

## 2. Capture (step 9)

### 2.1 Hook declaration

`hooks/hooks.json` after step 9. The two existing entries stay, and gain `"args": []`
(exec form) so that all hooks have the Claude process as their direct parent (see 2.2).

```json
{
  "hooks": {
    "SessionStart": [
      {"matcher": "", "hooks": [
        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/session_start.sh", "args": []}]}
    ],
    "SessionEnd": [
      {"matcher": "", "hooks": [
        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/session_end.sh", "args": []}]}
    ],
    "UserPromptSubmit": [
      {"matcher": "", "hooks": [
        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/capture.sh", "args": [],
         "async": true, "timeout": 10}]}
    ],
    "PostToolUse": [
      {"matcher": "Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit", "hooks": [
        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/capture.sh", "args": [],
         "async": true, "timeout": 10}]}
    ],
    "PostToolUseFailure": [
      {"matcher": "Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit", "hooks": [
        {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/capture.sh", "args": [],
         "async": true, "timeout": 10}]}
    ]
  }
}
```

Not hooked, on purpose: `PreToolUse` (would sit in the critical path and nothing here needs
to see a call before it runs), `Stop`, `SubagentStart`, `SubagentStop` (the `agent_id` on
tool events is enough), MCP tools (not locating tools for this purpose).

Claude Code does not enforce `timeout` on async hooks, so `engine/capture.py` sets
`signal.alarm(5)` on entry and dies silently if it ever hangs.

### 2.2 The registry gate

`hooks/capture.sh`, complete (bash 3.2 safe: no arrays, no `[[`, no process substitution):

```bash
#!/usr/bin/env bash
# Capture hook for UserPromptSubmit, PostToolUse, PostToolUseFailure.
# Gate first: no state file for this Claude process means the session did not
# start in an enabled repo. Exit before reading stdin or starting python.
[ -e "${CODE_SEARCH_HOME:-$HOME/.code-search}/state/sessions/$PPID.json" ] || exit 0
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHONPATH="${PLUGIN_ROOT}${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m engine.capture
```

How it works:

- `session_start.sh` already resolves the registry in python. When the repo is enabled and
  the hook reaches the point where it injects the protocol, it also writes
  `state/sessions/<claude_pid>.json`, where `<claude_pid>` is the bash wrapper's `$PPID`
  (the same value already exported as `CODE_SEARCH_SESSION_PID`).
- Every later hook in that Claude process sees the same `$PPID` and finds the file.
- A session that did not start in an enabled repo has no file. Its hooks cost one bash
  start and one `stat`: **2.2 ms measured, budget 5 ms, non-blocking** (the hooks are async).
  No python, no stdin read, no git, no log write.

Second stage, in python, authoritative: `engine/capture.py` loads the state file and exits
without logging unless `state.session_id == payload.session_id`. This covers pid reuse and
stale files. It then resolves the event's `cwd` to a repo (2.3) and exits without logging if
that repo is not enabled.

Why `$PPID` and why exec form: the existing watch mechanism already depends on `$PPID` being
the long-lived Claude process. In shell form Claude Code runs `sh -c "<command>"`, and `$PPID`
is the Claude process only because `sh` happens to exec a single simple command. Exec form
removes that dependency. If the installed Claude Code predates `args`, the field is ignored,
shell form applies, and behaviour is what it is today.

Failure mode if `$PPID` is ever not stable across hooks: the gate never opens, nothing is
captured, sessions are unaffected. `code-search insights` detects this (4.6, "capture check").

Known limits, accepted:

- A session started outside an enabled repo that later `cd`s into one is not captured.
- `code-search enable` run inside a session takes effect for capture at the next
  SessionStart (same as the protocol injection today).
- A session started in an enabled repo whose `cwd` moves to a non-enabled repo pays the
  python stage (about 16 ms, async) per tool call and logs nothing.

Budget for enabled repos: **50 ms wall per tool call, non-blocking.** Expected about 20 ms
(16 ms python startup and parse, under 2 ms lock and append). The first event from a new
`cwd` adds two `git rev-parse` calls (about 10 ms), cached in the state file afterwards.

### 2.3 Session state file

Path: `~/.code-search/state/sessions/<claude_pid>.json`. Directory mode 0700, file mode 0600.
Written atomically (temp file plus `os.replace`).

```json
{
  "v": 1,
  "session_id": "string",
  "claude_pid": 12345,
  "started": "2026-12-06T18:00:00.000Z",
  "cwds": {
    "/abs/cwd": {"root": "/abs/repo/root", "repo_id": "16 hex", "family_id": "16 hex"},
    "/abs/other": null
  }
}
```

- `cwds` caches `cwd` to repo resolution. `null` means "not in an enabled repo". An unknown
  `cwd` is resolved with `registry.resolve()` and added. Two async hooks racing on the
  rewrite is benign: the worst case is one repeated resolve.
- `SessionStart` always overwrites the file for its pid (a `/clear` or resume starts a new
  `session_id` in the same process).
- `SessionEnd` removes the file only if its `session_id` matches the hook payload, so a late
  SessionEnd of the previous session cannot delete the new session's file.
- `SessionStart` also deletes any file in the directory whose pid is no longer alive
  (`os.kill(pid, 0)`), so crashed sessions do not accumulate.

This file holds absolute paths. It is transient state, never read by `insights` or `tune`.

### 2.4 Tying a search to a session, prompt and actor

Three layers. Each later layer is a fallback for the one before it. All joins happen at
analysis time.

1. **Join with the Bash tool event (primary).** The capture hook logs every Bash call whose
   command runs `code-search search` as a `tool` event with `bash.kind = "search"` and the
   command text. That event carries `session_id`, `prompt_id`, `agent_id`, `tool_use_id`.
   Analysis matches it to daemon `search` records with the same `repo_id` where:
   - `search.ts` is inside `[tool.ts - duration - 5 s, tool.ts + 1 s]`, with `duration` =
     `duration_ms` or 330 s when absent (the client waits up to 300 s for warm-up), and
   - `norm(search.query)` is a substring of `norm(tool.bash.command)`, where `norm` lowercases,
     deletes the characters `"`, `'`, `\` and collapses whitespace.

   A search record joins at most one tool event (nearest in time wins). A tool event may join
   several search records (`a && b` in one Bash call).
2. **Session id from the environment (hint).** The CLI sends `session_id` taken from the
   first non-empty of `CODE_SEARCH_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_SESSION_ID`,
   else JSON `null` (not the string `"unknown"`). `session_start.sh` appends
   `export CODE_SEARCH_SESSION_ID=<session_id>` to `$CLAUDE_ENV_FILE` when that variable is
   set and `session_id` matches `^[A-Za-z0-9_-]{1,128}$` (the file is run as shell code, so
   the value is validated before it is written). If layer 1 found no tool event and the
   record's `session_id` equals a known session, the search is placed in a task by timestamp
   with `agent_id` unknown.
3. **Unattributed.** Neither worked (a human typing `code-search search` in a terminal, or
   capture broken). The record is kept, counted in the capture check, and excluded from
   episodes and from the tuning benchmark.

### 2.5 Log file, rotation, retention, permissions, concurrency

- One file for all event types: `~/.code-search/logs/search_usage.jsonl` (the existing path).
  One JSON object per line, UTF-8, `\n` terminated.
- Writers: the daemon (search records) and hook processes (everything else), possibly several
  sessions at once. All go through `engine/usagelog.append(event)`:
  1. open `logs/usage.lock` and take `fcntl.flock(LOCK_EX)`;
  2. if the log exists and is larger than `ROTATE_BYTES` (10 MiB): delete `.9`, rename `.8`
     to `.9` down to `.1` to `.2`, rename the log to `search_usage.jsonl.1`;
  3. open the log with `os.open(path, O_WRONLY | O_APPEND | O_CREAT, 0o600)` and write the
     whole line with one `os.write`;
  4. release the lock.
  Any exception is swallowed. Rotation under the lock means two writers cannot both rotate.
- Retention: by size only. The live file plus `KEEP = 9` rotated files, about 100 MiB in
  total. Estimated volume on a heavy day is about 0.5 MiB (500 tool events at 300 bytes, 50
  searches at 6 KiB), so this holds months of dogfooding, which the future rerank needs.
  Nothing is deleted by age. `--days` on the commands only filters what is read.
- Permissions: log files 0600. When `usagelog` creates a log file it also sets `logs/` to
  0700. `state/sessions/` is created 0700.
- `usagelog.read_events(days=None)` yields parsed events from `.9` down to the live file
  (oldest first), skipping lines that fail to parse or whose `v` is not 2. It returns the
  count of skipped lines so reports can state it. The existing v1 lines (no `v`) are skipped.
- Off switch: `~/.code-search/config.json` `{"capture": false}`. Default (file or key absent)
  is `true`. When false, `session_start.sh` writes no state file and no events, and the
  daemon logs no search records. Read once per SessionStart and once per search.
- `code-search disable --purge` does not rewrite the usage log (see open question 6.4).

### 2.6 Capture schema, version 2

Common fields on every event:

| Field | Type | Notes |
|---|---|---|
| `v` | int | Always `2`. Additive fields do not bump it. A breaking change does. |
| `type` | string | `search`, `session_start`, `session_end`, `prompt`, `tool` |
| `ts` | string | UTC ISO 8601 with milliseconds, e.g. `2026-12-06T18:00:00.123Z`. For `search`: when the search finished. For hook events: when the hook process started. |
| `session_id` | string or null | From hook stdin. For `search`: the hint from 2.4, may be null. |
| `repo_id` | string | 16 hex, the worktree id from `repoident.repo_id` |
| `family_id` | string | 16 hex, shared by all worktrees of the repo |

Paths in every event are **repo-relative with forward slashes**. A path outside the repo
root is not stored: the field is `null` and `outside_repo` is `true`.

#### `search` (written by the daemon)

```json
{
  "v": 2, "type": "search", "ts": "...", "session_id": null, "repo_id": "...", "family_id": "...",
  "search_id": "32 hex (uuid4)",
  "status": "ok",
  "query": "daemon idle exit",
  "settings": {
    "n_results": 5, "all_files": false,
    "use_bm25": false, "bm25_active": false, "bm25_weight": 1.0, "rrf_k": 60,
    "n_candidates": 20, "filter": "file_type"
  },
  "index": {"seq": 12, "chunks": 4310, "model": "nomic-ai/CodeRankEmbed"},
  "tool": {"version": "2.0.0", "commit": "001d0eb"},
  "latency_ms": 41,
  "result_count": 4,
  "output_chars": 9120,
  "candidates": [
    {"rank": 1, "returned": true, "block": 2,
     "chunk_id": "engine/daemon.py::7", "path": "engine/daemon.py",
     "start_line": 402, "end_line": 436, "file_type": "prod", "lang": "python",
     "hash": "16 hex",
     "sem_rank": 1, "sem_dist": 0.4123, "bm25_rank": null, "bm25_score": null, "rrf": null}
  ]
}
```

| Field | Type | Definition |
|---|---|---|
| `status` | string | `ok`, `empty`, `index_error`. `warming` responses are not logged (the client polls them every 2 s). For non-`ok` the record has no `candidates`, `result_count` 0. |
| `settings.n_results` | int | Chunks requested |
| `settings.all_files` | bool | `--all` |
| `settings.use_bm25` | bool | BM25 requested (flag or, after step 11, repo setting) |
| `settings.bm25_active` | bool | BM25 corpus was loaded and fused into this result |
| `settings.bm25_weight`, `settings.rrf_k` | float, int | Fusion parameters used. `1.0` and `60` until step 11. |
| `settings.n_candidates` | int | `min(n_results * 4, count)` as computed today |
| `settings.filter` | string | `file_type` (prod and test only), `lang` (legacy index without file_type), `none` |
| `index.seq` | int or null | From `indexes/<repo_id>/index_meta.json` (below). Null for an index built before step 9. |
| `index.chunks` | int | `collection.count()` at search time |
| `index.model` | string | Contents of `model.txt` |
| `tool.version` | string | `version` from `.claude-plugin/plugin.json`, read once at daemon start |
| `tool.commit` | string or null | `git -C <plugin root> rev-parse --short HEAD` at daemon start |
| `latency_ms` | int | Time inside `RepoIndex.search` |
| `result_count` | int | Number of MATCH blocks printed (after `merge_chunks`) |
| `output_chars` | int | Total characters of result text returned (cost proxy for result-count tuning) |
| `candidates` | array | **Every candidate in fused order, not only the returned ones**: all ids in `merged_ids` that passed the file filter, capped at 40. |
| `candidates[].rank` | int | 1-based position in the fused order (equals `sem_rank` when BM25 is inactive) |
| `candidates[].returned` | bool | Among the first `n_results` and therefore shown to Claude |
| `candidates[].block` | int or null | 1-based MATCH number that contains this chunk in the printed output. Null when not returned. |
| `candidates[].chunk_id` | string | `<path>::<idx>` as stored in chroma |
| `candidates[].path`, `start_line`, `end_line`, `file_type`, `lang` | | Chunk metadata. `lang` is the stored `lang` metadata. |
| `candidates[].hash` | string | First 16 hex of the chunk's stored content hash. Identifies the chunk's content version, because `idx` shifts when a file changes. |
| `candidates[].sem_rank`, `sem_dist` | int or null, float or null | Rank and raw distance from the chroma query (collection default space, squared L2 today). Null for a chunk that came only from BM25. |
| `candidates[].bm25_rank`, `bm25_score` | int or null, float or null | Rank within the BM25 top `n_candidates` and raw BM25Okapi score. Null when BM25 is inactive or the chunk is not in that top list. |
| `candidates[].rrf` | float or null | Fused score. Null when BM25 is inactive. |

Important for anyone reading the log: **the printed MATCH order is not relevance order.**
`merge_chunks` sorts by path and start line. Relevance order exists only in `rank`. That is
why `rank` and `block` are both recorded.

Chunk text is not logged. `chunk_id` plus `hash` let a later rerank fetch the text from the
index if the chunk is unchanged.

`index_meta.json`: written by `RepoIndex._index` at the end of every index run, atomically:
`{"seq": <previous seq + 1 if this run upserted or deleted at least one chunk or the file was missing, else unchanged>, "indexed_at": "<ts>"}`.

Engine change needed: `RepoIndex.search(query, n_results=5, all_files=False, use_bm25=False, trace=None)`.
When `trace` is a dict, `_search` fills `trace["candidates"]` (the list above),
`trace["bm25_active"]`, `trace["n_candidates"]`, `trace["filter"]`. The chroma query adds
`"distances"` to `include`. The return value is unchanged. `block` is computed by the daemon:
a returned chunk belongs to the merged result with the same path whose line range contains it.

#### `session_start` and `session_end` (written by the existing session hooks)

```json
{"v": 2, "type": "session_start", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "source": "startup", "model": "string or null", "protocol_version": "8 hex",
 "tool": {"version": "2.0.0", "commit": "001d0eb"}, "platform": "linux"}
{"v": 2, "type": "session_end", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "reason": "prompt_input_exit"}
```

- `protocol_version`: first 8 hex of the SHA-256 of the exact Precision Protocol text the hook
  injects. It changes whenever the wording changes, with no manual version to forget.
  Searches get their protocol version through the session join.
- `source`, `model`, `reason`: copied from stdin when present, else null.
- `platform`: `sys.platform`. No hostname, no username.
- `session_start` is logged only when the hook reaches protocol injection (repo enabled, venv
  ok, watch acknowledged). So every captured session had search available.
- `session_end` runs inside the 1.5 s SessionEnd budget: one append and one unlink.

#### `prompt` (UserPromptSubmit)

```json
{"v": 2, "type": "prompt", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "prompt_id": "uuid or null", "named_file": true, "named_file_kind": "path"}
```

The prompt text is read from stdin into memory, used to compute `named_file`, and dropped.
It is never written to any file, log line, state file, or error message. Algorithm:

1. Take the first 20,000 characters. Extract tokens with `[A-Za-z0-9_@~./\\-]+`. Strip a
   leading `@` and trailing `.`, `,`, `:`, `;`.
2. A token containing `/` is a **path** hit if it is an existing regular file as given
   (absolute), relative to `cwd`, or relative to the repo root.
3. A token with no `/` whose lowercased suffix is a key of `classify.LANG_MAP` is a basename
   candidate. If there is at least one candidate (at most 5 are checked), run
   `git -C <root> ls-files` once (timeout 2 s) and test whether any tracked file has that
   basename. A match is a **basename** hit.
4. `named_file` = any hit. `named_file_kind` = `"path"` if any path hit, else `"basename"`,
   else `null`.

#### `tool` (PostToolUse and PostToolUseFailure)

```json
{"v": 2, "type": "tool", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "prompt_id": "uuid or null", "agent_id": "string or null", "agent_type": "string or null",
 "tool_use_id": "string or null", "tool": "Read", "ok": true, "interrupted": null,
 "duration_ms": 12, "cwd": ".", "path": "engine/daemon.py", "outside_repo": false,
 "read": {"offset": null, "limit": null}}
```

| Field | Type | Definition |
|---|---|---|
| `tool` | string | `tool_name` |
| `ok` | bool | `true` for PostToolUse, `false` for PostToolUseFailure |
| `interrupted` | bool or null | `is_interrupt` on failure events, else null |
| `duration_ms` | int or null | As delivered |
| `cwd` | string or null | Hook `cwd` relative to the repo root (`.` for the root) |
| `path` | string or null | Read, Edit, Write, MultiEdit: `tool_input.file_path`. NotebookEdit: `tool_input.notebook_path`. Grep, Glob: `tool_input.path` when given, else null (meaning `cwd`). Bash: null. |
| `outside_repo` | bool | The tool named a path outside the repo root. `path` is then null. |

Exactly one tool-specific object is present:

| Tool | Object | Fields |
|---|---|---|
| Read | `read` | `offset` int or null, `limit` int or null |
| Grep | `grep` | `pattern` string, `glob` string or null, `output_mode` string or null |
| Glob | `glob` | `pattern` string |
| Edit, Write, MultiEdit, NotebookEdit | `edit` | `start_line` int or null, `end_line` int or null, `lines_source` `"scan"`, `"patch"`, `"whole"` or null, `replace_all` bool, `created` bool or null |
| Bash | `bash` | `kind` `"search"`, `"locate"` or `"other"`, `command` string or null |

Strings are truncated to 1,000 characters.

**Edit line range (the unconfirmed `tool_response` case).** The design does not need
`tool_response`. Lines refer to the file after the edit:

1. `scan` (default): if `replace_all` is false, `new_string` is non-empty and the file is at
   most 2 MiB, read the file, find the first occurrence of `new_string`, and set
   `start_line` = 1 + newlines before it, `end_line` = `start_line` + newlines inside
   `new_string` (minus one if it ends with a newline). `old_string`, `new_string` and the file
   content are used in memory only.
2. `patch` (opportunistic): otherwise, if `tool_response` is a dict with a list
   `structuredPatch` whose items have integer `newStart` and `newLines`, use the smallest
   `newStart` and the largest `newStart + newLines - 1`.
3. Write: `lines_source` `"whole"`, `start_line` 1, `end_line` = line count of
   `tool_input.content`. `created` = (`tool_response.type == "create"`) when `tool_response`
   is a dict with `type`, else null.
4. MultiEdit: if `tool_input.edits` is a list of objects with `new_string`, apply rule 1 to
   each and take the min and max. Otherwise null.
5. Anything else: `start_line`, `end_line`, `lines_source` all null. Analysis then falls back
   to file-level matching (a hit, not a strongest hit).

Because the hook is async, a second edit can land before the scan runs. The range may then be
a few lines off or null. Chunks are tens of lines long, so this is tolerated.

**Bash classification.** Done at capture because it decides whether the command text is kept
(see 2.9). Split the command on `&&`, `||`, `;`, `|`. In each segment drop leading `VAR=value`
words and take the basename of the first word (`w1`) and the next word (`w2`):

- `kind = "search"` if any segment has `w1 == "code-search"` and `w2 == "search"`.
- else `kind = "locate"` if any segment has `w1` in `{grep, egrep, fgrep, rg, ag, ack, find, fd, ls, tree, cat, head, tail, less, wc, awk}`,
  or `w1 == "sed"` without a `-i` flag, or `w1 == "git"` and `w2` in
  `{grep, ls-files, log, show, blame}`.
- else `kind = "other"`.

`command` is stored for `search` and `locate`. For `other` it is `null`: build, test, git
write and any other commands are counted but their text is never stored.

### 2.7 Tasks, actors, episodes

- **Task**: all events of one session that share a `prompt_id`. Fallback when `prompt_id` is
  null: events between one `prompt` event and the next in that session, by `ts`. Events
  before the first `prompt` event of a session form a task of their own.
- **Actor**: `agent_id`, or `"main"` when absent. Subagent tool calls belong to the task of
  the prompt that spawned them (same `prompt_id`, or by time). They are not separate tasks.
- **Locating call**: a `tool` event with `tool` in `{Read, Grep, Glob}`, or Bash with `kind`
  `search` or `locate`.
- **Edit**: a `tool` event with `ok` true, `tool` in `{Edit, Write, MultiEdit, NotebookEdit}`
  and `outside_repo` false. Edits made through Bash (`sed -i`) are not seen (open question 6.5).
- **First edit** of a task: its earliest edit by `ts`, any actor.
- **Locating phase**: the task's events before its first edit, or the whole task if it has
  no edit.
- **Episode**: a task that contains at least one locating call. Tasks with none (pure chat,
  pure Bash `other`) are not episodes and are not counted anywhere.
- **Outcome measure** (the plan's one measure): `calls_to_first_edit` = number of locating
  calls, all actors, in the locating phase. Defined only for episodes with an edit.

### 2.8 Signal definitions and thresholds

All computed in `engine/insights.py` from raw events. Constants live at the top of that file.

```
MISS_WINDOW_S     = 120   # re-search or same-term grep within this many seconds
TERM_MIN_LEN      = 4     # shortest query token that counts as "the same term"
THRASH_MIN_CALLS  = 3     # grep/glob/locate calls with distinct patterns
GOOD_SKIP_MAX     = 2     # locating calls before first edit in a clean skip
TOP_IGNORED_RANK  = 3     # hit rank at or beyond this counts as "top result ignored"
```

**Per search (status `ok`, attributed to a task).** Let `R` = the set of paths of candidates
with `returned` true.

- **Open**: a later event in the same task, any actor, that is a Read with `path` in `R`, or a
  Grep whose `path` is in `R` (the protocol's "grep the exact spot" step). An open or edit of
  path `p` is credited to the **most recent** earlier search in the task whose `R` contains `p`.
- **Hit**: at least one open or edit credited to the search.
  `hit_rank` = the smallest `rank` among returned candidates of any credited path.
- **Strongest hit**: a credited Edit whose `[start_line, end_line]` overlaps the
  `[start_line, end_line]` of a returned candidate with the same path. An edit in a returned
  file with unknown lines, or outside every returned chunk, is a hit, not a strongest hit.
- **Top-result hit**: a hit with `hit_rank == 1`.
- **Miss**: no hit, and at least one of:
  - (a) *re-search*: the same actor's next locating call is another search, within
    `MISS_WINDOW_S`;
  - (b) *same-term grep*: the same actor runs a Grep or Bash `locate` within `MISS_WINDOW_S`
    whose pattern or command contains, case-insensitively, a query token of length at least
    `TERM_MIN_LEN` (tokens from splitting the query on non-alphanumerics and on camelCase
    boundaries);
  - (c) *edited elsewhere*: this is the last search before the task's first edit and the
    edited path is not in `R`.
- **Unopened**: no hit and no miss signal ("results never opened").

Each search has exactly one outcome: `strong_hit`, `hit`, `miss`, `unopened`. A hit followed
by a re-search stays a hit and gets the flag `requeried` (reported, not reclassified).

**Per episode.** Exactly one label, first match wins:

| Order | Label | Rule |
|---|---|---|
| 1 | `retrieval_failure` | Has a search. No search in it is a hit. At least one is a miss. |
| 2 | `over_use` | Has a search and either (i) `named_file` is true on the task's prompt, or (ii) every search is `unopened` and the task has an edit. Sub-reason `named_file` or `unopened`. |
| 3 | `good_use` | Has a search and at least one hit. |
| 4 | `unclear` | Has a search, none of the above (all unopened, no edit: could be a silent miss or an answered question). |
| 5 | `good_skip` | No search, and (`named_file` is true or locating calls in the locating phase are at most `GOOD_SKIP_MAX`). |
| 6 | `under_use` | No search, **thrash**, the task has a first edit at path `F`, and replay confirms: replaying any of the thrash patterns as a query (default settings) returns `F` among the returned chunks. |
| 7 | `unclear` | No search, anything else: thrash without an edit, thrash where replay did not confirm or was unavailable, or many Reads without thrash. |

- **Thrash**: no search in the task, and at least `THRASH_MIN_CALLS` calls in the locating
  phase that are Grep, Glob or Bash `locate`, with at least `THRASH_MIN_CALLS` distinct
  patterns (Grep `pattern`, Glob `pattern`, Bash `command`).
- **Skip**: any episode without a search (labels 5, 6, 7).
- `over_use` is a likelihood, as the plan says. Reports word it as "likely over-use".
- `unclear` episodes are never counted as failures. They go to `--episodes`.

**Rates.**

| Measure | Formula |
|---|---|
| hit rate | searches with outcome `hit` or `strong_hit` / attributed `ok` searches |
| top-result hit rate | searches with `hit_rank == 1` / attributed `ok` searches |
| miss rate | searches with outcome `miss` / attributed `ok` searches |
| skip rate | episodes without a search / all episodes |
| under-use rate | `under_use` episodes / all episodes |
| over-use rate | searches inside `over_use` episodes / attributed `ok` searches |

### 2.9 What is decided at capture time

Everything else is derived at analysis. These five cannot be, and why:

| Decision | Why at capture |
|---|---|
| Registry gate (log or not) | Zero logging for repos that are not enabled |
| `named_file` boolean | The prompt text must not be stored |
| Edit line range | Needs the file as it was right after the edit; edit strings are not stored |
| Bash `kind` and dropping `other` command text | Privacy: arbitrary commands are not stored |
| Paths made repo-relative, outside-repo paths dropped | Privacy and portability across worktrees |

### 2.10 Privacy and locality

Everything is under `~/.code-search` (or `CODE_SEARCH_HOME`). Nothing is sent anywhere.

| Class | Fields |
|---|---|
| **Repo content** (never in default reports) | `query`; `candidates[].chunk_id`, `candidates[].path`; `tool.path`, `tool.cwd`; `grep.pattern`, `grep.glob`; `glob.pattern`; `bash.command` |
| **Derived from content, identifying** (never in default reports) | `repo_id`, `family_id` (hashes of absolute paths); `candidates[].hash`; `session_id`, `prompt_id`, `agent_id`, `tool_use_id`, `search_id` (random ids, harmless but pointless to show) |
| **Content-free** | `v`, `type`, `ts`, `status`, `settings.*`, `index.*`, `tool.version`, `tool.commit`, `latency_ms`, `result_count`, `output_chars`, all ranks, scores and line numbers, `file_type`, `lang`, `returned`, `block`, `tool` name, `ok`, `interrupted`, `duration_ms`, `outside_repo`, `read.*`, `edit.*`, `bash.kind`, `named_file`, `named_file_kind`, `source`, `reason`, `model`, `protocol_version`, `platform`, `agent_type` |

Never captured, anywhere: prompt text; `tool_response` bodies (file contents, command
output, grep results); `tool_input.content`, `old_string`, `new_string`; chunk text; the
transcript or its path; hostname, username; absolute paths (the transient session state file
is the one exception and is never read by reports).

## 3. Machine roles

The hard constraints of the landing plan apply to everything here:

- Both machines capture locally. The capture code is identical and has no notion of which
  machine it runs on. Logs carry no hostname.
- **Nothing in this design moves data off a machine.** No command writes outside
  `~/.code-search`, none has an output-file option, none opens a socket other than the
  daemon's Unix socket. There is no export, sync, telemetry, or "attach to issue" feature,
  and none may be added in steps 9 to 11. The blocked-network test from step 4 covers the
  new commands (step 10 adds them to it).
- The default `insights` report is content-free by contract (4.4). That is defense in depth.
  It is **not** permission to carry a report from the employer's Mac anywhere. Per the plan,
  not even reports travel from the Mac.
- Mac data never drives design. The Mac uses `insights` only to answer "is it working as
  expected here?". Health ranges shipped in the repo are derived from WSL2 dogfood data and
  `eval/` only.
- `tune --apply` writes only to the local registry. Tuned settings are per machine and per
  repo and never flow back into the project.

## 4. Insights, health check, episode review (step 10)

### 4.1 CLI

```
code-search insights [--repo] [--days N] [--json] [--no-replay]
code-search insights --episodes [--repo] [--days N] [--limit N]
```

- Default scope: every enabled repo on the machine, aggregated. `--repo` limits to the family
  of the current directory. No output names a repo either way.
- `--days N`: only events from the last N days. Default 30.
- `--json`: the same report as one JSON object. Same content contract as the text report.
- `--no-replay`: skip replay (4.3).
- Exit code 0 whenever the command ran, including "out of range" and "not enough data".
- Runs under any python3, stdlib only. Never starts the daemon.

### 4.2 Pipeline (`engine/insights.py`)

1. `usagelog.read_events(days)`.
2. Group by `session_id`. Build tasks (2.7). Join searches to tool events (2.4).
3. Compute per-search outcomes and per-episode labels (2.8).
4. Compute measures, findings (4.3), health verdicts (4.5), capture check (4.6).
5. Render: `render_text(report)`, `render_json(report)`, or `render_episodes(episodes)`.

`build_report(events, ranges, replay=None) -> Report` is a pure function, so tests feed it
synthetic events. `Report` holds only numbers, booleans and labels from closed vocabularies
(4.4). Episodes with content are a separate structure that only `render_episodes` receives.

### 4.3 Findings

A finding is printed only when its sample is large enough (`n` shown below). Categories:

- **Query style**: `identifier` if the query has at most 3 whitespace-separated tokens and
  any token matches `[a-z][A-Z]`, contains `_`, `.`, `::` or `(`; else `natural-language`.
- **Resolution file** of a missed search: the path of the task's first edit, when there is
  one. Its `lang` (via `classify.LANG_MAP` on the suffix, else `unknown`) and `file_type`
  (via `classify.classify_file`) are the only things used from it.

| Finding | Computation | Shown when | Likely cause (fixed text) |
|---|---|---|---|
| Miss rate by query style | miss rate for `identifier` and for `natural-language` queries | each style has at least 20 searches | If identifier exceeds natural-language by 15 points or more: "semantic-only retrieval is weak on exact identifiers; BM25 may help" |
| BM25 replay | for missed searches with a resolution file: replay the query with BM25 on; share where the resolution file is now among the returned chunks | at least 10 such searches, replay available | attached to the finding above |
| Where misses concentrate | among misses with a resolution file: share per `lang` and per `file_type`; list categories with share of at least 25% and at least 5 misses, top 3 | at least 10 such misses | `doc` or `generated`: "default search scope excludes these; `--all` includes them". `unknown` or config languages (`yaml`, `toml`, `json`, `ini`, `config`): "config and data files chunk and embed poorly". Otherwise: "retrieval quality for this language" |
| Top result ignored | among hits: share with `hit_rank >= TOP_IGNORED_RANK` | at least 20 hits | "ranking: the right file is returned but not first; input for a future rerank" |
| Under-use | under-use rate; median `calls_to_first_edit` for episodes with a search versus without; share of under-use episodes whose first locating call is among the first 2 tool events of the session | at least 20 episodes | "instructions: the Precision Protocol is not being followed"; if the early share is at least 50%: "mostly at session start: check the session-start injection" |
| Over-use | over-use rate, and the split by sub-reason | at least 20 searches | "instructions: say when not to search" |
| Outcome measure | median `calls_to_first_edit`, all episodes with an edit | at least 10 such episodes | none |

**Replay** (used by the BM25 finding and by the `under_use` rule): `insights` sends
`{"cmd": "replay", ...}` to the daemon (4.7) only if the daemon already answers `ping`. It
never spawns the daemon. A `warming` answer, a missing index, or a repo whose root no longer
exists means "replay unavailable" for that item: the BM25 line is omitted, thrash episodes
stay `unclear`, and the report says `replay: unavailable (daemon not running)` or
`replay: N of M queries replayed`. Replay is capped at 200 queries per run, most recent first.
Replay runs against today's index, not the index at log time.

### 4.4 Default output contract

The default report (text and `--json`) contains **no query text, no file paths, no repo
names, no repo ids, no session ids, no command or pattern text.** Enforced three ways:

1. **By construction.** Renderers take a `Report`, which has no free-text fields. Every
   string in it passes through `_label(value, vocabulary)`, which returns the value if it is
   in the closed vocabulary and `"other"` if not.
2. **Allow-list.** The report may show exactly:
   - integers, percentages, medians, and dates (`YYYY-MM-DD`) of the first and last event;
   - measure names: `hit rate`, `top-result hit rate`, `miss rate`, `skip rate`,
     `under-use`, `over-use`, `calls to first edit`;
   - outcome and episode labels from 2.8;
   - query styles: `identifier`, `natural-language`;
   - file types: `prod`, `test`, `doc`, `generated`;
   - languages: the values of `classify.LANG_MAP`, plus `unknown`;
   - tool names from the hook matcher list, and `code-search`;
   - tool version, protocol version (8 hex), schema version;
   - the fixed template sentences in `engine/insights.py`, including the likely-cause texts.
3. **Test** (`tests/engine/test_insights_contract.py`):
   - *Canary test.* Build a synthetic log in which every content field holds a unique canary
     (`query` "zqcanaryquery", paths under `zqcanarydir/ZqCanaryFile.zqext`, grep pattern
     "zqcanarypattern", command "grep zqcanarycmd", a repo directory named `zqcanaryrepo`,
     and the ids). Run `insights` and `insights --json` through the real CLI entry point.
     Assert that no canary, no `repo_id`, `family_id`, `session_id` or `prompt_id` from the
     log appears in the output, case-insensitively.
   - *Vocabulary test.* Split the text output on anything that is not a letter. Every
     resulting word must be in `insights.ALLOWED_WORDS`, a frozenset built from the template
     sentences and the vocabularies above. A new template sentence extends the set through
     the same constant, so the test fails on any string that did not come from a template.
   - The same two tests run on a report where replay returned results.

Target shape of the text report:

```
code-search insights: 2026-12-06 to 2026-12-20, 14 sessions, 212 searches, 96 episodes

Health check (expected ranges are provisional)
Working as expected: 3 of 4 measures in range
  hit rate               71%   expected at least 40%   ok
  top-result hit rate    33%   expected at least 15%   ok
  miss rate              44%   expected at most 40%    OUT OF RANGE (high)
    misses concentrate in: identifier queries, yaml files
  skip rate              35%   expected at most 60%    ok

Findings
Identifier queries: 41% miss rate (n=58)
  vs natural-language queries: 12% (n=154)
  replay with BM25 on: 15 of 24 missed targets returned
  likely cause: semantic-only retrieval is weak on exact identifiers; BM25 may help
Misses concentrate in: yaml (31%), toml (26%)
  likely cause: config and data files chunk and embed poorly
Top result ignored, rank 3 or lower opened instead: 28% of hits (n=150)
  likely cause: ranking: the right file is returned but not first; input for a future rerank
Under-use: 22% of episodes (n=96). Median 6 calls to first edit, vs 2 when search was used.
  60% start in the first 2 calls of a session.
  likely cause: instructions: the Precision Protocol is not being followed
Likely over-use: 9% of searches. 7% prompt named a file, 2% results never opened.
  likely cause: instructions: say when not to search

Capture check: ok (212 searches, 204 attributed to a session, 3,410 tool events, 0 unreadable lines)
replay: 24 of 24 queries replayed
Unclear episodes: 11. Review locally with: code-search insights --episodes
```

`--json` keys: `window {first, last, days}`, `counts {sessions, searches, searches_attributed, episodes, tool_events, skipped_lines}`,
`health {provisional, in_range, judged, measures: [{name, value, n, min, max, verdict, concentrates: [label]}]}`,
`findings: [{id, values: {...numbers and labels...}, likely_cause_id}]`,
`capture_check {status, reason_id}`, `replay {available, replayed, requested}`,
`versions {schema, tool, protocols: [8 hex]}`.

### 4.5 Health check

Expected ranges live in the repo as plain numbers in `engine/health_ranges.json`:

```json
{
  "release": "2.0.0",
  "provisional": true,
  "source": "placeholder; see docs/superpowers/specs/2026-12-06-usage-learning-design.md 4.5",
  "min_samples": {"searches": 30, "episodes": 30},
  "measures": {
    "hit_rate":            {"min": 0.40, "max": null},
    "top_result_hit_rate": {"min": 0.15, "max": null},
    "miss_rate":           {"min": null, "max": 0.40},
    "skip_rate":           {"min": null, "max": 0.60}
  }
}
```

**Seeding from `eval/` for v2.0.0.** State of `eval/` today: the unit eval is marked BROKEN
(it shells out to the deleted `search_code.py`), no results are committed, and its scoring
reads MATCH order, which is path order, not relevance order. So step 10 does this:

1. Repair `eval/unit.py` `run_unit_eval` to get ranked results from the daemon `replay`
   command (4.7) through `engine.client.request`, with `cwd`/`--repo-path` as the repo. Ranked
   file list = candidate paths in `rank` order, de-duplicated. Remove the BROKEN comments it
   fixes. Scoring functions are unchanged.
2. Run it on `eval/benchmarks/cpython.json` (16 entries, all with expected files) against the
   cpython sandbox, top 5. Record `E_hit` = `hit_rate` and `E_top1` = share of entries with
   reciprocal rank 1.
3. Write the ranges: `hit_rate.min = round(E_hit - 0.20, 2)`,
   `top_result_hit_rate.min = round(E_top1 - 0.20, 2)`,
   `miss_rate.max = round(1 - E_hit + 0.20, 2)`. Clamp to `[0.05, 0.95]`. The 0.20 slack
   reflects that 16 queries give a wide error bar and that behavioural hit rate (Claude
   opened a returned file) is not the same thing as benchmark hit rate.
4. `skip_rate.max` stays `0.60`. `eval/` has no behavioural data, so this one is a stated
   guess, not seeded. `source` says so: `"eval/benchmarks/cpython.json unit eval, top 5, <date>, <commit>; skip_rate is not seeded"`.
5. `provisional` stays `true` for v2.0.0. A later release replaces the numbers from WSL2
   dogfood data and sets it to `false`.

If the eval cannot be run before release, ship the placeholder numbers above unchanged. They
are deliberately loose. The report always prints "(expected ranges are provisional)" while
the flag is true.

**Verdicts.** For each measure: `not enough data (n of min)` if its denominator (attributed
`ok` searches for the first three, episodes for skip rate) is below `min_samples`; else `ok`
or `OUT OF RANGE (low)` / `OUT OF RANGE (high)`. The summary line counts only judged measures:
`Working as expected: X of Y measures in range`. With none judged:
`Not enough data yet: N searches logged, 30 needed`. Under an out-of-range miss rate, the
"misses concentrate in" line from 4.3 is repeated when available.

A test asserts that `health_ranges.json` parses, has the four measures, every bound is a
number in `[0, 1]` or null, and each measure has at least one bound.

### 4.6 Capture check

Printed in every report so a broken gate is visible:

| Status | Condition | Text |
|---|---|---|
| `ok` | otherwise | counts as in the example |
| `no data` | no v2 events in the window | "no usage recorded yet" |
| `hooks not delivering` | at least 5 `ok` searches and zero `tool` events in the window | "searches are logged but no hook events arrived: capture hooks are not running" |
| `searches unattributed` | at least 10 `ok` searches and under 50% attributed | "most searches could not be tied to a session" |

### 4.7 Daemon `replay` command

`{"cmd": "replay", "repo": "<abs path>", "query": "...", "n_results": 5, "all_files": false, "use_bm25": false}`

- Same resolution and warm-up checks as `cmd_search`, but it never registers a worktree,
  never queues an index, and **never writes to the usage log**.
- Response: `{"ok": true, "candidates": [{"rank", "path", "start_line", "end_line", "returned", "file_type", "lang"}]}`,
  no chunk text. Or `{"ok": false, "status": "warming" | "empty" | "index_error"}`.
- `use_bm25: true` when no `bm25_corpus.json` exists: the daemon builds a BM25 index in
  memory from the collection's stored documents, cached on the `RepoIndex` until
  `invalidate_caches()`. Nothing is written to disk.

### 4.8 Episode review

`code-search insights --episodes` prints episodes labelled `retrieval_failure`, `under_use`,
`over_use` and `unclear`, most recent first, `--limit` default 20. The first and last lines
of the output are exactly:

```
LOCAL ONLY: this output contains queries and file paths from this machine. Do not copy it off this machine.
```

Format, one block per episode:

```
episode 3 of 11: unclear   2026-12-19 14:02   repo: <main_path from registry>   session <first 8 of id>
  prompt: named_file=false
  14:02:07  main      Grep   pattern="idle_since"  path=engine/
  14:02:15  main      search "daemon idle exit timer"  bm25=off n=5  outcome=unopened
              1  engine/daemon.py:402-436 [prod]  dist=0.41   returned
              2  engine/watcher.py:88-131 [prod]  dist=0.47   returned
              ...
  14:02:31  agent:ab12 Read   engine/client.py
  14:03:02  main      Edit   engine/client.py:55-61   (first edit)
  why this label: searched, results never opened, no miss signal, task has an edit elsewhere
```

It shows only what the log holds: no prompt text and no file contents exist to show. It has
no `--json` and no file output. It is not covered by the default output contract and a test
asserts the LOCAL ONLY line is present first and last.

## 5. Replay tuning (step 11)

### 5.1 What can be tuned today, honestly

| Setting | In today's code | Replayable without re-indexing | In v2.0.0 `tune` |
|---|---|---|---|
| BM25 on or off | Query-time flag. Note: today the registry `bm25` flag only controls whether the corpus is built at index time. A search uses BM25 only if the caller passes `--bm25`. | Yes. With no corpus on disk, replay builds one in memory (4.7). | **Yes** |
| Fusion weights | `_rrf_merge(k=60)`, unweighted, hard-coded | Yes, after a small engine change: `_rrf_merge(semantic_ids, bm25_ids, k=60, bm25_weight=1.0)` multiplies the BM25 term by `bm25_weight` | **Yes**: `bm25_weight` in `{0.5, 1.0, 2.0}`. `k` stays 60. |
| Result count | Query-time (`--top`, default 5). Also sets the candidate pool (`4 * n`). | Yes | **Yes**: `n_results` in `{3, 5, 8, 10}` |
| Chunk merging | `merge_chunks` runs after ranking and changes only how returned chunks are printed | Merging on or off does not change which chunks or files are returned, so the metric cannot see it | **No.** Nothing to tune for retrieval. |
| Chunk size, overlap, chunker | Index-time | **No.** Needs re-chunking and re-embedding into a side index. | **No.** Not in this release. |

So v2.0.0 replays: BM25 on or off, BM25 fusion weight, result count. The plan's "chunk
merging" is reported as not tunable with the reason above.

### 5.2 The per-machine benchmark

Built from the log for the current repo family (`--days` default 90):

1. Take every attributed `ok` search whose task is in this family.
2. Targets `T`: if the task has a first edit and the search precedes it, `T` = {first-edit
   path}. Otherwise `T` = the paths credited to the search as opens (its hit files). Searches
   with empty `T` are dropped.
3. Drop the search if no path in `T` exists in the working tree now. Report how many.
4. De-duplicate on (`norm(query)`, `all_files`, `T`).

Each remaining item is `(query, all_files, T)`. Known bias, stated in the output: targets
that came from hits were found with the current settings, so the benchmark favours the
incumbent. Only the "edited elsewhere" items can favour a challenger. This makes `tune`
conservative, which is the right direction.

### 5.3 Replay and scoring

- Every configuration, **including the current one**, is replayed against today's index
  through the daemon `replay` command (extended in step 11 with `bm25_weight`). Logged ranks
  are not used, so index drift affects all configurations equally.
- Per item: `rr` = `1 / rank` of the first returned candidate whose path is in `T`, else 0.
  `hit` = `rr > 0`.
- Per configuration: `MRR` = mean `rr`, `hit@n` = mean `hit`, `top1` = share with `rr == 1`.

### 5.4 Choosing a winner

Constants in `engine/tune.py`: `MIN_QUERIES = 50`, `MIN_SESSIONS = 10`,
`MIN_QUERIES_FOR_N = 100`, `MIN_MRR_GAIN = 0.03`, `BOOTSTRAP_N = 1000`, `N_TOLERANCE = 0.02`.

1. **Minimum data.** Fewer than `MIN_QUERIES` items or fewer than `MIN_SESSIONS` distinct
   sessions: print `not enough data: N of 50 queries, S of 10 sessions`, exit 0. `--apply`
   then writes nothing.
2. **Stage 1, ranking.** With `n_results` at its current value, replay four configurations:
   BM25 off; BM25 on with weight 0.5, 1.0, 2.0. A challenger beats the incumbent only if all
   three hold:
   - `MRR_challenger - MRR_incumbent >= MIN_MRR_GAIN`;
   - paired bootstrap over items (`BOOTSTRAP_N` resamples, `random.Random(0)`): the 2.5th
     percentile of the MRR difference is above 0;
   - `hit@n` is not lower than the incumbent's.

   Among challengers that pass, the largest MRR gain wins. Ties go to BM25 off, then to
   weight 1.0. If none passes, the incumbent stays.
3. **Stage 2, result count.** Only with at least `MIN_QUERIES_FOR_N` items. With the stage 1
   winner, replay `n_results` in `{3, 5, 8, 10}`. Pick the smallest `n` whose `hit@n` is at
   least `hit@10 - N_TOLERANCE`. Otherwise keep the current value.

### 5.5 CLI and what `--apply` writes

```
code-search tune [--apply] [--days N] [--json]
```

Runs for the family of the current directory. It needs the daemon and a warm model, and
waits for warm-up like `search` does. Without `--apply` it changes nothing: no registry
write, no index write, no usage-log write.

```
code-search tune: 84 queries from 19 sessions (6 dropped: target no longer exists)
note: this benchmark is built from past results and favours the current settings

  setting                    MRR    hit@5   top1
  bm25 off (current)         0.52   0.71    0.40
  bm25 on, weight 0.5        0.55   0.74    0.42
  bm25 on, weight 1.0        0.61   0.79    0.49   <- winner (+0.09 MRR, 95% CI +0.03 to +0.15)
  bm25 on, weight 2.0        0.58   0.77    0.46
  result count: not evaluated (84 of 100 queries needed)
  chunk merging, chunk size: not tunable by replay in this release

Nothing changed. To adopt: code-search tune --apply
```

`tune` output contains numbers and setting names only: no queries, no paths. The contract
test from 4.4 (canary test) also runs against `tune`.

`--apply` writes the winner into the family's entry in `~/.code-search/registry.json`,
through a new `registry.set_search_settings(root, bm25, bm25_weight, n_results, tuned)`
under the existing registry lock:

```json
"<family_id>": {
  "main_path": "...", "enabled_at": "...", "worktrees": {...},
  "bm25": true,
  "search": {
    "bm25_weight": 1.0,
    "n_results": 5,
    "tuned": {"at": "2026-12-20T10:00:00Z", "queries": 84, "mrr_before": 0.52, "mrr_after": 0.61}
  }
}
```

Then, if BM25 was turned on, it queues a reindex so the corpus file is built (the existing
bootstrap path fills it from the index without re-embedding). If there is no winner,
`--apply` prints `no change: current settings stay` and writes nothing.

Engine changes that make the stored settings take effect (all in step 11):

- `Resolved` gains `bm25_weight: float = 1.0` and `n_results: int | None = None`.
- `cmd_search` computes effective settings: `use_bm25 = req.use_bm25 or r.bm25`;
  `n_results = req.n_results if given else (r.n_results or 5)`; `bm25_weight = r.bm25_weight`.
  The CLI `--top` default becomes `None` so "not given" is distinguishable.
- Side effect, intended: a repo enabled with `--bm25` now actually searches with BM25 by
  default. Today it builds the corpus and then ignores it unless every search passes `--bm25`.
- To undo a tuning: edit or remove the `search` key and set `bm25` in `registry.json`, or run
  `tune --apply` again later. No `--reset` flag in this release.

## 6. Open questions and risks

Each has a recommended default. Implementers proceed with the default.

| # | Question or risk | Recommended default |
|---|---|---|
| 6.1 | `$PPID` may not be the Claude process on some Claude Code version or platform (shell form without exec, a wrapper process). | Use exec form (`"args": []`). Keep the gate as designed. The capture check reports `hooks not delivering`. Fallback if it bites: change the gate to "directory `state/sessions/` is not empty" and key state files by `session_id`; costs python startup per tool call in non-enabled sessions while any enabled session is alive. |
| 6.2 | `prompt_id` is documented as a common field but appears in no per-event example. | Use it when present. Tasks fall back to time order between `prompt` events (2.7). |
| 6.3 | `tool_response` shapes for Edit and others are unconfirmed. | Not required anywhere. Edit lines come from scanning the file (2.6). |
| 6.4 | `disable --purge` leaves that repo's usage events in the log. | Leave them in v2.0.0 and document it in the README: deleting `~/.code-search/logs/search_usage.jsonl*` is always safe. A per-repo forget command can come later if wanted. |
| 6.5 | Edits made through Bash (`sed -i`, scripts, formatters) are invisible, so some tasks look like they have no first edit. | Accept. `bashEditDiff` exists on Bash `tool_response` but its item shape is unconfirmed. Do not parse it in v2.0.0. |
| 6.6 | macOS system `python3` may be 3.9. `engine/registry.py` uses `str \| None` in a dataclass, which fails at import there. This already affects `session_start.sh`. | `engine/capture.py` and `engine/usagelog.py` use the same interpreter and imports as the session hooks and share whatever fix step 5 (macOS CI) lands. New modules start with `from __future__ import annotations`. |
| 6.7 | Hit rate is inflated when Claude opens a returned file that turns out to be wrong. | Record the `requeried` flag on such hits and show its share in `--json`. Do not reclassify in v2.0.0. |
| 6.8 | `over_use` by `named_file` over-counts prompts that name one file but need another. | Report it as "likely over-use", split by sub-reason. Never include it in the health verdicts. |
| 6.9 | A repo's own `CLAUDE.md` may carry Precision Protocol text that differs from the injected one (this repo does). `protocol_version` only covers the injected text. | Accept. Note it in the summary for the user. |
| 6.10 | Health ranges for v2.0.0 rest on 16 benchmark queries, or on placeholders. | Marked provisional in the file and in every report. Replace from WSL2 dogfood data in the next release. |
| 6.11 | The tuning benchmark favours the incumbent (5.2). | Keep. State it in the output. Conservative is correct for a command that changes settings. |
| 6.12 | Async hooks can log events slightly out of order, and in `-p` mode the last events can be lost. | Order by `ts`. Windows are 120 s wide, so millisecond disorder does not matter. Accept headless loss. |
| 6.13 | One Bash call that greps for a secret puts that string in the log (`bash.command`, `grep.pattern`). | Same exposure as shell history. Files are 0600 under a 0700 directory, never leave the machine, and are classed as repo content. |
| 6.14 | Log volume could exceed the estimate on very long sessions. | Capped by rotation at about 100 MiB regardless. |
| 6.15 | `CLAUDE_CODE_SESSION_ID` is undocumented and may be a child id inside subagents. | It is only a hint. The Bash tool-event join is primary (2.4). |

## 7. Implementation plan

Ordered so that step 9 ships alone and is useful alone (it produces the data). Step 10
depends on 9. Step 11 depends on 10 (it reuses the episode model and `replay`).

### Step 9: capture

| File | Change |
|---|---|
| `engine/paths.py` | Add `sessions_dir()`, `usage_log_path()`, `usage_lock_path()`. |
| `engine/usagelog.py` (new, stdlib) | `SCHEMA_VERSION = 2`, `ROTATE_BYTES`, `KEEP`, `now_ts()`, `append(event)`, `read_events(days=None)`, `capture_enabled()` (reads `config.json`). Section 2.5. |
| `engine/capture.py` (new, stdlib) | `main()` for `python3 -m engine.capture` (UserPromptSubmit, PostToolUse, PostToolUseFailure); `session_started(payload, claude_pid, protocol_text)`; `session_ended(payload, claude_pid)`; helpers `classify_bash(command)`, `named_file(prompt, cwd, root)`, `edit_lines(tool_name, tool_input, tool_response)`, `rel_path(path, root)`. Sections 2.2 to 2.6. |
| `hooks/capture.sh` (new, executable) | Exactly as in 2.2. |
| `hooks/hooks.json` | As in 2.1. |
| `hooks/session_start.sh` | After the watch succeeds and before printing the protocol: `capture.session_started(...)` inside `try/except Exception: pass`. That function writes the state file, appends the `CLAUDE_ENV_FILE` export, logs `session_start`, removes dead state files. |
| `hooks/session_end.sh` | Before the unwatch: `capture.session_ended(...)` inside `try/except`. Runs even when the repo is not `registered`, keyed on the state file. |
| `engine/repo_index.py` | `search(..., trace=None)` and `_search` filling `trace` (2.6); add `"distances"` to the query `include`; `_index` writes `index_meta.json`. |
| `engine/daemon.py` | `cmd_search` passes a `trace` dict; `_log_search` replaced by building the v2 `search` record and calling `usagelog.append`; logs `empty` and `index_error` outcomes; reads tool version and commit once in `Daemon.__init__`. Remove the now unused `LOG_ROTATE_BYTES`. |
| `engine/cli.py` | `cmd_search` sends the session id hint from 2.4 (`None` when unset). |
| `engine/client.py` | `search(..., session_id=None)`. |
| `README.md` | Short "What is recorded" section: the three field classes, the log path, the off switch, how to delete. |

Tests (all in `tests/engine/`, stdlib plus the existing fixtures):

- `test_usagelog.py`: append writes one line with mode 0600; rotation at the threshold keeps
  at most `KEEP` files and loses no line; 8 processes appending 200 lines each produce 1,600
  parseable lines; `read_events` skips v1 and corrupt lines and reports the count; `capture: false` disables.
- `test_capture.py`: for each tool, a stdin fixture produces the exact event of 2.6; paths
  are repo-relative; outside-repo path is null with the flag; Bash `other` stores no command;
  `classify_bash` table (search, locate, other, `sed -i`, env prefixes, pipes);
  `named_file` cases (path, basename, none, `@file` mention); **the prompt text appears
  nowhere under `CODE_SEARCH_HOME` after a UserPromptSubmit run** (grep the whole tree for a
  canary); edit line scan (single edit, deletion gives null, `replace_all` gives null or
  patch, Write gives whole); a `tool_response` that is a string, a dict without known keys,
  or missing never raises; session id mismatch with the state file logs nothing; a `cwd` in
  a non-enabled repo logs nothing; PostToolUseFailure gives `ok: false`.
- `test_hooks.sh` additions: (1) gate miss: with no state file, `capture.sh` exits 0, prints
  nothing, creates no file, and does not start python (a fake `python3` first on `PATH`
  writes a sentinel; assert it is absent); (2) 50 gate-miss calls finish in under 1 s;
  (3) after `session_start.sh` in an enabled repo the state file `<pid>.json` exists with the
  right `session_id` and a `session_start` event is logged; (4) `capture.sh` with a Read
  fixture then appends a `tool` event; (5) `session_end.sh` removes the state file and logs
  `session_end`; a `session_end` with a different `session_id` does not remove it;
  (6) `CLAUDE_ENV_FILE` receives the export line, and an invalid `session_id` writes nothing
  to it; (7) `bash -n hooks/capture.sh` and a grep that it contains no `[[` or arrays.
- `test_repo_index.py` additions: `trace` candidates are in fused order with ranks 1..n,
  `returned` matches `n_results`, `sem_dist` is non-decreasing over `sem_rank`; with BM25 the
  BM25 fields are set; the return value is unchanged with and without `trace`;
  `index_meta.json` `seq` increments only when chunks changed.
- `test_daemon.py` additions: a search writes one v2 `search` record with settings, index,
  tool, candidates and `block` values consistent with the printed results; `session_id`
  null is stored as null; `capture: false` writes nothing.

### Step 10: insights, health check, episode review

| File | Change |
|---|---|
| `engine/insights.py` (new, stdlib) | Constants of 2.8; `build_tasks`, `join_searches`, `search_outcomes`, `label_episodes`, `build_report(events, ranges, replay=None)`, `render_text`, `render_json`, `render_episodes`, `ALLOWED_WORDS`, `_label`. |
| `engine/health_ranges.json` (new) | As in 4.5, seeded by the procedure there. |
| `engine/daemon.py` | `cmd_replay` (4.7). |
| `engine/repo_index.py` | In-memory BM25 from the collection when no corpus file exists, used only by replay. |
| `engine/cli.py` | `insights` subcommand with the flags of 4.1. |
| `eval/unit.py` | Repair `run_unit_eval` to use `replay` (4.5 step 1). |
| `commands/code-search.md` | Add `insights` to the argument hint. |
| `README.md` | "Is it working?" section: `insights`, the health check, `--episodes` and its local-only rule. |

Build order inside the step, so the cut line works: (a) episode model, measures, health
check, capture check; (b) findings and replay; (c) `--episodes` last.

Tests:

- `test_insights.py`: synthetic event streams, one per rule: hit with rank; strongest hit by
  line overlap; file-level edit is a hit only; top-result hit; miss by re-search, by
  same-term grep, by edited elsewhere; unopened; credit goes to the most recent search
  returning the path; subagent open credits the main-thread search; each of the seven
  episode labels; thrash needs 3 distinct patterns; `prompt_id` grouping and the time
  fallback give the same tasks; join by Bash event (time window, quote normalisation, two
  searches in one command, nearest wins); env-hint fallback; unattributed excluded; measures
  match hand-computed values; findings appear only at their sample thresholds; replay
  unavailable leaves thrash episodes `unclear`.
- `test_insights_contract.py`: the canary test and the vocabulary test of 4.4, text and
  `--json`, with and without replay.
- `test_health.py`: range file shape test (4.5); verdicts for in range, low, high, not enough
  data; summary line counts only judged measures; provisional note printed.
- `test_episodes.py`: LOCAL ONLY line first and last; only failed and unclear labels shown;
  `--limit` respected.
- `test_daemon.py` additions: `replay` returns ranked candidates without text, writes nothing
  to the usage log, never registers or queues; BM25 replay without a corpus file writes no
  file in the index dir.
- Add `insights` to the step 4 blocked-network test.
- `tests/eval/test_unit.py`: update for the repaired `run_unit_eval` (daemon call mocked).

### Step 11: replay tuning

| File | Change |
|---|---|
| `engine/tune.py` (new, stdlib) | Constants of 5.4; `build_benchmark(events, family_id, root)`, `score(config, items, replay)`, `choose(results)`, `bootstrap_ci`, `render`. |
| `engine/repo_index.py` | `_rrf_merge(..., bm25_weight=1.0)`; `search(..., bm25_weight=1.0)` passed through. |
| `engine/registry.py` | `Resolved.bm25_weight`, `Resolved.n_results`; `set_search_settings(...)`; `resolve` reads `fam["search"]`. |
| `engine/daemon.py` | Effective settings in `cmd_search` (5.5); `cmd_replay` accepts `bm25_weight`; the `search` record logs the effective values. |
| `engine/cli.py` | `tune` subcommand; `--top` default `None`. |
| `commands/code-search.md`, `README.md` | Document `tune`. |

Tests:

- `test_tune.py`: benchmark targets (first edit wins over opens; dropped when the target is
  gone; de-duplication); scoring against a fake replay; below minimum data prints the
  message and `--apply` writes nothing; a challenger with a large consistent gain wins; a
  challenger with a gain under 0.03, or a bootstrap interval crossing 0, or a lower hit rate
  does not; tie-breaks; result count evaluated only with 100 items; **without `--apply` the
  registry file bytes, the index dir listing and the usage log are unchanged**; `--apply`
  writes exactly the keys of 5.5 for the family and nothing for other families; canary test
  on the output.
- `test_registry.py` additions: `set_search_settings` round trip; `resolve` defaults when
  `search` is absent.
- `test_repo_index.py` additions: `bm25_weight` 1.0 reproduces today's order; a large weight
  moves a BM25-only chunk up.
- `test_daemon.py` additions: effective settings precedence (flag, registry, default).

### Cut line

From the plan: if time runs short, cut from the end.

1. First cut: **step 11** (`tune`) entirely. Nothing else depends on it. The BM25 replay
   line in `insights` still works because `cmd_replay` lives in step 10.
2. Second cut: **`insights --episodes`** (4.8), the last sub-step of step 10.
3. Never cut: capture (step 9) and the health check (step 10 a). If step 10 (b) must also
   go, findings and replay are dropped, `under_use` cannot be confirmed, and thrash episodes
   are reported as `unclear`.
