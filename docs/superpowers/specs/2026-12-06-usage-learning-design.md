# Usage Learning Design (v2 landing plan, steps 9 to 11)

**Date:** 2026-12-06
**Status:** Revised after adversarial review (review findings C1 to C4, I1 to I14, M1 to M10
applied). Implements step 8 of `docs/v2-landing-plan.md`.
**Scope:** capture (step 9), insights with health check and episode review (step 10),
replay tuning (step 11). Rerank is not designed here. Only its data needs are.

Supersedes section A ("Search usage tracking") of
`docs/superpowers/specs/2026-07-07-central-install-design.md` and the hook design of
`docs/superpowers/specs/2026-04-30-search-usage-tracking-design.md`. The phase model
(observe, warn, block) from those documents is dropped: this design observes only. No hook
ever warns, blocks, or adds context because of what it observed.

## 0. Ground truth and prerequisites

### 0.1 Verified hook facts

Source: a live probe on Claude Code 2.1.337 (WSL2, `/bin/sh` is dash, headless
`claude -p --plugin-dir`), recorded in the review of this spec, plus the official hooks
reference fetched 2026-12-06. Where the two differ, the probe wins.

| Fact | Used for |
|---|---|
| **Exec form** (`"command"` plus `"args"`): the hook's `$PPID` is the `claude` process, the same pid for SessionStart, UserPromptSubmit, PostToolUse, PostToolUseFailure, SessionEnd, async hooks and tool calls made inside subagents. `${CLAUDE_PLUGIN_ROOT}` expands in exec form. | The gate (2.2) |
| **Shell form** (`"command"` only): the hook runs under `sh -c`. Under dash `$PPID` is a transient `sh`, a different pid on every call. | Why exec form is mandatory |
| Stdin keys. SessionStart: `cwd`, `hook_event_name`, `session_id`, `source`, `transcript_path`. UserPromptSubmit: adds `prompt`, `prompt_id`, `permission_mode`. PostToolUse: adds `tool_name`, `tool_input`, `tool_response`, `tool_use_id`, `duration_ms`, `prompt_id`, `effort`. PostToolUseFailure: `error`, `is_interrupt`, `duration_ms`, no `tool_response`. SessionEnd: `reason`, `prompt_id`. | Schema (2.6) |
| `PostToolUse` fires only on success. A Bash call that exits 2 fires `PostToolUseFailure`. `code-search search` exits 2 on "No results found". | Both events are hooked |
| Subagent tool calls carry the parent's `prompt_id` plus `agent_id` and `agent_type`. Main-thread calls have neither. | Actors (2.7) |
| A background subagent's result arrives as a **synthetic UserPromptSubmit** whose `prompt` starts with `<agent-message from="...">` and which has a **new** `prompt_id`. Later main-thread tool calls carry the new id. SessionEnd's `prompt_id` may match no prompt event. | Task boundaries (2.7) |
| `--continue` gives SessionStart `source` = `resume` with the **same** `session_id` in a **new** claude pid. One `session_id` can have several SessionStart and SessionEnd events. | State file (2.3), session counts |
| Edit `tool_response` keys: `filePath`, `oldString`, `newString`, `originalFile`, `replaceAll`, `structuredPatch`, `userModified`. Write: `content`, `filePath`, `originalFile`, `structuredPatch`, `type`, `userModified`. `structuredPatch` is a list of hunks `{oldStart, oldLines, newStart, newLines, lines}`; `lines` entries are prefixed with a space (context), `-` or `+`; hunk bounds include context lines. | Edit line range (2.6) |
| Bash `tool_input`: `command`, `description`. `tool_response`: `stdout`, `stderr`, `interrupted`, `isImage`, `noOutputExpected`. | Bash events |
| Hook `cwd` stays the project directory after a Bash `cd`. | Repo resolution (2.3) |
| `CLAUDE_ENV_FILE` is set for SessionStart hooks only. `CLAUDE_CODE_SESSION_ID` is set in hook processes and in the Bash tool environment (undocumented). `CLAUDE_SESSION_ID` is never set. | Session hint (2.4) |
| Async hooks receive the same stdin JSON and never block. Sync and async hooks for one event start within 10 ms of each other. In `-p` mode async hooks still running at teardown are killed. | All capture hooks are async |

Not observed, so never required: `model` on SessionStart, `tool_response` shapes for Read,
Grep, Glob, MultiEdit, NotebookEdit, behaviour on `/clear` and compaction, anything on macOS.

Measured on WSL2 (bash 5.2, python 3.14): a bash script that does one `[ -e file ]` test and
exits costs 2.2 ms wall. `python3` startup plus `import json, os, fcntl` plus parsing a
**small** stdin payload costs 16 ms. Edit, Write and Read payloads carry whole file contents
(`originalFile`, `content`), so parse time grows with file size (roughly 10 to 20 ms per MiB).

### 0.2 Prerequisites (land before step 9, outside this spec)

Step 9 relies on both. They are being fixed in product code in PR #49's review round.

1. **Exec form is mandatory for every hook.** Every entry in `hooks/hooks.json`, including
   the existing SessionStart and SessionEnd entries, has `"args": []`. With shell form the
   gate never opens, and today's session watch is registered under a pid that dies at once
   (the daemon prunes it within 60 s). Minimum Claude Code version for capture: **2.1.337**,
   the version the probe verified. Older versions are unsupported until someone tests one.
2. **Stdlib-side code imports on Python 3.9.** Hooks and the CLI run under whatever
   `python3` is on `PATH`, which is 3.9 on a stock Mac. Every stdlib-side module starts with
   `from __future__ import annotations` and avoids syntax newer than 3.9. CI has an import
   check under Python 3.9. Steps 9 to 11 add their new stdlib modules (`engine/usagelog.py`,
   `engine/capture.py`, `engine/insights.py`, `engine/tune.py`) to that check.

## 1. Overview

```
Claude Code session
  SessionStart hook (sync, exists)     adds the session to state/sessions/<claude_pid>.json, logs session_start
  UserPromptSubmit hook (async)        logs prompt {synthetic, named_file}     prompt text never stored
  PostToolUse / PostToolUseFailure     logs tool {tool, target, ok}            (async)
     Bash|Read|Grep|Glob|Edit|Write|MultiEdit|NotebookEdit
  SessionEnd hook (sync, exists)       logs session_end, removes the session from the state file

code-search search  ->  daemon cmd_search  ->  logs search {query, settings, every candidate}

All five event types append to one file: ~/.code-search/logs/search_usage.jsonl

code-search insights             reads the log, builds episodes, prints content-free findings + health check
code-search insights --episodes  prints failed and unclear episodes in full, local only
code-search tune [--apply]       replays logged queries against other settings
```

Design rules:

1. **Raw events at capture, classification at analysis.** Hit, miss, skip, thrash, over-use
   and unclear are computed by `engine/insights.py` from raw events. Changing a definition
   never loses data. The capture-time decisions are listed in 2.9.
2. **Nothing leaves the machine.** No command in this design opens a network connection,
   writes outside `~/.code-search`, or has an export, upload, sync, or "share" option.
3. **Stdlib only** for hooks, `engine/capture.py`, `engine/usagelog.py`, `engine/insights.py`,
   `engine/tune.py` and the CLI. Heavy work (replay) happens in the daemon.
4. **Capture failures are silent.** Every hook path is wrapped so an exception exits 0 with no
   output. Capture must never break or slow a session.
5. **When in doubt, store less.**

## 2. Capture (step 9)

### 2.1 Hook declaration

`hooks/hooks.json` after step 9 (the two session entries already have `"args": []` from
prerequisite 0.2.1):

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

Not hooked, on purpose: `PreToolUse` (would sit in the critical path), `Stop`,
`SubagentStart`, `SubagentStop` (the `agent_id` on tool events is enough), MCP tools.

Claude Code does not enforce `timeout` on async hooks, so `engine/capture.py` sets
`signal.alarm(5)` on entry and dies silently if it ever hangs.

### 2.2 The registry gate

`hooks/capture.sh`, complete (bash 3.2 safe: no `[[`, no `declare`, no process substitution):

```bash
#!/usr/bin/env bash
# Capture hook for UserPromptSubmit, PostToolUse, PostToolUseFailure.
# Gate first: no state file for this Claude process means no session of it
# started in an enabled repo. Exit before reading stdin or starting python.
[ -e "${CODE_SEARCH_HOME:-$HOME/.code-search}/state/sessions/$PPID.json" ] || exit 0
PLUGIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHONPATH="${PLUGIN_ROOT}${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m engine.capture
```

- Stage 1 (bash): the state file for this Claude pid must exist. A session that did not
  start in an enabled repo has none. Cost: one bash start and one `stat`,
  **2.2 ms measured, budget 5 ms, non-blocking**. No python, no stdin read, no git, no log.
- Stage 2 (python, authoritative): `engine/capture.py` loads the state file and exits without
  logging unless `payload.session_id` is a key of `state.sessions`. It then resolves the
  repo (2.3) and exits without logging if that repo is not enabled.
- `$PPID` is the Claude process because of exec form (0.1, 0.2.1).
- If the gate ever fails to open, nothing is captured and sessions are unaffected.
  `code-search insights` reports it (4.6).

Known limits, accepted:

- A session started outside an enabled repo that later `cd`s into one is not captured.
- `code-search enable` run inside a session takes effect for capture at the next
  SessionStart (same as the protocol injection today).

Budget for enabled repos: **50 ms wall per tool call for small payloads, non-blocking.**
Expected about 20 ms. Large Edit, Write and Read payloads cost more (0.1); the hooks are
async, so this never delays Claude.

### 2.3 Session state file

Path: `~/.code-search/state/sessions/<claude_pid>.json`. Directory mode 0700, file mode 0600.

```json
{
  "v": 1,
  "claude_pid": 12345,
  "sessions": {
    "<session_id>": {
      "started": "2026-12-06T18:00:00.000Z",
      "cwd": "/abs/cwd/at/session/start",
      "root": "/abs/repo/root",
      "repo_id": "16 hex",
      "family_id": "16 hex"
    }
  }
}
```

| Field | Type |
|---|---|
| `v` | int, always 1 |
| `claude_pid` | int |
| `sessions` | object, key = `session_id` string |
| `sessions[].started` | string, UTC ISO 8601 |
| `sessions[].cwd`, `root` | string, absolute path |
| `sessions[].repo_id`, `family_id` | string, 16 hex |

Rules:

- Only the two sync session hooks write this file. Each write is read-modify-write under
  `fcntl.flock(LOCK_EX)` on `state/sessions/.lock`, then temp file plus `os.replace`.
- `session_started` adds or overwrites the entry for its `session_id`. It runs after the
  registry and venv checks and **before** the `watch` call, so a daemon hiccup at session
  start does not disable capture for the session.
- `session_ended` removes the entry for its own `session_id` and deletes the file when
  `sessions` is empty.
- `session_started` also deletes any file in the directory whose pid is no longer alive
  (`os.kill(pid, 0)`).
- Repo resolution for an event: if `payload.cwd` equals the entry's `cwd`, use the entry's
  `root`, `repo_id`, `family_id`. Otherwise call `registry.resolve(payload.cwd)` (two git
  calls, about 10 ms, not cached) and log only if the family is enabled. In practice the hook
  `cwd` stays the project directory (0.1), so the slow path is rare (subagents in worktrees).

This file holds absolute paths. It is transient state, never read by `insights` or `tune`.

### 2.4 Tying a search to a session, prompt and actor

Terms used here are defined once in 2.7 and 2.8. All joins happen at analysis time.

1. **Join with the search attempt (primary).** A search attempt is a `tool` event with
   `bash.kind == "search"`. It carries `session_id`, `prompt_id`, `agent_id`. A search record
   `S` may join attempt `A` when all hold:
   - same `repo_id`;
   - `S.ts` is inside `[A.ts - duration - 5 s, A.ts + 1 s]`, with `duration` = `A.duration_ms`
     or 330 s when null (the client waits up to 300 s for warm-up);
   - if `S.session_id` is not null, it equals `A.session_id`.

   Each record joins at most one attempt. An attempt joins at most as many records as it has
   search segments (2.6). Among allowed pairs, pairs where `norm(S.query)` equals
   `norm(segment.pattern)` are matched first, then the rest, nearest in time first. `norm`
   lowercases and collapses whitespace. (A query passed through a shell variable has a null
   segment pattern and still joins by time.)
2. **Session id hint.** The CLI sends `session_id` = the first non-empty of the environment
   variables `CODE_SEARCH_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`, else JSON `null`.
   `session_start.sh` appends `export CODE_SEARCH_SESSION_ID=<session_id>` to
   `$CLAUDE_ENV_FILE` when that variable is set and `session_id` matches
   `^[A-Za-z0-9_-]{1,128}$` (the file is run as shell code, so the value is validated first).
   A record that joined no attempt but whose `session_id` is a known session is placed in a
   task by timestamp, with actor `main`.
3. **Unattributed.** Neither worked. The record is kept, counted in the capture check, and
   excluded from episodes and from the tuning benchmark.

A search record is **attributed** when layer 1 or layer 2 placed it in a task.

### 2.5 Log file, rotation, retention, permissions, concurrency

- One file for all event types: `~/.code-search/logs/search_usage.jsonl`. One JSON object per
  line, UTF-8, `\n` terminated.
- All writers call `engine/usagelog.append(event, block=True)`:
  1. open `logs/usage.lock`, take `fcntl.flock(LOCK_EX)`. Hooks block (the 5 s alarm bounds
     it). The daemon passes `block=False`: `LOCK_EX | LOCK_NB`, retried every 10 ms for at
     most 200 ms, then the record is dropped and one line is written to `daemon.log`;
  2. if the log is larger than `ROTATE_BYTES` (10 MiB): delete `.9`, rename `.8` to `.9` down
     to `.1` to `.2`, rename the log to `search_usage.jsonl.1`, and `chmod 0600` each;
  3. open the log with `os.open(path, O_WRONLY | O_APPEND | O_CREAT, 0o600)`,
     `os.fchmod(fd, 0o600)` on every open (existing installs have 0644 files), write the whole
     line with one `os.write`;
  4. release the lock. Any exception is swallowed.
- The daemon builds and appends the search record **after** the response is sent (or on a
  separate thread), so logging never delays a search.
- `usagelog.secure_dirs()` sets `~/.code-search`, `logs/`, `state/` and `state/sessions/` to
  0700. Called at daemon start and by `session_started`.
- Retention: by size only. The live file plus `KEEP = 9` rotated files, about 100 MiB.
  Estimated volume on a heavy day is about 0.5 MiB, so this holds months of dogfooding.
  Nothing is deleted by age. `--days` on the commands only filters what is read.
- `usagelog.read_events(days=None) -> (events, skipped)`: `events` is a list of dict, oldest
  first; `skipped` is an int, the number of lines that failed to parse or whose `v` is not 2.
  It takes `LOCK_SH` on `usage.lock` only while it opens the live and rotated files, releases
  it, then reads from the open descriptors. The existing v1 lines (no `v`) are skipped.
- Off switch: `~/.code-search/config.json` `{"capture": false}`. Default (file or key absent)
  is `true`. When false, `session_started` writes no state entry and no event, and the daemon
  logs no search records. Read once per SessionStart and once per search.
- `code-search disable --purge` does not rewrite the usage log (6.4).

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

**Path rule, used by every path-valued field:** a path under the repo root is stored
repo-relative with forward slashes (`.` for the root). A path outside the repo root is never
stored: the field is `null`, and where the table says so `outside_repo` is `true`.

**Pattern rule, used by `grep.pattern`, `grep.glob`, `glob.pattern` and Bash segment
patterns:** if the string starts with `/` or `~` it is treated as a path: under the repo root
it is made repo-relative, otherwise the whole string is replaced by `<abs>`. Other strings are
stored as given, truncated to 1,000 characters.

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
  "index": {"indexed_at": "...", "chunks": 4310, "model": "nomic-ai/CodeRankEmbed",
            "head": "40 hex", "dirty": false, "pending": false},
  "build": {"version": "2.0.0", "commit": "001d0eb"},
  "latency_ms": 41,
  "result_count": 4,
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
| `search_id` | string | 32 hex |
| `status` | string | `ok`: at least one result. `no_results`: the search ran and returned nothing (the CLI exits 2). `empty`: the index has no chunks. `index_error`: index or model failure. `warming` responses are not logged (the client polls them every 2 s). For every status except `ok`, `candidates` is `[]` and `result_count` is 0. |
| `query` | string | As received, with any whitespace-separated term that starts with `/`, `~` or `..` replaced by `<abs>`. The hook applies the same replacement to the `pattern` of a `code-search search` segment, so the two still compare equal. The search itself runs on the query as received. |
| `settings.n_results` | int | Chunks requested |
| `settings.all_files` | bool | `--all` |
| `settings.use_bm25` | bool | BM25 requested (flag or, after step 11, repo setting) |
| `settings.bm25_active` | bool | A BM25 corpus was loaded and fused into this result |
| `settings.bm25_weight` | float | `1.0` until step 11 |
| `settings.rrf_k` | int | `60` |
| `settings.n_candidates` | int | `min(n_results * 4, count)` as computed today |
| `settings.filter` | string | `file_type` (prod and test only), `lang` (legacy index without file_type), `none` |
| `index.indexed_at` | string or null | From `indexes/<repo_id>/index_meta.json`: `{"indexed_at": "<ts>"}`, written atomically by `RepoIndex._index` at the end of every index run. Null if the file is missing. |
| `index.chunks` | int | `collection.count()` at search time |
| `index.model` | string | Contents of `model.txt` |
| `index.head` | string or null | `git -C <root> rev-parse HEAD` (40 hex), timeout 2 s, null on failure |
| `index.dirty` | bool or null | `git -C <root> status --porcelain --untracked-files=no` produced output. Timeout 2 s, null on failure. |
| `index.pending` | bool | At search time the repo was queued for indexing, being indexed, or its last index run failed. Explains misses on just-edited files. |
| `build.version` | string | `version` from `.claude-plugin/plugin.json`, read once at daemon start |
| `build.commit` | string or null | `git -C <plugin root> rev-parse --short HEAD` at daemon start |
| `latency_ms` | int | Time inside `RepoIndex.search` |
| `result_count` | int | Number of MATCH blocks printed (after `merge_chunks`) |
| `candidates` | array of object | **Every candidate in fused order, not only the returned ones**: all ids in `merged_ids` that passed the file filter, capped at `8 * n_results` (the largest possible fused list, so nothing is truncated). |
| `candidates[].rank` | int | 1-based position in the fused order (equals `sem_rank` when BM25 is inactive) |
| `candidates[].returned` | bool | Among the first `n_results` and therefore shown to Claude |
| `candidates[].block` | int or null | 1-based MATCH number that contains this chunk in the printed output. Null when not returned. |
| `candidates[].chunk_id` | string | `<path>::<idx>` as stored in chroma |
| `candidates[].path` | string | Repo-relative |
| `candidates[].start_line`, `end_line` | int | Chunk line range at index time |
| `candidates[].file_type` | string | `prod`, `test`, `doc`, `generated`, or `""` |
| `candidates[].lang` | string | Stored `lang` metadata |
| `candidates[].hash` | string | First 16 hex of the chunk's stored content hash |
| `candidates[].sem_rank` | int or null | Rank in the chroma query. Null for a chunk that came only from BM25. |
| `candidates[].sem_dist` | float or null | Raw chroma distance (collection default space, squared L2 today) |
| `candidates[].bm25_rank` | int or null | Rank within the BM25 top `n_candidates`. Null when BM25 is inactive or the chunk is not in that list. |
| `candidates[].bm25_score` | float or null | Raw BM25Okapi score |
| `candidates[].rrf` | float or null | Fused score. Null when BM25 is inactive. |

The `git` calls for `index.head` and `index.dirty` run in the post-response logging path
(2.5), never before the response.

**The printed MATCH order is not relevance order.** `merge_chunks` sorts by path and start
line. Relevance order exists only in `rank`. That is why `rank` and `block` are both recorded.

Chunk text is not logged. `chunk_id`, `hash` and `index.head` let a later rerank recover the
text from the index or from git.

Engine change needed: `RepoIndex.search(query, n_results=5, all_files=False, use_bm25=False, trace=None)`.
When `trace` is a dict, `_search` fills `trace["candidates"]` (the list above, without
`block`), `trace["bm25_active"]`, `trace["n_candidates"]`, `trace["filter"]`. The chroma query
adds `"distances"` to `include`. The return value is unchanged. `block` is computed by the
daemon: a returned chunk belongs to the merged result with the same path whose line range
contains it.

#### `session_start` and `session_end` (written by the existing session hooks)

```json
{"v": 2, "type": "session_start", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "source": "startup", "model": null, "protocol_version": "8 hex",
 "build": {"version": "2.0.0", "commit": "001d0eb"}}
{"v": 2, "type": "session_end", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "reason": "other"}
```

| Field | Type | Definition |
|---|---|---|
| `source` | string or null | Copied from stdin |
| `model` | string or null | Copied from stdin when present (not observed by the probe) |
| `protocol_version` | string | First 8 hex of the SHA-256 of the exact Precision Protocol text the hook injects |
| `build` | object | Same two fields as on `search`, read by the hook |
| `reason` | string or null | Copied from stdin |

- One `session_id` can have several `session_start` events (resume, compact). Analysis counts
  distinct `session_id`, and takes a search's protocol version from the latest
  `session_start` of its session at or before the search.
- `session_start` is logged together with the state entry (2.3): repo enabled and venv ok.
- `session_end` takes `repo_id` and `family_id` from the state entry. No entry, no event.
  It runs inside the 1.5 s SessionEnd budget.

#### `prompt` (UserPromptSubmit)

```json
{"v": 2, "type": "prompt", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "prompt_id": "uuid or null", "synthetic": false, "named_file": true}
```

| Field | Type | Definition |
|---|---|---|
| `prompt_id` | string or null | Copied from stdin |
| `synthetic` | bool | The prompt was produced by the harness, not typed by the user |
| `named_file` | bool or null | The prompt names a file of this repo. Null when `synthetic` is true. |

The prompt text is read from stdin into memory, used to compute the two booleans, and
dropped. It is never written to any file, log line, state file, or error message.

`synthetic`: the prompt, after stripping leading whitespace, starts with `<` followed by a
name in `capture.SYNTHETIC_TAGS = ("agent-message", "task-notification")` followed by a space
or `>`. The tuple is the one place to extend when new harness tags are seen.

`named_file` (only when not synthetic):

1. Take the first 20,000 characters. Extract tokens with `[A-Za-z0-9_@~./\\-]+`. Strip a
   leading `@` and trailing `.`, `,`, `:`, `;`.
2. A token containing `/`: resolve it as given if absolute, else relative to `cwd`, else
   relative to the repo root. It is a hit only if the resolved path is **under the repo
   root** and is a regular file. Absolute tokens that do not start with the repo root are
   skipped without touching the filesystem.
3. A token with no `/` whose lowercased suffix is a key of `classify.LANG_MAP` is a basename
   candidate. If there is at least one candidate (at most 5 are checked), run
   `git -C <root> ls-files` once (timeout 2 s) and test whether any tracked file has that
   basename.
4. `named_file` = any hit.

#### `tool` (PostToolUse and PostToolUseFailure)

```json
{"v": 2, "type": "tool", "ts": "...", "session_id": "...", "repo_id": "...", "family_id": "...",
 "prompt_id": "uuid or null", "agent_id": "string or null", "agent_type": "string or null",
 "tool_use_id": "string or null", "tool": "Read", "ok": true, "interrupted": null,
 "duration_ms": 12, "path": "engine/daemon.py", "outside_repo": false,
 "read": {"offset": null, "limit": null}}
```

| Field | Type | Definition |
|---|---|---|
| `prompt_id`, `agent_id`, `agent_type`, `tool_use_id` | string or null | Copied from stdin |
| `tool` | string | `tool_name` |
| `ok` | bool | `true` for PostToolUse, `false` for PostToolUseFailure |
| `interrupted` | bool or null | `is_interrupt` on failure events, else null |
| `duration_ms` | int or null | As delivered |
| `path` | string or null | Path rule. Read, Edit, Write, MultiEdit: `tool_input.file_path`. NotebookEdit: `tool_input.notebook_path`. Grep, Glob: `tool_input.path` when given, else null. Bash: null. |
| `outside_repo` | bool | The tool named a path outside the repo root (`path` is then null) |

Exactly one tool-specific object is present:

| Tool | Object | Fields |
|---|---|---|
| Read | `read` | `offset` int or null, `limit` int or null |
| Grep | `grep` | `pattern` string, `glob` string or null, `output_mode` string or null (pattern rule on the first two) |
| Glob | `glob` | `pattern` string (pattern rule) |
| Edit, Write, MultiEdit, NotebookEdit | `edit` | `start_line` int or null, `end_line` int or null, `lines_source` `"patch"`, `"scan"`, `"whole"` or null, `created` bool or null |
| Bash | `bash` | `kind` `"search"`, `"locate"` or `"other"`; `segments` array of `{type: "search", "grep", "find" or "read"; cmd: string; pattern: string or null; paths: array of string}` |

**Edit line range.** Lines refer to the file after the edit. One rule for every edit tool,
first match wins:

1. `patch`: `tool_response` is a dict with a non-empty list `structuredPatch` whose hunks
   have integer `newStart` and a list `lines`. Walk each hunk with a counter `n` starting at
   `newStart`: a line starting with a space advances `n`; a line starting with `+` marks `n`
   as changed and advances `n`; a line starting with `-` marks `n` as changed and does not
   advance. `start_line` = smallest marked line, `end_line` = largest. (Hunk bounds are not
   used: they include context lines.)
2. `whole`: tool is Write and rule 1 did not apply. `start_line` 1, `end_line` = line count
   of `tool_input.content`.
3. `scan`: tool is Edit, `tool_input.replace_all` is not true, `new_string` is non-empty and
   the file is at most 2 MiB. Read the file, find the first occurrence of `new_string`:
   `start_line` = 1 + newlines before it, `end_line` = `start_line` + newlines inside
   `new_string` (minus one if it ends with a newline).
4. Otherwise all three are null. Analysis then matches at file level.

`created`: for Write, `tool_response.type == "create"` when `tool_response` is a dict with
`type`; null otherwise and for other tools. There is no MultiEdit-specific handling: rule 1
or rule 4 applies. `old_string`, `new_string`, `content`, `originalFile` and the file content
are used in memory only.

**Bash capture.** Done at capture because it decides what text is kept. The raw command is
never stored. Only sanitized segments are.

Sets: `GREPS = {grep, egrep, fgrep, rg, ag, ack}`, `READERS = {cat, head, tail, less, wc, ls, tree, awk, sed}`,
`FINDERS = {find, fd}`.

1. If the command contains `$(`, a backtick, or `<<`: no segment text is trusted. If
   `code-search` followed by `search` appears as two adjacent whitespace-separated words,
   `kind = "search"` with `segments = [{"type": "search", "cmd": "code-search search", "pattern": null, "paths": []}]`.
   Otherwise `kind = "other"`, `segments = []`. Stop.
2. Tokenize with `shlex.shlex(command, posix=True, punctuation_chars=True)`,
   `whitespace_split = True`. On `ValueError`: `kind = "other"`, `segments = []`. Stop.
3. Split the tokens into segments at the operator tokens `&&`, `||`, `;`, `|`, `&`. Remember
   for each segment whether the operator before it was `|` (**piped-into**). In each segment
   drop leading `NAME=value` words. `w1` = basename of the first remaining word, `w2` = the
   next word.
4. Classify each segment. The bold name below is stored as the segment's `type`
   (`"search"`, `"grep"`, `"find"`, `"read"`); step 10 rules that say "search segment",
   "grep or find segment" or "read segment" test that field, never `cmd`.
   A token is a **flag** if it starts with `-`. A token is an **in-repo path** if, resolved
   against the hook `cwd`, it exists and is under the repo root; it is stored by the path
   rule. Tokens containing `$` are never stored.
   **Command words** are `w1`, or `w1 w2` for `git grep`, `git ls-files` and
   `code-search search`; "first non-flag token" always means the first one after the command
   words. **Stop rule** (all four types): argument extraction stops at the first token that
   consists of redirect or parenthesis characters (`>`, `>>`, `>&`, `<`, `(`, `)` and the
   like, as `shlex` with `punctuation_chars` emits them), and a token that is a bare digit
   directly before that token is dropped. Nothing at or after the stop is stored. So
   `code-search search "daemon idle" 2>&1 | head` stores pattern `daemon idle`, and
   `grep foo src 2>/dev/null` stores pattern `foo`, path `src`, never `/dev/null`.
   - **search**: `w1 == "code-search"` and `w2 == "search"`. Stored:
     `cmd = "code-search search"`, `pattern` = the non-flag words after `search` joined by one
     space (the value after `--top` is skipped), or null if any of them contains `$`,
     `paths = []`.
   - **grep**: not piped-into, and `w1` in `GREPS`, or `w1 == "git"` and `w2 == "grep"`.
     Stored: `cmd` = `w1` (or `git grep`), `pattern` = the value after `-e` if present, else
     the first non-flag token after the command words, skipping the value of `-A`, `-B`, `-C`, `-m`, `-g`, `-t`,
     `-f`, `--glob`, `--type`, `--include`, `--exclude`, `--exclude-dir`, `--max-count`
     (pattern rule applied); `paths` = the later tokens that are in-repo paths.
   - **find**: not piped-into, and `w1` in `FINDERS`, or `w1 == "git"` and `w2 == "ls-files"`.
     Stored: `cmd` = `w1` (or `git ls-files`), `pattern` = for `find` the value after `-name`
     or `-iname`, for `fd` the first non-flag token that is not an in-repo path, else null
     (pattern rule applied); `paths` = tokens that are in-repo paths.
   - **read**: not piped-into, `w1` in `READERS` (for `sed`: no token starts with `-i`), and
     either at least one token is an in-repo path, or `w1` is `ls` or `tree` and there is no
     non-flag token. Stored: `cmd = w1`, `pattern = null`, `paths` = the in-repo paths.
     Flags, scripts and every other argument are dropped.
   - anything else: not stored.
5. `kind = "search"` if any segment is a search; else `"locate"` if any segment is grep,
   find or read; else `"other"`. `segments` = the stored segments in order (empty for `other`).

Consequences, each covered by a test: `curl -H "Authorization: Bearer T" https://x | head`
is `other` with nothing stored. `psql postgres://u:p@h/db -c q | grep foo` is `other`.
`export TOKEN=abc; make | tail` is `other`. `cat .env` stores `cat` and `.env` (the path,
not the content). `cat ~/.ssh/id_rsa` is `other` (no in-repo path).
`git commit -m "fix; find the bug"` is `other` (the quoted `;` does not split).
`cd /Users/name/proj && code-search search foo` stores only the search segment.

### 2.7 Tasks, actors, episodes

Each term has exactly this one definition.

- **User prompt**: a `prompt` event with `synthetic` false. **Synthetic prompt**: a `prompt`
  event with `synthetic` true.
- **Task**: the events of one session from one user prompt up to the next user prompt.
  Synthetic prompts never start a task. Assignment of an event `E`: if `E.prompt_id` equals
  the `prompt_id` of a prompt event `P` of the session, then `E` belongs to the task of `P`
  if `P` is a user prompt, else to the task of the latest user prompt before `P` by `ts`.
  If `E.prompt_id` is null or matches no prompt event (SessionEnd can carry such an id), `E`
  belongs to the task of the latest user prompt at or before `E.ts`. Events before the first
  user prompt of a session form one task with `named_file` null.
- **Actor**: `agent_id`, or `"main"` when absent. Subagent tool calls belong to the task
  they are assigned to above. They are not separate tasks.
- **Search attempt**: a `tool` event with `bash.kind == "search"` (`ok` true or false).
- **Scored search**: an attributed (2.4) `search` record with `status` `ok` or `no_results`.
  Wherever this document says "a search" in a rule, rate or label, it means a scored search.
- **Locating call**: a `tool` event (`ok` true or false) with `tool` in `{Read, Grep, Glob}`,
  or Bash with `kind` `search` or `locate`. One event is one call, whatever its segments.
- **Edit**: a `tool` event with `ok` true, `tool` in `{Edit, Write, MultiEdit, NotebookEdit}`
  and `outside_repo` false. Edits made through Bash (`sed -i`) are not seen (6.5).
- **Episode**: one task that contains at least one locating call; or two tasks merged by the
  **merge rule**: if task `T1` has at least one locating call and no edit, and the next task
  `T2` of the same session has an edit before any locating call, `T1` and `T2` form one
  episode with `T1`'s events followed by `T2`'s. `T2` is then not an episode of its own.
  At most two tasks merge. (This covers plan mode and "find X" followed by "ok, fix it".)
  Tasks with no locating call that are not merged are not episodes and are counted nowhere.
- **Episode `named_file`**: the `named_file` of the user prompt of the episode's first task.
- **First edit** of an episode: its earliest edit by `ts`, any actor.
- **Locating phase**: the episode's events before its first edit, or all of them if it has
  no edit.
- **`calls_to_first_edit`** (the plan's one outcome measure): the number of locating calls,
  all actors, in the locating phase. Defined only for episodes with an edit.
- **`search_unavailable`** (episode flag): the number of search segments over the episode's
  search attempts is greater than the number of scored searches in the episode that were
  joined to a search attempt (2.4 layer 1). A record placed only by the session hint does
  not stand in for a lost one. In words:
  Claude tried to search and at least one try produced no usable search (daemon down,
  warming timeout, `empty`, `index_error`, or a failed join).

### 2.8 Signal definitions and thresholds

All computed in `engine/insights.py` from raw events. Constants at the top of that file:

```
MISS_WINDOW_S      = 120   # same-term re-search or grep within this many seconds
RESEARCH_WINDOW_S  = 30    # any re-search this fast counts, whatever its terms
TERM_MIN_LEN       = 4     # shortest query token that counts as "the same term"
THRASH_MIN_CALLS   = 3     # grep/glob/find calls with distinct patterns
GOOD_SKIP_MAX      = 2     # locating calls before first edit in a clean skip
TOP_IGNORED_RANK   = 3     # hit rank at or beyond this counts as "top result ignored"
```

**Query tokens**: split a query on non-alphanumerics and on camelCase boundaries, lowercase,
keep tokens of length at least `TERM_MIN_LEN`.

**Per scored search `S`.** `R(S)` = the set of paths of candidates with `returned` true
(empty for `no_results`).

- **Open of path `p`**: a later `tool` event in the same episode, any actor, that is a Read
  with `path == p` and `ok` true, a Grep with `path == p` and `ok` true, or a Bash event with a
  segment of `type` `"read"` whose
  `cmd` is in `OPEN_CMDS = {cat, head, tail, less, sed, awk}` and whose `paths` contain `p`.
  A failed Read or Grep showed nothing, so it is not an open and earns no credit. A Bash
  event counts whatever its `ok`: the exit status of a compound command does not say
  whether one segment showed the file.
  Read segments with `cmd` `ls`, `wc` or `tree` are locating calls but not opens: they do
  not show content.
- **Credit**: an open or an edit of `p` is credited to the most recent earlier scored search
  in the episode whose `R` contains `p`, **unless** `p` was already touched in the episode
  before that search (an open or an Edit of `p`, any actor). A
  path Claude already knew is not a hit.
- **Hit**: at least one credited open or edit.
- **`hit_rank`** and **`rank_basis`**: for each credited event, if it has a line range (Read
  with `offset`: `[offset, offset + limit - 1]`, open-ended when `limit` is null; Edit with
  `start_line`) and that range overlaps returned candidates of the path, its rank is the
  smallest `rank` among those, basis `"lines"`. Otherwise its rank is the smallest `rank`
  among all returned candidates of the path, basis `"file"`. `hit_rank` = the smallest rank
  over credited events, `rank_basis` = the basis of that event.
- **Strongest hit**: a credited Edit whose `[start_line, end_line]` overlaps the line range
  of a returned candidate with the same path.
- **Top-result hit**: a hit with `hit_rank == 1`.
- **Miss**: not a hit, and at least one of:
  - (z) `status == "no_results"`;
  - (a) *re-search*: the same actor's next locating call is a search attempt whose joined
    scored search `S2` satisfies either `S2.ts - S.ts <= RESEARCH_WINDOW_S`, or
    `S2.ts - S.ts <= MISS_WINDOW_S` and the two queries share a query token;
  - (b) *same-term grep*: within `MISS_WINDOW_S` the same actor makes a Grep call, or a Bash
    call with a grep or find segment, whose pattern contains a query token of `S`,
    case-insensitively;
  - (c) *edited elsewhere*: `S` is the last scored search before the episode's first edit,
    and the edited path is not in `R(S)`.

  The Bash call that ran `S` (its search attempt) is not itself a "next locating call":
  otherwise every search would be its own re-search. Only the one search segment of `S` is
  left out, though. What follows it **inside the same Bash call** counts: for (a), the next
  search record joined to the same attempt (`code-search search A; code-search search B`),
  with the same time rules; for (b), a grep or find segment after the segment of `S`
  (`code-search search X; grep X`). The segment of `S` is the search segment whose pattern
  equals the stored query after normalising case and whitespace; when none does, no
  segment of that call is used for (b).
- **Unopened**: not a hit and not a miss.

Each scored search has exactly one **outcome**: `strong_hit`, `hit`, `miss`, `unopened`
(so hit rate plus miss rate is at most 100%). "Is a hit" means outcome `hit` or `strong_hit`.
Two non-exclusive flags per scored search: `requeried` (a hit followed by signal (a)), and
`prompt_named_file` (the episode `named_file` is true).

Known biases, printed as a fixed sentence in every report: hit rate counts opening a
returned file even when it was the wrong file; miss and unopened counts include searches
whose answer Claude read straight from the printed results without opening anything.

**Thrash**: the episode has no scored search and at least `THRASH_MIN_CALLS` calls in the
locating phase that are Grep, Glob, or Bash with a grep or find segment, with at least
`THRASH_MIN_CALLS` distinct patterns among them. **Thrash patterns**: the non-null Grep
`pattern`, Glob `pattern` and grep or find segment `pattern` values of those calls.

**Per episode.** Exactly one **label**, first match wins:

| Order | Label | Rule |
|---|---|---|
| 0 | `unclear` (reason `search_unavailable`) | The episode flag `search_unavailable` is set. |
| 1 | `retrieval_failure` | Has a scored search. None is a hit. At least one is a miss. |
| 2 | `good_use` | At least one scored search is a hit. |
| 3 | `over_use` | Has a scored search (by elimination all are unopened) and (the episode has an edit, or episode `named_file` is true). Sub-reason `named_file` if episode `named_file` is true, else `unopened`. |
| 4 | `unclear` (reason `unopened_no_edit`) | Has a scored search, none of the above. |
| 5 | `good_skip` | No scored search, and (episode `named_file` is true or the locating phase has at most `GOOD_SKIP_MAX` locating calls). |
| 6 | `under_use` | No scored search, thrash, the first edit exists at path `F` with `created` not true, and **replay confirms**: replaying at least one thrash pattern as a query with default settings returns `F` among the returned candidates. |
| 7 | `unclear` | No scored search, anything else. Reason: `thrash_no_edit`, `thrash_created_file`, `thrash_not_confirmed`, `replay_unavailable`, `replay_excluded`, `replay_cap`, `repo_gone` (the last four: 4.3), or `many_calls`. |

- **Skip**: an episode with labels 5, 6 or 7.
- `over_use` is a likelihood. Reports word it as "likely over-use".
- `unclear` episodes are never counted as failures. They go to `--episodes`.
- Replay bias, stated in the report: replay runs on today's index, which already contains
  the edit. `under_use` means "search would find it now", an upper bound.

**Rates.** Let `N_s` = scored searches, `N_e` = episodes without the `search_unavailable` flag.

| Measure | Formula |
|---|---|
| hit rate | scored searches that are a hit / `N_s` |
| top-result hit rate | scored searches with `hit_rank == 1` / `N_s` |
| miss rate | scored searches with outcome `miss` / `N_s` |
| skip rate | skip episodes / `N_e` |
| under-use rate | `under_use` episodes / (`N_e` minus the `replay_excluded`, `replay_cap` and `repo_gone` episodes, 4.3). Not computed when the daemon gave no answer for a thrash episode (`replay_unavailable`). |
| over-use rate | scored searches inside `over_use` episodes / `N_s` |

### 2.9 What is decided at capture time

Everything else is derived at analysis. These cannot be, and why:

| Decision | Why at capture |
|---|---|
| Registry gate (log or not) | Zero logging for repos that are not enabled |
| `synthetic` and `named_file` booleans | The prompt text must not be stored |
| Edit line range | Needs `tool_response` or the file right after the edit; neither is stored |
| Bash `kind` and sanitized `segments` | Privacy: raw commands are never stored |
| Path rule and pattern rule | Privacy and portability across worktrees |

### 2.10 Privacy and locality

Everything is under `~/.code-search` (or `CODE_SEARCH_HOME`). Nothing is sent anywhere.

| Class | Fields |
|---|---|
| **Repo content** (never in default reports) | `query`; `candidates[].chunk_id`, `candidates[].path`; `tool.path`; `grep.pattern`, `grep.glob`; `glob.pattern`; `bash.segments[].pattern`, `bash.segments[].paths` |
| **Identifying, derived** (never in default reports) | `repo_id`, `family_id` (hashes of absolute paths); `candidates[].hash`; `index.head`; `session_id`, `prompt_id`, `agent_id`, `tool_use_id`, `search_id` |
| **Content-free** | everything else: `v`, `type`, `ts`, `status`, `settings.*`, the other `index.*` fields, `build.*`, `latency_ms`, `result_count`, ranks, scores, line numbers, `file_type`, `lang`, `returned`, `block`, `tool`, `ok`, `interrupted`, `duration_ms`, `outside_repo`, `read.*`, `edit.*`, `bash.kind`, `bash.segments[].cmd`, `synthetic`, `named_file`, `source`, `reason`, `model`, `protocol_version`, `agent_type` |

**Guaranteed never captured:** prompt text; `tool_response` bodies (file contents, command
output, grep results); `tool_input.content`, `old_string`, `new_string`; chunk text; the
transcript or its path; hostname; raw Bash commands; arguments of Bash commands other than
search queries, grep or find patterns and in-repo paths; any path-valued field outside the
repo root; pattern strings that start with an absolute or home path outside the repo, or
that are a `..` path leading out of it; any whitespace-separated term of a search query that
starts with `/`, `~` or `..` (stored as `<abs>`, in `query` and in a search segment
`pattern` alike).

**Not guaranteed, stated plainly:** apart from the `<abs>` replacement above, search
queries and grep, glob and find patterns are stored as Claude wrote them. If Claude searches
or greps for a secret, or writes a home directory path in the middle of a regex or of a
query term (`x=/home/a/b`), that string is in the log. The replacement also hits ordinary
query terms such as `/api/users`: such a stored query is not what was searched (see 5.2). The exposure is the same
as shell history: files are 0600 under 0700 directories and never leave the machine. The
transient session state file (2.3) holds absolute paths and is never read by reports.

## 3. Machine roles

The hard constraints of the landing plan apply to everything here:

- Both machines capture locally. The capture code is identical and has no notion of which
  machine it runs on. Logs carry no hostname.
- **Nothing in this design moves data off a machine.** No command writes outside
  `~/.code-search`, none has an output-file option, none opens a socket other than the
  daemon's Unix socket. There is no export, sync, telemetry, or "attach to issue" feature,
  and none may be added in steps 9 to 11. The blocked-network test from step 4 covers the
  new commands (steps 10 and 11 add them to it).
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

- Default scope: every event in the log for the window, aggregated. That includes repos
  that were disabled or removed since: the log is the record of what happened. When the
  window holds events of a `repo_id` that is not in the registry, the report says so in
  one fixed line with the count (`Includes N events from repos that are no longer in the
  registry.`, JSON `counts.unregistered_events`). `--repo` limits to the family of the
  current directory. No output names a repo either way.
- `--days N`: only events from the last N days, 1 to 3650 (argparse rejects anything else
  with a usage error, exit 2). Default 30. It is a rolling window of N times 24 hours, and
  the dates in the header are UTC; the report says both
  (`Window: the last N days, rolling. Dates are UTC.`).
- `--limit N` (with `--episodes`): at least 1.
- `--json`: the same report as one JSON object. Same content contract as the text report.
- `--no-replay`: skip replay (4.3).
- Exit code 0 whenever the report was produced, including "out of range" and "not enough
  data".
- **Error path.** The whole command body runs inside one `try/except Exception`. On any
  exception it prints exactly `code-search insights: internal error, no report produced` to
  stderr and exits 1. No traceback, no exception text: either could quote a log line.
  `engine.insights` is imported inside that `try`, so an import error takes the same path
  and no other subcommand pays for the import.
- A usage log file that exists and cannot be opened (permissions, a directory in its
  place) is not "no usage": the command prints `code-search insights: usage log not
  readable` to stderr and exits 1.
- The read path creates nothing: no `logs/` directory and no `usage.lock`. It takes the
  shared lock only when the lock file already exists.
- A ranges file that fails validation (4.5) takes the error path.
  `tune` does the same with its own name.
- Runs under any python3 from 3.9, stdlib only. Never starts the daemon.

### 4.2 Pipeline (`engine/insights.py`)

1. `events, skipped = usagelog.read_events(days)`.
2. `build_tasks(events)`: group by `session_id`, assign events to tasks (2.7).
3. `join_searches(tasks, events)`: attribute search records (2.4).
4. `build_episodes(tasks)`: merge rule, flags, per-search outcomes, labels (2.7, 2.8).
5. Compute measures, findings (4.3), health verdicts (4.5), capture check (4.6).
6. Render: `render_text(report)`, `render_json(report)`, or `render_episodes(episodes)`.

`build_report(events, ranges, replay=None) -> Report` is a pure function, so tests feed it
synthetic events. `replay` is a callable `(repo_id, query, use_bm25) -> list of candidate dicts, or None when unavailable`.
`Report` holds only numbers, booleans and labels from closed vocabularies (4.4). Episodes
with content are a separate structure that only `render_episodes` receives. `engine/tune.py`
reuses `build_tasks`, `join_searches` and `build_episodes`.

### 4.3 Findings

A finding is printed only when its sample is large enough. Categories:

- **Query style**: `identifier` if the query has at most 3 whitespace-separated tokens and
  any token matches `[a-z][A-Z]`, or contains `_`, `.`, `::` or `(`; else `natural-language`.
- **Resolution file** of a missed search: the path of the episode's first edit, when there is
  one. Only its `lang` (`classify.LANG_MAP` on the suffix, else `unknown`) and `file_type`
  (`classify.classify_file`) are used.

| Finding | Computation | Shown when | Likely cause (fixed text) |
|---|---|---|---|
| Miss rate by query style | miss rate for `identifier` and for `natural-language` scored searches | each style has at least 20 | If identifier exceeds natural-language by 15 points or more: "semantic-only retrieval is weak on exact identifiers; BM25 may help" |
| BM25 replay | for missed searches with a resolution file: replay the query twice, without BM25 and with it; count where the resolution file is among the returned candidates **only with BM25** (today's index holds the edit, so a target that plain semantic search returns now says nothing about BM25). Printed with the sentence "Replay uses the current index, so this is an upper bound." | at least 10 such searches replayed both ways | attached to the finding above |
| Where misses concentrate | among misses with a resolution file: share per `lang` and per `file_type`; categories with share of at least 25% and at least 5 misses, top 3 | at least 10 such misses | Decided by the largest listed category, passing over `prod` and `test` (they say where a file lives, not why it was missed). `doc` or `generated`: "default search scope excludes these; `--all` includes them". `unknown`, `yaml`, `toml`, `json`, `ini`, `config`: "config and data files chunk and embed poorly". Another language: "retrieval quality for this language". Only `prod` or `test` listed: no cause line |
| Top result ignored | among hits: share with `hit_rank >= TOP_IGNORED_RANK` | at least 20 hits | "ranking: the right file is returned but not first; input for a future rerank" |
| Under-use | under-use rate; median `calls_to_first_edit` for episodes with a scored search versus without; share of `under_use` episodes whose first locating call is among the first 2 tool events of the session | at least 20 episodes, and the under-use rate is computable (2.8). Otherwise the line reads `Under-use: not evaluated (replay unavailable)` | "instructions: the Precision Protocol is not being followed"; if the early share is at least 50%: "mostly at session start: check the session-start injection" |
| Over-use | over-use rate, split by sub-reason; share of scored searches with `prompt_named_file` | at least 20 scored searches | "instructions: say when not to search" |
| Outcome measure | median `calls_to_first_edit`, all episodes with an edit | at least 10 such episodes | none |

**Replay** (used by the BM25 finding and by the `under_use` rule): `insights` sends
`{"cmd": "replay", ...}` to the daemon (4.7), only if the daemon already answers `ping`. It
never spawns the daemon. The report says `replay: unavailable (daemon not running)`,
`replay: off (--no-replay)` or `replay: N of M queries replayed`.

Which path is asked. The path for a `repo_id` comes from the registry:
`reg["repos"][family_id]["worktrees"][repo_id]["path"]`. When that worktree left the
registry or the disk, or the daemon answers `not enabled` or `empty` for it, the query runs
on another worktree of the same family (the main path first): stored paths are
repo-relative, so the answer means the same. The family of a `repo_id` that is not in the
registry is taken from the log events. Only when no worktree of the family can answer is
the item **repo gone**.

Limits, so one run stays bounded and one kind of replay cannot starve the other:

| Limit | Value | What happens at the limit |
|---|---|---|
| Requests per kind of replay (thrash patterns; BM25-finding queries, two requests each) | 200 each (`REPLAY_CAP`), most recent first | the rest are **not sent** |
| One request | 30 s (`REPLAY_TIMEOUT_S`) | replay **stops**: nothing more is sent in this run. Line: `replay: stopped after a request timed out; the rest were not sent` |
| All requests of a run | 120 s (`REPLAY_DEADLINE_S`), checked before each request | the rest are **not sent**. Line: `replay: stopped at the time limit; the rest were not sent` |
| A daemon that answers `warming` | one wait per run of at most 20 s, asking again every 2 s | if still warming, replay **stops**. Line: `replay: daemon warming (a replay makes an idle daemon load its model), run again` |

A replay request makes an idle daemon load its embedding model (4.7). That is the one
side effect of `insights` on a running daemon besides the in-memory BM25 of 4.7; the README
and the warming line state it.

What an unanswered item means for the `under_use` rule (2.8 rule 7). A thrash episode that
no pattern confirmed gets the first reason that applies:

| Reason | When | Effect on the under-use rate |
|---|---|---|
| `replay_unavailable` | the daemon gave no usable answer for a pattern: no daemon, `--no-replay`, an error answer other than `bad request`, a timeout, still warming, or replay had stopped | the rate is **not evaluated**: `Under-use: not evaluated (replay unavailable)` |
| `repo_gone` | no worktree of the family can answer | leaves the denominator. `N episodes left out: their repo is no longer enabled or has no index.` (JSON `values.repo_gone`) |
| `replay_cap` | a pattern was not sent: the cap or the time limit was reached | leaves the denominator. `N episodes left out: the replay limit was reached before them.` (JSON `values.capped`) |
| `replay_excluded` | a pattern cannot be replayed as stored: it holds `<abs>`, is empty, is longer than 4096 characters, or the daemon refused it as a `bad request` (below) | leaves the denominator. (JSON `values.excluded`) |
| `thrash_not_confirmed` | every pattern was replayed and none returned `F` | counted as not under-use |

So "not evaluated (replay unavailable)" is printed only when the daemon really did not
answer. The 20-episode threshold applies to the denominator that is left. The replay line
adds `, C not sent (replay limit reached)` when C > 0 distinct requests were not sent (JSON
`replay.capped`); `replay.stopped` is null, `timeout`, `deadline` or `warming`. In
`replay: N of M queries replayed`, M counts the requests that were sent: an item whose repo
is gone was never sent, so it is not in M and uses none of the cap.

**Text that holds `<abs>` is never replayed.** A stored search `query` or thrash pattern
that contains `<abs>` had a term replaced at capture time (2.6), so it is not the text that
ran. Same rule as 5.2 step 4:

- BM25 finding: a missed search whose `query` contains `<abs>` is skipped. It is not sent
  and does not count as replayed.
- `under_use` rule: a thrash pattern that contains `<abs>` is skipped; the other patterns
  of the episode are still replayed. If one of them returns `F`, the episode is `under_use`.
  If none does and no replay was unavailable, the episode is `unclear` with reason
  `replay_excluded` (not `thrash_not_confirmed`: the skipped pattern might have confirmed it).
- `replay_excluded` episodes leave the denominator of the under-use rate, and the 20-episode
  threshold applies to what is left. They do **not** make the rate "not evaluated": one such
  episode in the window would otherwise switch the measure off for 30 days. The finding
  prints the count (`N episodes left out: one of their calls cannot be replayed as stored (a
  term was removed at capture, or it is empty or too long).`, JSON `values.excluded`).
- The replay line adds `, K excluded (not replayable as stored)` when K > 0, where K is
  the number of distinct stored texts skipped (JSON `replay.excluded`).

**Empty and over-long text is never sent either.** The daemon's `replay` command takes a
query of 1 to 4096 characters (4.7) and answers `bad request` otherwise. `grep "" file` is
a real idiom and is stored as an empty pattern. A stored query or pattern that is empty or
longer than 4096 characters (`REPLAY_MAX_TEXT`) is handled exactly like text that holds
`<abs>`: not sent, counted in `replay.excluded`, reason `replay_excluded`. Should the daemon
still answer `bad request` for a text, that answer is the same skip (the request counts in
M, the text in K): it says something about the text, not about the daemon, so it never
makes the rate "not evaluated".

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
   - outcome values, episode labels and `unclear` reasons from 2.8;
   - query styles: `identifier`, `natural-language`;
   - file types: `prod`, `test`, `doc`, `generated`;
   - languages: the values of `classify.LANG_MAP`, plus `unknown`;
   - tool version, tool commit (hex), protocol version (8 hex), schema version;
   - the fixed template sentences in `engine/insights.py`, including the likely-cause texts
     and the bias sentences.
3. **Tests** (`tests/engine/test_insights_contract.py`):
   - *Canary test.* Build a synthetic log in which every content field holds a unique canary
     (`query` "zqcanaryquery", paths under `zqcanarydir/ZqCanaryFile.zqext`, grep pattern
     "zqcanarypattern", segment pattern "zqcanaryseg", a repo directory named
     `zqcanaryrepo`, and the ids). Run `insights` and `insights --json` through the real CLI
     entry point. Assert that no canary and no `repo_id`, `family_id`, `session_id`,
     `prompt_id` or `index.head` from the log appears in stdout or stderr, case-insensitively.
   - *Corrupted-log canary test.* The same log with lines truncated mid-JSON, lines with wrong
     types (a string where an object is expected, a list where a number is expected), and a
     line that is valid JSON but not an object. Assert the same, on stdout and stderr,
     whether the command exits 0 or 1.
   - *Vocabulary test.* Take the text output, delete every match of `[0-9a-f]{7,40}` and
     every digit, split on anything that is not a letter. Every resulting word must be in
     `insights.ALLOWED_WORDS`, a frozenset built from the template sentences and the
     vocabularies above.
   - The canary and vocabulary tests also run on a report where replay returned results.

Target shape of the text report:

```
code-search insights: 2026-12-06 to 2026-12-20, 14 sessions, 212 searches, 96 episodes

Window: the last 30 days, rolling. Dates are UTC.

Health check (expected ranges are provisional: they come from a small
  benchmark, not from real use)
Provisional ranges: 2 of 3 measures inside
  hit rate               58%   expected at least 40%   ok
  top-result hit rate     9%   expected at least 15%   outside provisional range
  miss rate              31%   expected at most 40%    ok
  skip rate              35%   no expected range yet
Note: hit rate counts opening a returned file, even a wrong one. Misses and unopened
  results include answers read straight from the search output.

Findings
Identifier queries: 41% miss rate (n=58)
  vs natural-language queries: 27% (n=154)
  replay with BM25 on: 9 of 24 missed targets are returned only with BM25.
  Replay uses the current index, so this is an upper bound.
  likely cause: semantic-only retrieval is weak on exact identifiers; BM25 may help
Misses concentrate in: yaml (31%), toml (26%)
  likely cause: config and data files chunk and embed poorly
Top result ignored, rank 3 or lower opened instead: 28% of hits (n=123)
  likely cause: ranking: the right file is returned but not first; input for a future rerank
Under-use: 22% of episodes (n=96). Median 6 calls to first edit, vs 2 when search was used.
  60% start in the first 2 calls of a session.
  Replay uses the current index, so this is an upper bound.
  likely cause: instructions: the Precision Protocol is not being followed
Likely over-use: 9% of searches. 7% prompt named a file, 2% results never opened.
  12% of all searches ran although the prompt named a file.
  likely cause: instructions: say when not to search

Capture check: ok (212 searches, 204 attributed, 3,410 tool events, 2 episodes with search unavailable, 0 unreadable lines)
replay: 108 of 108 queries replayed
Unclear episodes: 11. Review locally with: code-search insights --episodes
versions: schema 2, tool 2.0.0, commit 0a1b2c3, protocol 0d201a98
```

`--json` keys: `window {first, last, days}`, `counts {sessions, searches, searches_attributed, scored_searches, episodes, search_unavailable_episodes, tool_events, skipped_lines, unregistered_events, labels {label: n}, unclear_reasons {reason: n}}`,
`health {provisional, in_range, judged, min_samples, measures: [{name, value, n, low, high, min, max, verdict, concentrates: [label]}]}`,
`findings: [{id, values: {...numbers and labels...}, likely_cause_id}]`,
`capture_check {status}`, `replay {available, replayed, requested, excluded, capped, stopped, disabled}`,
`versions {schema, build_version, build_commits: [hex], protocols: [8 hex]}`.
All values are numbers, booleans, null, or labels from the closed vocabularies. A hex
string passes only as a commit of 7 to 12 characters under `build_commits` or as an 8-hex
protocol version under `protocols`: anywhere else it is replaced by `other`.

Cleaned events are a type of their own inside `insights` (a dict subclass). A log line
parses to a plain dict, so no field of a log line can make it pass for an event that was
already cleaned; a line that cannot be used is counted in `skipped_lines`. A timestamp
needs no fraction, or 3 or 6 fraction digits (what `datetime.fromisoformat` reads on
Python 3.9), so the same line is usable or not on every supported Python.

### 4.5 Health check

Expected ranges live in the repo as plain numbers in `engine/health_ranges.json`:

```json
{
  "release": "2.0.0",
  "provisional": true,
  "source": "placeholder; see docs/superpowers/specs/2026-12-06-usage-learning-design.md 4.5",
  "min_samples": 50,
  "measures": {
    "hit_rate":            {"min": 0.40, "max": null},
    "top_result_hit_rate": {"min": 0.15, "max": null},
    "miss_rate":           {"min": null, "max": 0.40}
  }
}
```

| Field | Type |
|---|---|
| `release` | string |
| `provisional` | bool |
| `source` | string |
| `min_samples` | int, minimum `N_s` before any verdict |
| `measures.<name>.min`, `.max` | float in `[0, 1]` or null; at least one is a number |

**Three judged measures**: hit rate, top-result hit rate, miss rate. **Skip rate is reported
with no verdict** ("no expected range yet"). In `--json` it is a fourth entry of
`health.measures` with `name` `"skip_rate"`, `n` = `N_e`, `min`, `max`, `low`, `high` null and
`verdict` `"no_verdict"`; it is not counted in `judged` or `in_range`. Reason: skip rate includes good skips, so it mostly measures
prompt style, and there is no data to set a range. A later release may add one from WSL2
dogfood data.

**Seeding from `eval/` for v2.0.0.** State of `eval/` today: the unit eval is marked BROKEN
(it shells out to the deleted `search_code.py`), no results are committed, and its scoring
reads MATCH order, which is path order. So step 10 does this, **after** `cmd_replay` exists
(4.7):

1. Repair `eval/unit.py` `run_unit_eval` to get ranked results from the daemon `replay`
   command through `engine.client.request`, with `--repo-path` as the repo. Ranked file list
   = paths of the **returned** candidates in `rank` order, de-duplicated: a behavioural hit
   is only possible on a chunk the search printed, so candidates that were not returned are
   not scored. Remove the BROKEN comments it fixes. Scoring functions are unchanged.
2. Run it on `eval/benchmarks/cpython.json` (16 scoreable entries: 7 with `expected_files`,
   9 with `expected_search_targets`) against the cpython sandbox, top 5. Record `E_hit` =
   `hit_rate` and `E_top1` = share of entries with reciprocal rank 1.
3. Write `hit_rate.min = round(E_hit - 0.20, 2)` and
   `top_result_hit_rate.min = round(E_top1 - 0.20, 2)`, each clamped to `[0.05, 0.95]`.
   `miss_rate.max` stays the placeholder `0.40`: miss rate is not the complement of hit rate
   (unopened exists), so it is not derived from the benchmark.
4. `source` becomes `"hit_rate and top_result_hit_rate: eval/benchmarks/cpython.json unit eval, top 5, returned chunks only, <hits> of <entries> hit and <top1> of <entries> at rank 1, <date>, <commit>, minus 0.20; miss_rate: placeholder"`,
   where `<commit>` is the commit the eval ran at (it must contain the scoring of step 1).
5. `provisional` stays `true` for v2.0.0.

Result of the v2.0.0 run (2026-12-07, at commit `59b8ade`, which holds the returned-only
scoring of step 1; a clean copy of the cpython sandbox tree, 167,267 chunks): 13 of 16 hit,
5 of 16 at rank 1, MRR 0.49, so `hit_rate.min = 0.61` and `top_result_hit_rate.min = 0.11`.
An earlier run at `bf18f73`, which scored every candidate, gave the same counts.

**A provisional range never says `OUT OF RANGE`.** The seeded minimum is likely too high
for real use: behavioural hit rate also loses every answer read straight from the output
and every unopened search, which the benchmark cannot, and the Wilson lower bound of 13/16
is itself 0.57. So while `provisional` is true, a value outside its range (whatever the
interval says) gets one verdict of its own: `outside provisional range` in the text report,
`"outside_provisional"` in JSON. `borderline` and `OUT OF RANGE` are never given against a
provisional range. The header says why: `Health check (expected ranges are provisional:
they come from a small benchmark, not from real use)`. A capped verdict is never counted as
in range, and the summary line of the provisional case is a sentence of its own (below),
so a report where every search missed cannot read "Working as expected".
The seeded numbers stay; they become binding when a release sets `provisional` to false.

**The ranges file is validated on load.** `load_ranges` raises (and the command takes the
error path of 4.1) unless: `provisional` is a bool; `min_samples` is an int of at least 1;
`measures` holds `hit_rate`, `top_result_hit_rate` and `miss_rate`, each with at least one
bound; every bound is a number in `[0, 1]`; `min <= max` when both are set. A range with a
missing or mistyped bound would otherwise call every value `ok`. `build_report` itself,
given a measure with no bound, gives it no verdict and does not count it as judged.

Caveat, kept in the file's `source` and in this spec: benchmark hit@5 on 16 task prompts is
a different quantity from behavioural hit rate, and the 0.20 slack is a judgment. If the
eval cannot be run before release, or step 10 (b) is cut, the placeholders ship unchanged.

**Verdicts.** For a measure with value `p = k / n` (`n = N_s`):

- `n < min_samples`: `not enough data (n of 50)`.
- Otherwise compute the Wilson 95% interval, `z = 1.96`:
  `centre = (p + z*z/(2n)) / (1 + z*z/n)`,
  `half = z * sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1 + z*z/n)`,
  `low = centre - half`, `high = centre + half`.
- `ok`: `p` satisfies the bound (`p >= min`, or `p <= max`).
- `OUT OF RANGE (low)`: there is a `min` and `high < min`.
  `OUT OF RANGE (high)`: there is a `max` and `low > max`.
- `borderline`: `p` violates the bound but the interval still contains it.
- With `provisional` true, the last two are replaced by `outside provisional range` (JSON
  `outside_provisional`): `p` violates the bound.

Summary line: `Working as expected: X of Y measures in range`, where Y counts measures with
enough data and X counts `ok` only (JSON `health.in_range`). With `provisional` true the
line is `Provisional ranges: X of Y measures inside`, with the same X and Y; it never says
"Working as expected". With none judged:
`Not enough data yet: N scored searches, 50 needed`. Under an out-of-range miss rate, the
"misses concentrate in" line from 4.3 is repeated when available.

### 4.6 Capture check

Printed in every report so a broken gate is visible. First match wins:

| Status | Condition | Text |
|---|---|---|
| `no data` | no v2 events in the window | "no usage recorded yet" |
| `hooks not delivering` | at least 5 search records and zero `tool` events in the window | "searches are logged but no hook events arrived: capture hooks are not running" |
| `searches unattributed` | at least 10 search records and under 50% attributed | "most searches could not be tied to a session" |
| `ok` | otherwise | counts as in the example, including episodes with `search_unavailable` |

### 4.7 Daemon `replay` command

Request: `{"cmd": "replay", "repo": "<abs path>", "query": "...", "n_results": 5, "all_files": false, "use_bm25": false}`
(`repo` string, `query` string, `n_results` int, `all_files` bool, `use_bm25` bool; step 11
adds `bm25_weight`, a number with 0.01 <= w <= 100, default 1.0).

- Arguments are checked first: `repo` and `query` are non-empty strings of at most 4096
  characters, `n_results` is an int from 1 to 50, `all_files` and `use_bm25` are bools,
  `bm25_weight` (when present) is a real number with 0.01 <= w <= 100 (no bool, NaN or
  infinity; it is never replaced by a default). A bad request gets
  `{"ok": false, "error": "bad request"}`, never exception text.
- Same resolution and model checks as `cmd_search`, but it never registers a worktree, never
  queues an index, and **never writes to the usage log**. It calls `RepoIndex.search` with a
  `trace` dict and returns the trace. Like `cmd_search`, it starts the model load in a daemon
  that has not loaded it yet and answers `warming` meanwhile: `insights` discloses this
  (4.3).
- Response: `{"ok": true, "candidates": [{"rank": int, "path": string, "start_line": int, "end_line": int, "returned": bool, "file_type": string, "lang": string}]}`,
  no chunk text. Or `{"ok": false, "status": "warming" | "empty" | "index_error" | "bm25_unavailable"}`.
- A stored `bm25_corpus.json` is always as fresh as the index (amended in step 11): an
  index run with BM25 off deletes the file, so replay can never fuse a corpus that missed
  index changes.
- `use_bm25: true` when no `bm25_corpus.json` exists: the daemon builds a BM25 index in
  memory from the collection's stored documents into a **separate** cache
  `RepoIndex._replay_bm25`, cleared by `invalidate_caches()`. It is used only by replay.
  The normal `_bm25` cache and `_load_bm25` are untouched, so a real search never fuses a
  corpus that is not on disk. Nothing is written to disk. If the collection has more than
  `REPLAY_BM25_MAX_CHUNKS = 20000` chunks, the answer is `bm25_unavailable`.
- Cost of that build, and how it is contained. Measured on 60-line chunks: 20,000 chunks
  take about 2 s to build and hold about 370 MB (5,000: 0.5 s, 90 MB; 50,000: 5 s, 920 MB,
  which is why the cap is 20,000). The build runs outside every lock and is published under
  a lock of its own (`_replay_lock`) only if `invalidate_caches()` did not run meanwhile (a
  generation counter), so a live `--bm25` search and the index worker never wait for it.
  The cache is dropped by `invalidate_caches()` and by the daemon's prune loop once no
  replay has used it for `REPLAY_BM25_IDLE_S = 60` seconds, so the memory does not stay
  after `insights` has finished.
- `insights` uses a request timeout of 30 s and a limit of 120 s for all its requests (4.3).
  `eval/unit.py` keeps its own 120 s request timeout: a first BM25 build can be slow.

### 4.8 Episode review

`code-search insights --episodes` prints episodes labelled `retrieval_failure`, `under_use`,
`over_use` and `unclear`, most recent first, `--limit` default 20. The first and last lines
of the output are exactly:

```
LOCAL ONLY: this output contains queries and file paths from this machine. Do not copy it off this machine.
```

Format, one block per episode:

```
episode 3 of 11: unclear (unopened_no_edit)   2026-12-19 14:02   repo: <main_path from registry>   session <first 8 of id>
  prompt: named_file=false
  14:02:07  main       Grep   pattern="idle_since"  path=engine
  14:02:15  main       search "daemon idle exit timer"  bm25=off n=5  outcome=unopened
               1  engine/daemon.py:402-436 [prod]  dist=0.41   returned
               2  engine/watcher.py:88-131 [prod]  dist=0.47   returned
               ...
  14:02:31  agent:ab12 Read   engine/client.py
  why this label: searched, results never opened, no miss signal, no edit
```

It shows only what the log holds: no prompt text and no file contents exist to show. It has
no `--json` and no file output. It is not covered by the default output contract. A test
asserts the LOCAL ONLY line is present first and last. An error exit of `--episodes` (the
fixed error sentence, the `--json` rejection, "not a git repository") prints the LOCAL ONLY
line on stderr after its message.

**Nothing from the log reaches the terminal raw.** Every log-derived string in this view
goes through one of three functions: quoted and escaped as a JSON string with
`ensure_ascii` (queries, patterns, paths, the registry path of the repo); cut to a short
length and escaped the same way without the quotes (first 8 of the session id, first 4 of
an agent id, a tool name up to 12, a segment `cmd` up to 40); or mapped to a closed set,
else `unknown` (`status`: `ok`, `no_results`, `empty`, `index_error`; `file_type`: `prod`,
`test`, `doc`, `generated`). So the output is ASCII, holds no control character, cannot
forge a line, and a lone surrogate in the log cannot stop it. A test puts an escape
sequence and a lone surrogate in each field in turn.

## 5. Replay tuning (step 11)

### 5.1 What can be tuned today, honestly

| Setting | In today's code | Replayable without re-indexing | In v2.0.0 `tune` |
|---|---|---|---|
| BM25 on or off | Query-time flag. Today the registry `bm25` flag only controls whether the corpus is built at index time. A search uses BM25 only if the caller passes `--bm25`. | Yes. With no corpus on disk, replay builds one in memory (4.7). | **Yes** |
| Fusion weights | `_rrf_merge(k=60)`, unweighted, hard-coded | Yes, after a small engine change: `_rrf_merge(semantic_ids, bm25_ids, k=60, bm25_weight=1.0)` multiplies the BM25 term by `bm25_weight` | **Yes**: `bm25_weight` in `{0.5, 1.0, 2.0}`. `k` stays 60. |
| Result count | Query-time (`--top`, default 5) | Yes, but the logged benchmark is biased: targets that came from hits were found inside the current count, so replay can only argue for a smaller one | **No.** Printed as `result count: not evaluated`. |
| Chunk merging | `merge_chunks` runs after ranking and changes only how returned chunks are printed | It does not change which chunks or files are returned, so the metric cannot see it | **No.** |
| Chunk size, overlap, chunker | Index-time | No. Needs re-chunking and re-embedding. | **No.** |

So v2.0.0 replays: BM25 on or off, and the BM25 fusion weight.

### 5.2 The per-machine benchmark

Built from the log for the current repo family (`--days` default 90), using the episode model
of 2.7 and 2.8:

1. Take every scored search with `status == "ok"` whose episode is in this family.
2. Targets `T`: if the episode has a first edit and the search precedes it, `T` = {first-edit
   path}. Otherwise `T` = the paths credited to the search. Searches with empty `T` are
   dropped.
3. Drop the search if no path in `T` exists in the working tree now. Report how many.
4. Exclude the search (the number is printed as "excluded") if:
   - its stored `query` contains `<abs>`: a term was replaced at capture time (2.6), so the
     stored text is not the query that ran and must not be replayed;
   - its stored `query` is blank or longer than 4096 characters: the daemon's `replay`
     refuses it (4.7);
   - `T` is the first-edit path and that edit created the file (`edit.created` is true): no
     search could have returned a file that did not exist.
5. **Settings the search ran under** (added after review). An item is kept only when the
   record's effective setting equals the family's current one: BM25 on with the record's
   `settings.bm25_weight` when `settings.bm25_active` is true, BM25 off otherwise (a
   `--bm25` search with no corpus ran semantic-only; a record that does not say counts as
   off). Every other search is left out and counted on the line
   `N searches left out: made under different settings`. This matters after an `--apply`
   or a `--reset` and for searches run with the `--bm25` flag. Both kinds of target need
   it. A target is *from results* when the logged search itself returned a path in `T`
   (every credited path is; a first-edit path may be): it favours the setting that
   produced the logged result. A target the search did not return (a miss followed by an
   edit elsewhere) is in the log only because that setting missed; settings are
   correlated, so such a sample favours the setting least like the one that logged it. In
   simulation, a log made entirely under another setting made `tune` propose a winner in
   up to 299 of 300 runs when these items were kept. So right after a change of settings
   there is too little data for a while, and the output says why.
6. De-duplicate on (`norm(query)`, `all_files`, `T`), keeping the first.
7. Keep the newest `MAX_ITEMS = 300` items; print how many older ones were left out.

Each remaining **item** is `(query, all_files, T, session)`, and all of them ran under the
current settings. Known bias, printed in the output with both counts: items with a target
from results favour the incumbent; items scored on a file edited after a search that did
not return it count against the incumbent.

### 5.3 Replay and scoring

- Every configuration, **including the current one**, is replayed against today's index
  through the daemon `replay` command with `n_results` = 5. Logged ranks are not used.
  Index drift is therefore the same input for every configuration, but it does **not**
  affect them equally (amended after review): the text of an edit made right after a query
  tends to repeat the query's identifiers, which helps keyword matching more than
  embedding. The output says so, and targets created by the edit are excluded (5.2).
- The loop runs items outside and settings inside: the four requests for one query are
  sent back to back, so an index run in the middle of a `tune` cannot put two settings of
  the same query on different index states. One request per setting (the query is embedded
  once per request); a request carrying all weights was left out as too large a change to
  `RepoIndex.search`.
- A request the daemon refuses as `bad request` skips that one item for every setting; the
  number is printed (`N queries skipped: the search daemon refused them`).
- Per item: `rr` = `1 / rank` of the first returned candidate whose path is in `T`, else 0.
  `hit` = `rr > 0`.
- Per configuration: `MRR` = mean `rr`, `hit@5` = mean `hit`, `top1` = share with `rr == 1`.

### 5.4 Choosing a winner

Constants in `engine/tune.py`: `MIN_QUERIES = 50`, `MIN_SESSIONS = 20`,
`MAX_SESSION_SHARE = 0.40`, `MIN_MRR_GAIN = 0.03`, `ALPHA = 0.025`, `BOOTSTRAP_N = 5000`.

1. **Minimum data.** Fewer than `MIN_QUERIES` items or fewer than `MIN_SESSIONS` distinct
   `session_id` values: print `not enough data: N of 50 queries, S of 20 sessions`, exit 0.
   If one session supplies more than `MAX_SESSION_SHARE` of the items: print
   `not enough evidence: one session dominates`, exit 0. In both cases nothing is replayed
   and `--apply` writes nothing. The rule is checked again after replay on the items that
   were really scored.
2. **Configurations.** BM25 off; BM25 on with weight 0.5, 1.0, 2.0 (plus the family's own
   weight when it is not one of these). The incumbent is the family's current setting
   (`bm25`, `bm25_weight`); the other `N` are the challengers. If BM25 replay answers
   `bm25_unavailable`, print that and `nothing compared: keyword replay was not available`,
   and keep the incumbent.
3. **A challenger beats the incumbent only if all four hold:**
   - `MRR_challenger - MRR_incumbent >= MIN_MRR_GAIN`;
   - `hit@5` is not lower than the incumbent's;
   - the MRR gain stays above 0 when the items of the largest session are removed;
   - paired bootstrap **by session** (resample sessions with replacement, each bringing all
     its items; a search without a session id is a cluster of its own; `BOOTSTRAP_N`
     resamples; `random.Random(0)`): the lower end of the interval of the MRR difference is
     above 0. Because the best of `N` challengers is picked, the one-sided level is
     `ALPHA / N` (Bonferroni): the interval runs between the `ALPHA / N` and
     `1 - ALPHA / N` percentiles. Both ends are then moved away from the observed gain by
     the factor `sqrt(k / (k - 1)) * t / z` for `k` sessions (`t`: Student quantile with
     `k - 1` degrees of freedom, `z`: normal quantile, both at that level; 1.12 for 20
     sessions), because plain percentiles are too narrow with few clusters.
4. Among challengers that pass, the largest MRR gain wins. Ties go to BM25 off, then to
   weight 1.0. If none passes, the incumbent stays. The winner's line shows the interval
   labelled `adjusted for N settings`, and a note says the best of `N` was picked.

Measured under pure noise (all settings drawn from one distribution; independent,
correlated, and with a session effect per setting; 1,000 to 2,000 seeds per shape): a
winner is proposed in about 2.5% of runs with balanced sessions (60 items in 20 sessions:
1.8 to 2.6%), and in up to about 5% when a few sessions hold most of the items (100 items
with three sessions of 25: 2.9 to 4.8%). The widening uses the raw session count, which
overstates the evidence in that shape; using an effective count was tried and rejected as
too strict (power at a true +0.10 fell from 20% to 3%). A test holds the balanced shape at
no more than 3% over 300 seeds. The rule as it was before the review round (episode
clusters, a level of 2.5% per challenger, no leave-out rule) gave 7.7% on the same data
(300 seeds).

Power is low for small gains, by design. With a true gain of +0.05 to +0.10 MRR at 60 to
100 queries the rule finds a winner in roughly 10 to 50% of runs (+0.20: 60 to 97%). So
for a small real gain at this data size `not enough evidence` is the usual answer. It
means "not shown", not "no difference".

### 5.5 CLI and what `--apply` writes

```
code-search tune [--apply | --reset] [--days N]
```

Runs for the family of the current directory. It needs the daemon and a warm model, and
waits for warm-up like `search` does (up to 300 s), but it never starts a daemon: with
enough data and no daemon it prints one fixed sentence and exits 1. Without `--apply` it
changes nothing: no registry write, no index write, no usage-log write, and no file is
created. Same error path as `insights` (4.1). `--days` is 1 to 3650, default 90.

Replay is bounded (amended in step 11): each request has a 120 s timeout, all requests of
one run share a 600 s deadline, and the first request that gets no answer ends the run with
a fixed sentence. Nothing is proposed or applied from a partial run. At most 300 items are
replayed (5.2), and a progress line with counts only goes to stderr at most every 10 s
(`code-search tune: replayed 120 of 300 queries`).

Ctrl-C prints one fixed sentence on stderr and exits 130, never a traceback:
`code-search tune: interrupted. Nothing changed.` before the registry write, or, after it,
the `applied:` or `reset:` line (if not yet printed) and
`code-search tune: interrupted. The change above was already written to the registry.`
SIGINT is ignored for the duration of the write itself, so an interrupt is always clearly
on one side of it. `insights` prints `code-search insights: interrupted.` and exits 130.

```
code-search tune: 84 queries from 23 sessions (6 dropped: target no longer exists; 2 excluded: query not replayable as stored, or target created by the edit)
  11 searches left out: made under different settings
  0 older queries left out: only the newest 300 are replayed
note: every query here ran under the current settings: 61 are scored on a target those settings returned, which favours them; 23 on a target edited after a search that did not return it, which counts against them
note: every setting was replayed against the index as it is today, not as it was when each search ran; files changed since then can move a row, and not every setting by the same amount

  setting                        MRR    hit@5   top1
  bm25 off (current)             0.52   0.71    0.40
  bm25 on, weight 0.5            0.55   0.74    0.42
  bm25 on, weight 1.0            0.61   0.79    0.49   <- winner (+0.09 MRR, interval +0.02 to +0.16, adjusted for 3 settings)
  bm25 on, weight 2.0            0.58   0.77    0.46
  result count: not evaluated
  chunk merging, chunk size: not tunable by replay in this release

note: the winner is the best of 3 settings compared with the current one; the interval is widened to allow for that
Nothing changed. To adopt: code-search tune --apply
```

`tune` output contains numbers and setting names only. The canary tests of 4.4 also run
against `tune`.

`--apply` writes the winner into the family's entry in `~/.code-search/registry.json`,
through a new `registry.set_search_settings(root, bm25, bm25_weight, tuned)` under the
existing registry lock. `tuned.previous` is filled in by that function, under the lock,
from the entry as it is loaded for the write (not from a value read before the replay,
which can run for minutes):

```json
"<family_id>": {
  "main_path": "...", "enabled_at": "...", "worktrees": {},
  "bm25": true,
  "search": {
    "bm25_weight": 1.0,
    "tuned": {"at": "2026-12-20T10:00:00Z", "queries": 84,
              "mrr_before": 0.52, "mrr_after": 0.61,
              "previous": {"bm25": false, "bm25_weight": 1.0}}
  }
}
```

| Field | Type |
|---|---|
| `bm25` | bool (existing key). `registry.resolve` takes only a real `true` as on, so the indexer, search and tune agree. |
| `search.bm25_weight` | float, 0.01 <= w <= 100. Anything else (a bool, a string, NaN, infinity, a smaller or larger number) counts as 1.0 and never raises. The lower bound keeps the printed weight free of an exponent. |
| `search.tuned.at` | string, UTC ISO 8601 |
| `search.tuned.queries` | int |
| `search.tuned.mrr_before`, `mrr_after` | float |
| `search.tuned.previous.bm25` | bool |
| `search.tuned.previous.bm25_weight` | float |

`--apply` prints the previous and the new values
(`applied: bm25 off -> on, weight 1.0 -> 1.0; previous values saved in the registry`). With
no winner it prints `no change: current settings stay` and writes nothing.

**Reindex after a change of the BM25 flag** (amended after review). When `--apply` or
`--reset` changes `bm25` in either direction, it asks the daemon for an index run in every
registered worktree of the family whose directory exists: turned on, the corpus file is
built (the existing bootstrap path fills it from the index without re-embedding); turned
off, the stored corpus is deleted. It is an ordinary index run, so files changed since the
last one are indexed as usual. It prints `reindex queued (worktrees: N): ...`, and for
those that could not be queued `reindex not queued (worktrees: N): it runs at the next
session start there, or run code-search reindex`. Nothing after the registry write can fail
the command: a daemon that is gone or answers nonsense gives that second line and exit 0.

**No stale corpus.** An index run with BM25 off deletes `bm25_corpus.json` and drops the
copy in memory. Without this, a corpus kept through an off period would miss every change
indexed meanwhile and be fused again later (by `search --bm25`, by the replay of "bm25 on",
and after BM25 is turned on again, when only changed chunks are updated). With BM25 off in
the registry, `search --bm25` therefore finds no corpus and runs semantic-only with
`bm25_active: false`, as in a repo that never had BM25. The index job reads the `bm25` flag
from the registry when it starts, not when it was queued, because a queued job absorbs
later requests for the same repo.

`--reset` (added in step 11, by the plan owner's ruling) undoes tuning: it puts
`previous.bm25` back, removes `search` (so the weight is the default 1.0 again), and prints
the old and the new values, all in one transaction under the registry lock
(`registry.reset_search_settings`). It reads no log and needs no daemon for the write. With
no `search` entry it prints `nothing to reset` and writes nothing. So that `--reset` always
leads back to the state before tuning, an `--apply` on top of an earlier `--apply` keeps
the earlier `previous` instead of overwriting it. A `previous` of the wrong type is never
put back: `--reset` then leaves `bm25` as it is and says the saved values were unreadable.
It also repairs an entry whose `search` object is damaged in any other way. Two limits,
both documented for users: `--reset` returns to the settings from before the first
`--apply` even if `enable --bm25` was run later; and a `search.bm25_weight` set by hand
without a `tuned` record is not restored (reset always gives 1.0).

Engine changes that make the stored settings take effect (all in step 11):

- `Resolved` gains `bm25_weight: float = 1.0`, read from `fam["search"]["bm25_weight"]`
  through `registry.valid_weight`.
- `cmd_search` computes effective settings: `use_bm25 = req.use_bm25 or r.bm25`,
  `bm25_weight = r.bm25_weight`. The `search` record logs the effective values.
- `Daemon._on_repo_change` uses the `bm25` value from its own `registry.resolve(root)` call
  instead of the value bound into the watch at first `cmd_watch`. Without this, a repo whose
  BM25 was turned on by `--apply` would keep reindexing with `bm25=False` and the corpus
  would go stale while searches fuse it.
- `Daemon._queue_index`'s job uses the `bm25` value it resolves when it starts, and
  `RepoIndex.index(use_bm25=False)` deletes `bm25_corpus.json` (see "No stale corpus").
- Side effect, intended: a repo enabled with `--bm25` now actually searches with BM25 by
  default.

## 6. Open questions and risks

Each has a default. Implementers proceed with the default. (Exec form and Python 3.9 are not
here: they are prerequisites, 0.2.)

| # | Question or risk | Default |
|---|---|---|
| 6.1 | `/clear`, compaction and macOS were not probed. A `/clear` may or may not fire SessionEnd then SessionStart with a new `session_id` in the same pid. | The state file holds several sessions per pid (2.3), so either behaviour works. Verify on first real use; the capture check shows a failure. |
| 6.2 | New synthetic prompt tags may appear. | Extend `capture.SYNTHETIC_TAGS`. An unrecognised synthetic prompt splits a task and may set `named_file`; the merge rule (2.7) limits the damage. |
| 6.3 | `tool_response` for Read, Grep, Glob, NotebookEdit is unobserved. | Not used anywhere. |
| 6.4 | `disable --purge` leaves that repo's usage events in the log. | Leave them in v2.0.0 and document it in the README: deleting `~/.code-search/logs/search_usage.jsonl*` is always safe. |
| 6.5 | Edits made through Bash (`sed -i`, scripts, formatters) are invisible, so some episodes have no first edit. | Accept. Do not parse `bashEditDiff` in v2.0.0. |
| 6.6 | Hit rate counts wrong-file opens; miss and unopened include answers read from the output (2.8). | Printed as a fixed sentence in every report. `requeried` share is in `--json`. |
| 6.7 | `over_use` by `named_file` is a guess about intent. | It applies only when no search was a hit (label order). Reported as "likely". Not a health measure. |
| 6.8 | A repo's own `CLAUDE.md` may carry Precision Protocol text that differs from the injected one (this repo does). `protocol_version` only covers the injected text. | Accept. Noted in the summary for the user. |
| 6.9 | Health ranges rest on 16 benchmark queries or on placeholders. | Provisional flag, Wilson verdicts, `min_samples` 50. Replace from WSL2 dogfood data in the next release. |
| 6.10 | The tuning benchmark favours the incumbent. | Keep. Printed in the output. |
| 6.11 | Async hooks can log events slightly out of order; in `-p` mode the last events can be lost. | Order by `ts`. Windows are 30 s and 120 s wide. Accept headless loss. |
| 6.12 | Queries and patterns can contain secrets (2.10). | Stated, not solved. 0600 files, never leave the machine. |
| 6.13 | `git status` for `index.dirty` can be slow on very large repos. | Timeout 2 s, null on timeout, and it runs after the response. |
| 6.14 | The daemon drops a search record if the log lock is busy for 200 ms. | One line in `daemon.log`. Expected to be very rare (appends take well under 1 ms). |

## 7. Implementation plan

Ordered so that step 9 ships alone and is useful alone (it produces the data). Step 10
depends on 9. Step 11 depends on 10.

### 7.0 Shared interfaces (all three steps must agree on these)

| Interface | Defined in | Owner | Used by |
|---|---|---|---|
| Prerequisites: exec-form hooks, Python 3.9 imports | 0.2 | PR #49 | 9, 10, 11 |
| Event schema v2, all five types | 2.6 | 9 | 10, 11 |
| `usagelog.append(event, block=True)`, `usagelog.read_events(days=None) -> (events: list of dict, skipped: int)`, `usagelog.secure_dirs()`, `usagelog.capture_enabled()`, `SCHEMA_VERSION` | 2.5 | 9 | 9, 10, 11 |
| `paths.sessions_dir()`, `paths.usage_log_path()`, `paths.usage_lock_path()` | 2.3, 2.5 | 9 | 9, 10 |
| Session state file | 2.3 | 9 | 9 only |
| `RepoIndex.search(..., trace=None)` and the trace keys | 2.6 | 9 | 10 (`cmd_replay`), 11 |
| `index_meta.json` | 2.6 | 9 | 9 |
| Daemon `replay` request and response | 4.7 | 10 | 10, 11, `eval/unit.py` |
| `insights.build_tasks`, `join_searches`, `build_episodes`, and the term definitions of 2.7 and 2.8 | 4.2 | 10 | 10, 11 |
| `engine/health_ranges.json` | 4.5 | 10 | 10 |
| Registry `bm25`, `search.bm25_weight`, `search.tuned`; `Resolved.bm25_weight`; `registry.set_search_settings`, `reset_search_settings`, `valid_weight`, `worktree_paths` | 5.5 | 11 | 11 |
| `settings.bm25_weight` in the `search` record | 2.6 | 9 writes `1.0`, 11 writes the effective value | 10, 11 |

### Step 9: capture

| File | Change |
|---|---|
| `engine/paths.py` | Add `sessions_dir()`, `usage_log_path()`, `usage_lock_path()`. |
| `engine/usagelog.py` (new, stdlib) | `SCHEMA_VERSION = 2`, `ROTATE_BYTES`, `KEEP`, `now_ts()`, `append`, `read_events`, `secure_dirs`, `capture_enabled`. Section 2.5. |
| `engine/capture.py` (new, stdlib) | `main()` for `python3 -m engine.capture`; `session_started(payload, claude_pid, protocol_text)`; `session_ended(payload, claude_pid)`; helpers `bash_segments(command, cwd, root) -> (kind, segments)`, `is_synthetic(prompt)`, `named_file(prompt, cwd, root)`, `edit_lines(tool_name, tool_input, tool_response)`, `rel_path(path, root)`, `clean_pattern(s, root)`; `SYNTHETIC_TAGS`. Sections 2.2 to 2.6. |
| `hooks/capture.sh` (new, executable) | Exactly as in 2.2. |
| `hooks/hooks.json` | As in 2.1. |
| `hooks/session_start.sh` | After the registry and venv checks and before the watch call: `capture.session_started(...)` inside `try/except Exception: pass`. It writes the state entry, appends the `CLAUDE_ENV_FILE` export, logs `session_start`, calls `secure_dirs`, removes dead state files. |
| `hooks/session_end.sh` | First thing after parsing stdin: `capture.session_ended(...)` inside `try/except`, before the existing `registered` check. |
| `engine/repo_index.py` | `search(..., trace=None)` and `_search` filling `trace`; add `"distances"` to the query `include`; `_index` writes `index_meta.json`. |
| `engine/daemon.py` | `cmd_search` passes a `trace` dict and hands the record to a post-response logging path that adds `index.head`, `index.dirty`, `index.pending` and calls `usagelog.append(event, block=False)`; logs `no_results`, `empty`, `index_error`; reads build version and commit once in `Daemon.__init__`; `secure_dirs()` at start. Remove `_log_search` and `LOG_ROTATE_BYTES`. |
| `engine/cli.py` | `cmd_search` sends the session id hint of 2.4 (`None` when unset). |
| `engine/client.py` | `search(..., session_id=None)`. |
| `README.md` | Short "What is recorded" section: the field classes of 2.10 including the "not guaranteed" paragraph, the log path, the off switch, how to delete, minimum Claude Code version. |
| CI 3.9 import check | Add `engine.usagelog`, `engine.capture`. |

Tests (in `tests/engine/`):

- `test_usagelog.py`: append writes one line; **permissions**: a pre-existing 0644 log
  becomes 0600 after one append, rotated files are 0600, `secure_dirs` makes home, `logs/`,
  `state/`, `state/sessions/` 0700; rotation keeps at most `KEEP` files and loses no line;
  8 processes appending 200 lines each give 1,600 parseable lines; `block=False` drops the
  record and returns within 300 ms while another process holds the lock; `read_events` skips
  v1 and corrupt lines and reports the count; `read_events` during a concurrent rotation
  neither raises nor yields a line twice; `capture: false` disables.
- `test_capture.py`:
  - one stdin fixture per tool, built from the observed key sets of 0.1, gives the exact
    event of 2.6; path rule; outside-repo path is null with the flag; PostToolUseFailure
    gives `ok: false`.
  - **C1 Bash scenarios**, each asserting the stored `kind` and `segments` and that the
    secret or absolute path appears nowhere under `CODE_SEARCH_HOME`: the seven examples at
    the end of 2.6, plus `rg -n pattern src/`, `grep -e pat file`, `git grep foo`,
    `find . -name "*.py"`, a command with `$(...)`, a command with a heredoc, an unbalanced
    quote, `q=x; code-search search "$q"` (pattern null), `a | grep foo` (piped-into, not
    stored), `sed -i s/a/b/ f` (other);
    `code-search search "daemon idle" 2>&1 | head` stores pattern `daemon idle`;
    `grep foo src 2>/dev/null` stores pattern `foo` and no `/dev/null`; `git grep foo` stores
    pattern `foo`, not `grep`; every stored segment has the right `type`.
  - pattern rule: absolute in-repo glob becomes relative, absolute outside-repo becomes `<abs>`.
  - `is_synthetic`: `<agent-message from="x">`, `<task-notification>`, leading whitespace, a
    normal prompt starting with `<div>`.
  - `named_file`: in-repo path, basename, none, `@file` mention, `/etc/hosts` is not a hit
    and is not stat'ed, null when synthetic.
  - **prompt text appears nowhere under `CODE_SEARCH_HOME`** after a UserPromptSubmit run
    (grep the tree for a canary), for a user prompt and for a synthetic prompt.
  - edit lines: the observed patch (`x,y,x` to `x,z,x`) gives 2 to 2, not 1 to 3; a
    multi-hunk patch; a pure deletion; Write create gives `whole` and `created: true`; Edit
    with no `tool_response` falls back to `scan`; `tool_response` as a string or a dict
    without known keys never raises; no `originalFile` or `content` bytes reach the log.
  - state: `session_id` not in the state file logs nothing; two sessions in one pid file
    both capture; `session_ended` removes only its own entry and deletes the file when
    empty; a `cwd` in a non-enabled repo logs nothing.
- `test_hooks.sh` additions:
  1. every hook entry in `hooks/hooks.json` has an `"args"` list (python one-liner);
  2. gate miss: with no state file, `capture.sh` exits 0, prints nothing, creates no file,
     and does not start python (a fake `python3` first on `PATH` writes a sentinel);
  3. 50 gate-miss calls finish in under 1 s;
  4. after `session_start.sh` in an enabled repo the state file for the caller pid has the
     session entry and a `session_start` event is logged, **also when the watch fails**
     (daemon unavailable);
  5. `capture.sh` spawned directly (no shell) by that same parent appends a `tool` event;
  6. **`sh -c` invocation**: `sh -c "$ROOT/hooks/capture.sh"` from the same parent exits 0
     and prints nothing, whether or not it logs (dash does not exec, bash-as-sh does). This
     pins that shell form never errors and documents why exec form is required;
  7. `session_end.sh` removes the entry and logs `session_end`; a second session id in the
     file survives;
  8. `CLAUDE_ENV_FILE` receives the export line; an invalid `session_id` writes nothing;
  9. `bash -n hooks/capture.sh`, and it contains no `[[`, no `declare`, no `<(`.
- `test_repo_index.py` additions: `trace` candidates are in fused order with ranks 1..n,
  `returned` matches `n_results`, `sem_dist` is non-decreasing over `sem_rank`; with BM25 the
  BM25 fields are set and the list is not truncated at `--top 10`; the return value is
  unchanged with and without `trace`; `index_meta.json` is written with `indexed_at`.
- `test_daemon.py` additions: a search writes one v2 `search` record with `settings`,
  `index` (all six fields), `build`, candidates and `block` values consistent with the
  printed results; zero results gives `status: "no_results"`; `session_id` null is stored as
  null; the response is sent before the record is written (a slow fake `git` does not delay
  the response); `capture: false` writes nothing.

### Step 10: insights, health check, episode review

| File | Change |
|---|---|
| `engine/insights.py` (new, stdlib) | Constants of 2.8; `build_tasks`, `join_searches`, `build_episodes`, `wilson(k, n)`, `build_report(events, ranges, replay=None)`, `render_text`, `render_json`, `render_episodes`, `ALLOWED_WORDS`, `_label`. |
| `engine/health_ranges.json` (new) | As in 4.5. |
| `engine/daemon.py` | `cmd_replay` (4.7). |
| `engine/repo_index.py` | `_replay_bm25` cache and its builder, used only by replay; cleared in `invalidate_caches`. |
| `engine/cli.py` | `insights` subcommand with the flags and error path of 4.1. |
| `eval/unit.py` | Repair `run_unit_eval` to use `replay` (4.5). |
| `commands/code-search.md` | Add `insights` to the argument hint. |
| `README.md` | "Is it working?" section: `insights`, the health check, `--episodes` and its local-only rule. |
| CI 3.9 import check | Add `engine.insights`. |

Build order inside the step, so the cut line works: (a) task and episode model, measures,
health check with placeholder ranges, capture check, contract tests; (b) `cmd_replay`,
findings that use replay, `under_use`, eval repair and range seeding; (c) `--episodes`.

Tests:

- `test_insights.py`, synthetic event streams, one per rule:
  - **C2 observed sequence**: user prompt (id A), main Bash (A), subagent Bash (A,
    `agent_id`), synthetic prompt (id B), main Edit (B), SessionEnd (unknown id) gives one
    task and one episode with `calls_to_first_edit` 2;
  - `prompt_id` assignment and the time fallback give the same tasks; events before the
    first user prompt;
  - merge rule: locate-only task followed by an edit-first task is one episode; not merged
    when the second task locates first; at most two tasks;
  - join: time window, session equality when both ids exist, pattern preference, two search
    segments in one attempt, variable query joins by time, env-hint fallback, unattributed
    excluded;
  - **C3**: a search attempt with no record sets `search_unavailable` and the episode is
    `unclear`, excluded from skip, under-use and over-use; `no_results` is a miss; `empty`
    and `index_error` records are not scored searches;
  - hit; no credit for a path read before the search; strongest hit by line overlap; edit in
    a returned file outside the chunk is a hit only; `hit_rank` with `rank_basis` `lines`
    and `file`; top-result hit; `cat file` segment counts as an open, `ls file` and `wc -l file` do not;
  - miss (a) within 30 s with unrelated terms; (a) at 60 s with a shared token; no miss at
    60 s with unrelated terms; miss (b); miss (c); unopened; hit plus miss never exceeds the
    search count;
  - each label in the order of 2.8, including "prompt named a file, search hit" is `good_use`
    with `prompt_named_file` set; each `unclear` reason;
  - thrash needs 3 distinct patterns; `under_use` needs a confirming replay, is not given
    for a `created` first edit, and uses only thrash patterns as queries;
  - replay unavailable: thrash episodes are `unclear`, the under-use rate is absent and the
    text says "not evaluated";
  - one `session_id` with two `session_start` events counts as one session; protocol version
    comes from the latest earlier one;
  - measures match hand-computed values; findings appear only at their sample thresholds.
- `test_insights_contract.py`: the canary test, the **corrupted-log canary test** and the
  vocabulary test of 4.4, text and `--json`, with and without replay; a forced exception
  inside `build_report` prints only the fixed sentence and exits 1.
- `test_health.py`: range file shape (three measures, bounds in `[0, 1]` or null, at least
  one bound each, `min_samples` 50); `wilson` against known values; verdicts `ok`,
  `borderline`, `OUT OF RANGE (low)`, `OUT OF RANGE (high)`, `outside provisional range`,
  not enough data; skip rate printed with no verdict; summary line counts (only `ok` is in
  range; all misses with provisional ranges gives 0 of 3); provisional note printed.
- `test_episodes.py`: LOCAL ONLY line first and last; only failed and unclear labels shown;
  `--limit` respected.
- `test_daemon.py` additions: `replay` returns ranked candidates without text, writes
  nothing to the usage log, never registers or queues; BM25 replay without a corpus file
  writes no file in the index dir and leaves `_bm25` unset, so a following `--bm25` search
  has `bm25_active: false`; above the chunk cap the answer is `bm25_unavailable`.
- Add `insights` to the step 4 blocked-network test.
- `tests/eval/test_unit.py`: update for the repaired `run_unit_eval` (daemon call mocked).

### Step 11: replay tuning

| File | Change |
|---|---|
| `engine/tune.py` (new, stdlib) | Constants of 5.4; `build_benchmark(episodes, family_id, root, incumbent)`, `evidence_gap(items)`, `score(item, cands)`, `evaluate(items, incumbent, replay)`, `bootstrap_ci(items, a, b, alpha)`, `choose(results)`, `render`. |
| `engine/repo_index.py` | `_rrf_merge(..., bm25_weight=1.0)`; `search(..., bm25_weight=1.0)` passed through. |
| `engine/registry.py` | `Resolved.bm25_weight`; `valid_weight`; `set_search_settings(...)`, `reset_search_settings(root)`, `worktree_paths(family_id)`; `resolve` reads `fam["search"]` and takes only `true` for `bm25`. |
| `engine/daemon.py` | Effective settings in `cmd_search`; `_on_repo_change` and the index job use the resolved `bm25`; `cmd_replay` accepts `bm25_weight` and refuses a bad one. |
| `engine/cli.py` | `tune` subcommand with the error path of 4.1. |
| `commands/code-search.md`, `README.md` | Document `tune`. |
| CI 3.9 import check | Add `engine.tune`. |

Tests:

- `test_tune.py`: benchmark targets (first edit wins over credited opens; dropped when the
  target is gone; de-duplication); scoring against a fake replay; below minimum data prints
  the message and `--apply` writes nothing; sessions counted by distinct `session_id`; a
  challenger with a large consistent gain wins; a challenger with a gain under 0.03, or a
  bootstrap interval crossing 0, or a lower hit rate does not; **bootstrap by session**: ten
  items from one session do not produce a winner that ten items from ten sessions would;
  the corrected level, the leave-largest-session-out rule, the 40% share rule, and the
  noise test of 5.4; items made under other settings (hits and misses) are left out and
  counted, with a simulation of a log made entirely under another setting;
  tie-breaks; `bm25_unavailable` keeps the incumbent; output has `result count: not evaluated`;
  **without `--apply` the registry file bytes, the index dir listing and the usage log are
  unchanged**; `--apply` writes exactly the keys of 5.5 including `previous`, prints the
  previous values, and touches no other family; canary test on the output; forced exception
  prints only the fixed sentence.
- `test_registry.py` additions: `set_search_settings` round trip; `resolve` defaults when
  `search` is absent.
- `test_repo_index.py` additions: `bm25_weight` 1.0 reproduces today's order; a large weight
  moves a BM25-only chunk up.
- `test_daemon.py` additions: effective `use_bm25` (flag or registry); after the registry
  `bm25` flips to true, the next file-change reindex runs with `bm25=True`.
- Add `tune` to the step 4 blocked-network test.

### Cut line

From the plan: if time runs short, cut from the end.

1. First cut: **step 11** (`tune`) entirely. Nothing else depends on it.
2. Second cut: **`insights --episodes`** (step 10 c).
3. Third cut, only if forced: **step 10 (b)**. Then there is no `cmd_replay`, so: no BM25
   replay line, `under_use` is never confirmed (thrash episodes are `unclear` and the
   under-use line reads "not evaluated"), the eval repair does not happen, and the
   placeholder health ranges ship unchanged.
4. Never cut: capture (step 9) and step 10 (a), the health check.
