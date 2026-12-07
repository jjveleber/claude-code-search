# v2.0.0: central install

Draft. Not released yet: the tag and the GitHub release are made by the maintainer.

## Breaking change: the per-repo install is gone

v1 copied five scripts, a virtualenv and hook entries into every repo. v2 is a Claude Code
plugin with one central install under `~/.code-search`. Nothing is written into your repos.

What stops working:

- `install.sh`, and the per-repo scripts `search_code.py`, `index_project.py`,
  `watch_index.py`, `chunker.py` and `search_server.py`. Searching is now
  `code-search search "<query>"`.
- The per-repo `.venv-code-search` and `chroma_db/`. The venv, the indexes, the registry and
  the logs live under `~/.code-search`.
- The v1 hook entries in `.claude/settings.local.json` and the Precision Protocol block in
  `.claude/CLAUDE.md`. The plugin's own hooks replace them.

How to upgrade a v1 repo: load the plugin, then run `/code-search enable` in the repo. It
detects the old install, stops leftover processes, moves untracked v1 files to
`~/.code-search/trash/` (kept 30 days, not deleted), removes the old hook entries and
`.gitignore` lines, and builds a fresh index. Git-tracked copies of the old scripts are
listed, not touched: remove them with `git rm`.

**Check `.claude/CLAUDE.md` before you migrate.** Known issue
[#52](https://github.com/jjveleber/claude-code-search/issues/52): if the v1 Precision
Protocol block is not followed by another `## ` heading, the cleanup removes everything from
the block's heading to the end of the file, including your own text below it. Move your text
above the block, or delete the block by hand, before running `enable`.

Other behaviour changes on upgrade:

- A repo enabled with `--bm25` searches with BM25 by default. No per-search flag is needed.
- Enabled repos get a local usage log (see below). It can be turned off.
- `code-search setup` needs Python 3.10, 3.11 or 3.12 for the central venv. The command and
  the hooks themselves run on the plain `python3`, 3.9 or newer.
- Hooks use the exec form (`args`), so a Claude Code version that supports it is required.
  Checked on Claude Code 2.1.337.

## New

- **Central daemon.** One daemon per user serves every enabled repo over a Unix socket,
  watches files, and keeps indexes current. Git worktrees of an enabled repo are enabled
  automatically, seeded from the main worktree's index.
- **One embedding model for all languages**: `nomic-ai/CodeRankEmbed`, pinned to an exact
  Hub commit and loaded from the local snapshot.
- **Local-only guarantee.** The network is used for `pip install` during `setup` and for the
  first model download, and for nothing else. Once the model is cached the daemon runs in
  offline mode. No Hugging Face token is sent, even when `HF_TOKEN` is set. A test runs
  indexing and search with network sockets blocked. See "Network use" in the README.
- **GPU on WSL2 with AMD.** `setup` installs the ROCm build of torch when `/dev/dxg` exists
  and `rocminfo` lists a GPU. Verified on a Radeon RX 7900 XT: the first index of this repo
  takes 15 s, against 167 s on CPU.
- **`code-search doctor`.** Checks the registry, the venv, the daemon, the compute device the
  model really loaded on, the model cache, the file watcher and a test search.
- **Usage log** (`~/.code-search/logs/search_usage.jsonl`, enabled repos only, local only).
  Records searches with their candidates, and which tools Claude used around them. Never
  recorded: prompt text, file contents, raw shell commands, command output. Turn it off with
  `{"capture": false}` in `~/.code-search/config.json`. See "What is recorded" in the README
  for the exact list, including what is not guaranteed (a query or grep pattern is stored as
  Claude wrote it).
- **`code-search insights`.** Reads the usage log and reports whether search is working on
  this machine: hit rate, top-result hit rate and miss rate against expected ranges, findings
  with likely causes, and a capture check. The default report holds counts, rates and fixed
  labels only: no query, path or repo name. `--episodes` shows failed and unclear episodes in
  full, for local reading only.
- **`code-search tune`.** Replays your past searches under BM25 off and BM25 on (fusion
  weight 0.5, 1.0, 2.0) and proposes a setting only when the evidence is there. Nothing
  changes without `--apply`; `--reset` goes back.
- **CI** on `ubuntu-latest` and `macos-15`, with a real install on every run and the command
  line and hooks also checked under Python 3.9.

## Fixed

- The file watcher missed renames, moves and directory deletes (#28).

## Known limits

- The health ranges in `insights` are provisional: they come from a 16-prompt benchmark, not
  from real use. Three measures are judged; skip rate is shown without a verdict.
- `tune` is cautious by design. For a small real gain at 60 to 100 logged queries, "not
  enough evidence" is the usual answer. On pure noise it proposes a winner in about 2.5% of
  runs, up to about 5% when a few sessions hold most of the queries. Right after a settings
  change it has too little data for a while.
- `insights` under-use is an upper bound: replay runs against today's index.
- macOS: tests pass on `macos-15` runners, where the model loads on CPU. MPS is untested.
  NVIDIA CUDA and native-Linux AMD are untested.
- The capture hooks were tested with recorded hook payloads and a driver script, not yet in
  long real sessions. `/clear` and context compaction are not probed.
- The integration eval in `eval/` is not ported to v2. The unit eval works.
- Migration issue #52 (above).
- Keep `~/.code-search` out of dotfile sync and backups: it holds the venv, the index of your
  code and the usage log.

## Install

```bash
claude --plugin-dir /path/to/claude-code-search
code-search setup          # several GB on first run
/code-search enable        # in each repo you want indexed
code-search doctor         # check it works
```
