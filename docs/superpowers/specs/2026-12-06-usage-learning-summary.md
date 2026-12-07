# Usage learning: one-page summary

Written 2026-12-06 for the user, who was away when the spec was written. Full design:
`docs/superpowers/specs/2026-12-06-usage-learning-design.md`. No product code is in this PR.

## What gets captured (enabled repos only, all under `~/.code-search/logs/`)

- **Every search:** the query, the settings used (BM25, result count, `--all`), index and
  tool version, latency, and every candidate chunk with its rank and scores, including
  candidates that were not shown.
- **What Claude did around it:** each Read, Grep, Glob, Edit, Write and Bash call: tool name,
  repo-relative target, success or failure, and for edits the line range. Subagent calls are
  included and marked.
- **Per prompt:** one yes or no, "did the prompt name a file".
- **Per session:** start, end, model name, and a hash of the Precision Protocol text injected.

## What is never captured

Prompt text. File contents. Command output. Grep results. Edit strings. The text of Bash
commands that are not searches or lookups (builds, tests, git writes). Absolute paths,
hostname, username. Nothing is sent anywhere, and no command has an export option.

## The three commands

- `code-search insights`: turns the log into findings about the tool (miss rate by query
  style, where misses concentrate, under-use, over-use) plus a health check against expected
  ranges shipped in the repo. Its default output has no queries, paths or repo names. A test
  enforces that.
- `code-search insights --episodes`: failed and unclear episodes in full detail, for a Claude
  session on the same machine to read. Labelled local-only.
- `code-search tune`: replays logged queries against other settings and shows which wins.
  Changes nothing unless run with `--apply`, which writes the winner for that repo into the
  local registry.

## Decisions made on your behalf

1. **Observe only.** The old plan's warn and block phases are dropped. No hook ever
   interrupts or nudges Claude. Reason: you asked to learn first; nudges change the behaviour
   being measured.
2. **One log file, 100 MB cap, no age limit.** About ten rotated 10 MB files. Reason: the
   future rerank needs months of history; a size cap is simple and bounded.
3. **A repo that is not enabled costs about 2 ms per tool call and logs nothing.** The hook
   checks for one small state file before starting python. Sessions started outside an
   enabled repo are never captured, even if they later `cd` into one.
4. **Bash commands are stored only when they are searches or lookups** (`grep`, `rg`, `find`,
   `cat`, and similar). Everything else is counted but its text is dropped.
5. **Capture has an off switch:** `{"capture": false}` in `~/.code-search/config.json`.
6. **`disable --purge` does not scrub that repo's events from the log** in v2.0.0. Deleting
   the log files by hand is always safe.
7. **Health ranges start as loose placeholders** (hit rate at least 40%, top-result at least
   15%, miss rate at most 40%, skip rate at most 60%), tightened from the `eval/` cpython
   benchmark if it can be run before release, and marked provisional either way. The unit
   eval is currently broken by the central-install rewrite; step 10 repairs it.
8. **`tune` in v2.0.0 replays BM25 on or off, the BM25 fusion weight, and result count.**
   Chunk merging does not change what is returned, and chunk size needs a re-index, so
   neither is tuned. A challenger must beat the current settings by a clear margin on at
   least 50 logged queries from 10 sessions.
9. **`tune --apply` makes a repo's BM25 setting actually apply to searches.** See the first
   item below.

## What you should look at

- **A bug-shaped surprise:** today `code-search enable --bm25` builds the BM25 corpus, but
  searches ignore it unless every search also passes `--bm25`. Step 11 fixes this as part of
  tuning. If step 11 is cut, this stays as it is.
- **Results are printed in path order, not relevance order.** The log records the true rank.
  Worth knowing when you read results yourself.
- **Section 2.10 of the spec (privacy table)**, especially for the work Mac: queries, paths
  and grep patterns do sit in a local log there. They never leave it by design.
- **Section 6 (open questions).** Each has a default the implementers will follow unless you
  say otherwise. The ones most worth your opinion: 6.4 (purge), 6.1 (how the hook gate finds
  its session), 6.9 (this repo's own `CLAUDE.md` protocol text is not versioned by capture).
- **The cut line:** if time runs out, `tune` goes first, then `--episodes`. Capture and the
  health check are kept.
