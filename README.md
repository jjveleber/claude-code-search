# code-search

Semantic code search for Claude Code. Install once as a plugin: Claude can then find relevant code by natural language query instead of grep/glob, in any repo you enable.

## Prerequisites

- Python 3.10, 3.11 or 3.12 on `PATH` (for example `python3.12`). `code-search setup` builds the venv with the running `python3` if it is in that range, otherwise with the newest `python3.12`, `python3.11` or `python3.10` it finds. Python 3.13 and newer are not supported yet (a dependency has no wheels for them).
- The `code-search` command and the session hooks themselves run under the plain `python3` on `PATH`, which may be older: Python 3.9 (the stock macOS `python3`) is enough for them.
- A Claude Code version that supports exec-form hooks (a hook entry with an `args` array, which this plugin's `hooks/hooks.json` uses). Checked on Claude Code 2.1.337.
- A git repository (the indexer uses `git ls-files`)

## Install

Install the plugin (loads it for the current Claude Code session):

```bash
claude --plugin-dir /path/to/claude-code-search
```

This works today from a local clone. A marketplace listing (`/plugin marketplace add ...` + `/plugin install code-search@...`) is the intended distribution route once this repo publishes a `.claude-plugin/marketplace.json` catalog (not yet available).

Once the plugin is loaded, bootstrap the central venv:

```bash
code-search setup
```

This installs the shared dependencies (chromadb, sentence-transformers/torch, watchdog, etc.) into `~/.code-search/venv`: several GB on first run, so expect it to take a few minutes. You can skip this step and let the first `code-search enable` run it for you instead.

Then, per repo you want indexed:

```bash
/code-search enable
```

This registers the repo centrally and queues the first index build. Nothing is written into the repo itself.

## GPU acceleration

Embedding runs on a GPU when the torch build in the central venv can use one, otherwise on CPU. `code-search setup` picks the torch build for the machine:

| Machine | torch build | Device | Status |
|---|---|---|---|
| WSL2 with an AMD GPU and ROCm installed | ROCm (`torch==2.11.0+rocm7.2`) | the AMD GPU | verified (RX 7900 XT) |
| macOS (Apple Silicon) | default | MPS expected | untested |
| Linux or WSL2 with an NVIDIA GPU | default | CUDA expected | untested |
| native Linux with an AMD GPU | default | CPU | the ROCm build is not selected here yet |
| anything else | default | CPU | |

**AMD GPU on WSL2.** `setup` installs the ROCm build of torch only when `/dev/dxg` exists and `HSA_ENABLE_DXG_DETECTION=1 rocminfo` exits 0 and lists a GPU (a line like `Name: gfx1100`). ROCm itself is a system prerequisite: `setup` never runs `sudo` and never installs system packages.

The one configuration verified is Ubuntu 24.04.2 LTS (noble) on WSL2 with an AMD Radeon RX 7900 XT, ROCm 7.2. These are the commands that were run on that machine (from its apt history), with `amdgpu-install_7.2.70200-1_all.deb` downloaded from AMD's repository (`https://repo.radeon.com/amdgpu-install/7.2/ubuntu/noble/`) into the current directory:

```bash
sudo apt install -y ./amdgpu-install_7.2.70200-1_all.deb
sudo apt-get install -y rocm hsa-runtime-rocr4wsl-amdgpu
```

`hsa-runtime-rocr4wsl-amdgpu` is the WSL runtime that lets `rocminfo` see the GPU. Any other setup (another Ubuntu release, distro, GPU or ROCm version) is untested: follow AMD's [ROCm on WSL documentation](https://rocm.docs.amd.com/projects/radeon-ryzen/en/latest/docs/install/installryz/wsl/howto_wsl.html).

Then check that `HSA_ENABLE_DXG_DETECTION=1 rocminfo` shows your GPU, and run `code-search setup`. If the venv was already built with the default torch, `setup` rebuilds it with the ROCm build (a download of about 6 GB). Only an explicit `code-search setup` switches builds: `enable` and normal use never trigger that rebuild on their own. Without usable ROCm, `setup` installs the default torch. A venv built with the ROCm build stays on it across later rebuilds (it also runs on CPU); to go back to the default build, delete `~/.code-search/venv` and run `code-search setup`.

## Usage

```bash
code-search search "database connection"
```

Returns the top 5 most relevant code chunks with file paths and line numbers.

| Flag | Description |
|---|---|
| `--top N` | Return top N results (default: 5) |
| `--bm25` | Use BM25 hybrid ranking for this search (requires the repo enabled with `--bm25`, where it is already the default) |
| `--all` | Include documentation and generated files in results (default: prod and test only) |

A `SessionStart` hook handles the rest automatically: it registers/watches the current repo with the central daemon, triggers a catch-up incremental index if files changed since last session, and injects the Precision Protocol (the "search before grep" rule) into context. There is nothing to start or stop manually.

**Git worktrees** are auto-enabled: the first session in a worktree of an already-enabled repo registers that worktree with its own index, seeded by cloning the main worktree's index and then catch-up indexing, so it's ready in seconds instead of a full rebuild.

**BM25 hybrid search** is opt-in per repo. Enable it at registration time:

```bash
/code-search enable --bm25
```

Searches in that repo then use Reciprocal Rank Fusion to merge semantic and keyword results. In a repo enabled without it, `--bm25` at query time has no effect until the keyword corpus exists. `code-search tune` (below) can measure on your own usage whether BM25 helps, and turn it on or off.

**Health check.** `code-search doctor` reports pass, fail or skip for each component as it is checked: the registry, the venv, the daemon, the compute device the model actually loaded on, the model cache (the pinned snapshot, as the daemon sees it), the file watcher, and a test search (the last two only inside an enabled repo). `code-search doctor --json` prints the same report with full detail. It exits non-zero when a component fails. The report is printed locally and sent nowhere.

Doctor is not read-only. It starts the daemon if it is not running, and it loads the model into the daemon, which on a machine that has never loaded it means the one-time model download. Inside an enabled repo it also registers a temporary watch (which queues a catch-up index) and removes it before exiting. The test search is not written to the search usage log. A run can take a few minutes when the model has to load or download.

## Data

Everything the tool owns lives under `~/.code-search` (override with `CODE_SEARCH_HOME`): the shared venv, the repo registry, per-repo/per-worktree indexes, daemon state, and logs. Enabled repos are otherwise untouched: no files, no `.gitignore` edits, no local settings.

> **Keep `~/.code-search` out of dotfile sync and backups.** If you sync your home directory (chezmoi, a dotfiles repo, a cloud drive) or back it up (Time Machine, a backup agent), exclude `~/.code-search`. It holds multi-gigabyte venvs and machine-local indexes and sockets that should not travel between machines. It also holds the index of your code and the usage log (search queries and file paths, see below), which are meant to stay on this machine only.

## What is recorded

For enabled repos the tool keeps a local usage log, `~/.code-search/logs/search_usage.jsonl`, so you can later check whether search is working as expected on this machine. It is written by the daemon (one record per search) and by hooks (session start and end, each prompt, and each `Bash`, `Read`, `Grep`, `Glob`, `Edit`, `Write`, `MultiEdit` and `NotebookEdit` call). Sessions in repos that are not enabled are not logged at all. Nothing in the log is ever sent anywhere, and no command exports it.

What the log holds:

- **Repo content:** search queries; the paths and chunk ids of search candidates; the path a tool was pointed at; `Grep` and `Glob` patterns; and, for `Bash`, only the query of a `code-search search`, the pattern of a `grep` or `find` style command, and the in-repo paths such commands and `cat`, `head`, `ls` and the like were given. Paths are stored relative to the repo root.
- **Identifiers:** hashes of the repo path, the first 16 hex digits of chunk content hashes, the repo's `HEAD` commit, and the session, prompt, agent, tool-call and search ids.
- **Content-free facts:** timestamps, settings, ranks, scores, line numbers, file types, durations, success flags, tool names, whether a prompt named a file of the repo (yes or no), and the plugin and protocol versions.

Never recorded: prompt text; file contents and edit strings; command output and other tool results; chunk text; the transcript or its path; the hostname; raw `Bash` commands and any of their arguments beyond those listed above; a path outside the repo in a field that holds a path (it is stored as null). A `grep`, `Glob` or `find` pattern that is, as a whole, an absolute path, a `~` path or a `..` path leading out of the repo is stored as `<abs>`; so is every whitespace-separated term of a search query that starts with `/`, `~` or `..`. A `Bash` command that contains `$(`, a backtick, `<<`, `$'` or `$"` is recorded only as "a search ran" or "something else ran", with no pattern and no paths.

Not guaranteed: search queries and `grep`, `Glob` and `find` patterns are stored as Claude wrote them. If Claude searches or greps for a secret, or writes a home directory path in the middle of a regex, that string is in the log (only a pattern or query term that begins with the path is replaced). The exposure is the same as shell history: the files are mode 0600 under 0700 directories and never leave the machine.

The log rotates at 10 MiB and keeps nine old files (about 100 MiB in all). To turn recording off, put `{"capture": false}` in `~/.code-search/config.json`; it takes effect at once, for searches and for hooks, also in sessions that are already running. `code-search disable` stops recording for that repo the same way. To delete what was recorded, remove `~/.code-search/logs/search_usage.jsonl*` at any time; that is always safe. `code-search disable --purge` does not remove a repo's events from the log. When a hook fails, it adds one line to `~/.code-search/logs/capture_errors.log`: the time, the exception type and the code location, never the message or any payload. That file stops growing at a fixed size and is also safe to delete.

The hooks need a Claude Code version with exec-form hooks (see Prerequisites). Checked on Claude Code 2.1.337.

## Is it working?

`code-search insights` reads the usage log and reports how search is doing on this machine. It is about the tool, not about your code: the report holds counts, rates and fixed labels only. It never shows a query, a file path, a repo name, a pattern or an id.

```bash
code-search insights              # everything in the log, last 30 days
code-search insights --repo       # only the repo of the current directory
code-search insights --days 7     # 1 to 3650; a rolling window, dates are UTC
code-search insights --json       # the same report as one JSON object
code-search insights --no-replay  # do not ask the daemon to re-run queries
```

What it prints:

- **Health check.** Hit rate (a returned file was opened or edited), top-result hit rate, and miss rate (Claude searched again, grepped for the same term, or edited a file the search did not return), each compared with the expected range shipped in `engine/health_ranges.json`. A measure is `ok`, `borderline` (outside the range, but too few searches to be sure), or `OUT OF RANGE`. Below 50 scored searches it says `not enough data` and judges nothing. The ranges are provisional in v2.0.0: they come from a 16-prompt benchmark, not from real use. While they are provisional, a value outside its range says `outside provisional range` (never `borderline` or `OUT OF RANGE`), and the summary line reads `Provisional ranges: N of M measures inside`, counting only `ok`. Skip rate (Claude located code without searching) is shown without a verdict.
- **Findings**, each with a likely cause, once there is enough data for it: miss rate for identifier-style against natural-language queries, where misses concentrate (by language and file type), how often the top result was passed over, under-use (several greps with changing terms where a search would have found the edited file), likely over-use, and the median number of locating calls before the first edit.
- **Capture check.** Whether hook events and search records are arriving and can be tied together.

How to read it: hit rate counts opening a returned file even when it was the wrong one, and misses and unopened results include answers Claude read straight from the search output. An episode that cannot be judged is labelled `unclear` and is never counted as a failure.

The report uses every event in the log for the window, also from repos that were disabled or removed since. When there are such events, one line says how many.

For the under-use check and the BM25 comparison, `insights` asks the daemon to run logged queries again (`replay`) when a daemon is already running. It never starts one, and replay writes nothing to disk. Replay does have two effects on a running daemon: an idle daemon loads its embedding model for it, and for the BM25 comparison on an index built without BM25 the daemon holds a BM25 index in memory (up to 20,000 chunks, a few hundred MB at that size) until about a minute after the last replay. Replay is limited to 200 queries of each kind, 30 seconds per query and 120 seconds per run; the report says when a limit cut it short, and when the daemon was still warming up ("run again"). Without a daemon the under-use line reads "not evaluated (replay unavailable)" and the BM25 line is left out. `--no-replay` skips all of this.

`insights` is read-only and local. It opens no network connection, creates and writes no file, and has no export option.

**Episode review.** `code-search insights --episodes` (with `--repo`, `--days N`, `--limit N`, default 20) prints the failed and unclear episodes in full: each query, each returned file, and what Claude did next. It is the one view that shows queries and file paths. It is meant for you, or a Claude session on the same machine, to read and work out why an episode went wrong. Its first and last lines say so: the output is for local use only and must not be copied off the machine. Text from the log is printed quoted and escaped, so nothing in it can act on the terminal.

## Tuning from your own usage

`code-search tune` checks, for the repo of the current directory, whether another ranking setting would have served your past searches better. It builds a private benchmark from the usage log: each logged search, paired with the file Claude went on to edit or open. It then asks the running daemon to run those queries again (`replay`) under four settings: BM25 off, and BM25 on with a fusion weight of 0.5, 1.0 or 2.0.

```bash
code-search tune            # propose only: changes nothing
code-search tune --apply    # adopt the winner for this repo, if there is one
code-search tune --reset    # go back to the settings from before tuning
code-search tune --days 30  # use the last 30 days of the log (default 90)
```

It only proposes. A setting is named the winner only when the evidence is there:

- at least 50 queries from at least 20 sessions, with no single session supplying more than 40% of them;
- a gain of at least 0.03 in mean reciprocal rank, and no drop in the share of queries whose target is returned;
- the gain stays above zero when the largest session is left out;
- an interval for the gain that stays above zero. It is resampled by session, and because the best of several settings is picked, it is wider than a plain 95% interval (the 2.5% level is divided by the number of settings compared). The output labels it "adjusted for N settings".

Otherwise it says there is not enough data or not enough evidence, and proposes nothing.

Two limits of such a rule. On pure noise it still proposes a winner now and then: in simulation about 2.5% of runs with balanced sessions, up to about 5% when a few sessions hold most of the queries. And it often misses a small real gain: for a true gain of about +0.05 to +0.10 MRR at 60 to 100 queries, "not enough evidence" is the usual answer. It means the gain was not shown, not that there is no difference. More logged searches make the answer sharper.

How to read it:

- Only searches that ran under the current settings count. The rest are left out and counted ("searches left out: made under different settings"). A file that a past search returned favours the setting that search ran under; a file it did not return is in the log only because that setting missed, which favours the settings least like it. This matters after `--apply` or `--reset`, and for searches run with `--bm25`. So right after a change there is too little data for a while.
- The first note in the output gives two counts: queries scored on a file the current settings returned (these favour the current settings), and queries scored on a file edited after a search that did not return it (these count against the current settings).
- Every setting, the current one included, is replayed against the index as it is today, not as it was when each search ran. Files changed since then can move the numbers, and not every setting by the same amount. A file that the edit itself created is never used as a target.
- At most the newest 300 queries are replayed. A stored query in which a path was replaced by `<abs>`, or one longer than 4096 characters, is never replayed. A long run prints a progress count on stderr.
- Result count, chunk merging and chunk size are not tuned in this release.

`--apply` writes the winner into this repo's entry in `~/.code-search/registry.json` (`bm25`, `search.bm25_weight`, and `search.tuned` with the date, the numbers and the previous values) and prints the old and the new values. From then on every search in that repo uses them, and each search record logs the settings it used. When BM25 is turned on or off, a reindex is queued in every worktree of the repo: on, it builds the keyword corpus from the index; off, it removes the stored corpus so that it cannot go stale. It is an ordinary index run, so files changed since the last one are indexed as usual. If the daemon is not running, the output says so, and the reindex happens at the next session start (or run `code-search reindex`).

`--reset` puts back the values the repo had before tuning. Two things to know: it returns to the settings from before the first `--apply`, even if you ran `code-search enable --bm25` later (run that again after the reset if you want BM25 on). And a `search.bm25_weight` you set by hand in the registry, without a `tuned` record, is not restored: after a reset the weight is 1.0. A weight in the registry must be a number from 0.01 to 100; anything else counts as 1.0.

With BM25 off for a repo, `code-search search --bm25` has no keyword corpus to use and runs semantic-only, as in a repo that never had BM25.

Ctrl-C stops `tune` with one line and exit status 130. The line says whether anything was written.

The output holds numbers and setting names only: no query, no file path, no repo name. `tune` never starts the daemon (with enough data and no daemon it says so), opens no network connection, and replay writes nothing to the usage log.

## Network use

Your code, your queries, and the index never leave the machine. The tool uses the network for two things and nothing else:

1. **Installing dependencies.** `code-search setup` runs `pip install`, which downloads packages from PyPI (and, on WSL2 with an AMD GPU, the torch build from `download.pytorch.org`). `code-search enable` runs the same setup first when the central venv is missing or out of date, for example after an upgrade changes the requirements.
2. **Downloading the embedding model.** The first model load fetches `nomic-ai/CodeRankEmbed` (about 550 MB) from the Hugging Face Hub into the Hugging Face cache (`~/.cache/huggingface/hub` unless `HF_HUB_CACHE`, `HF_HOME` or `XDG_CACHE_HOME` says otherwise). No account token is sent, even when `HF_TOKEN` is set. If the download is interrupted, or the cached files are later removed, the next daemon start fetches what is missing.

Once the model is fully cached, everything runs offline:

- Each time the daemon starts it checks, on disk only, whether every file of the pinned model snapshot is present. If so, it sets `HF_HUB_OFFLINE=1` before any Hugging Face library is imported and loads the model straight from the snapshot directory, so it does not check in with the Hub. The one daemon process that performed a download is not in offline mode itself (it has no further reason to call the Hub); every later one is.
- `HF_HUB_DISABLE_TELEMETRY=1` is set for Hugging Face. ChromaDB is opened with `anonymized_telemetry=False`; the pinned ChromaDB 1.5.9 sends no telemetry either way (its telemetry client is an empty stub), so that setting is a safeguard against a future version, not what keeps it quiet today.
- The CLI, the hooks, and the daemon talk to each other over a Unix socket under `~/.code-search`. Nothing listens on a network port.

**Pinned model.** CodeRankEmbed ships its own Python model code, which is loaded with `trust_remote_code=True`. The model is pinned to one exact Hub commit (`3c4b60807d71f79b43f3c4363786d9493691f8b1`, in `engine/offline.py`). The tool resolves that commit's snapshot directory itself and loads the weights and the code from it, so both are fixed by the commit. The two code files (`configuration_hf_nomic_bert.py`, `modeling_hf_nomic_bert.py`) live in the model's own repo, and no other repo supplies code. To review what runs, read those two files at that commit.

Tests in `tests/engine/test_local_only.py` enforce this. One indexes and searches through a real daemon with every non-Unix socket call made from Python (connect, send, bind, listen, name lookups) set to fail and be recorded, and requires that none was attempted. Another checks that the weights and the model code are read from the pinned snapshot. Their limit: a native library that opened a socket without going through Python would not be seen.

## Migrating from v1

The old per-repo install (five scripts copied into the repo root, a local `.venv-code-search`, hook entries in `.claude/settings.local.json`) is gone. To migrate each old repo, just run:

```bash
/code-search enable
```

`enable` detects the old install, kills any leftover watcher/server processes, and cleans up:
- Untracked old artifacts (`index_project.py`, `chroma_db/`, `.venv-code-search/`, pid/log files, etc.) are moved (not deleted) to `~/.code-search/trash/<repo_id>/` as a backup. `code-search gc` empties trash entries older than 30 days.
- Git-tracked copies of the old scripts are **skipped**, not touched; `enable` prints them so you can `git rm` them yourself.
- The Precision Protocol block is stripped from `.claude/CLAUDE.md`, the old hook entries are removed from `.claude/settings.local.json`, and the tool-specific lines are removed from `.gitignore`.

The repo is then registered centrally and a fresh index is built.

> **Before migrating, check `.claude/CLAUDE.md`.** Known issue ([#52](https://github.com/jjveleber/claude-code-search/issues/52)): when the v1 Precision Protocol block is not followed by another `## ` heading, the cleanup removes everything from the block's heading to the end of the file, including text of your own that comes after it. If you have your own text below that block, move it above the block, or delete the block by hand (from `<!-- code-search:start -->` to `<!-- code-search:end -->`), before you run `enable`. Tracked files can be restored with `git checkout`; an untracked `.claude/CLAUDE.md` cannot.

What changes in behaviour when you upgrade:

- The v1 scripts (`search_code.py`, `index_project.py`, `watch_index.py`, `chunker.py`, `search_server.py`) and `install.sh` no longer exist. Searching is `code-search search "<query>"`.
- A repo enabled with `--bm25` searches with BM25 by default; no `--bm25` flag is needed per search.
- Enabled repos get a local usage log (see What is recorded). It can be turned off.
- The v1 per-repo `.venv` or `.venv-code-search` is not used any more. `enable` moves an untracked `.venv-code-search/` to the trash; it never touches a `.venv`.

## Uninstall

Per repo:

```bash
code-search disable          # stop watching, keep the index
code-search disable --purge  # stop watching and delete the index
```

Then remove the plugin (drop the `--plugin-dir` flag / remove the marketplace install), and if you want to reclaim disk space entirely:

```bash
rm -rf ~/.code-search
```

## Releases

Releases are tagged as `vX.Y.Z` (e.g., `v2.0.0`). As of v2.0.0 the tool is distributed as a Claude Code plugin rather than a downloadable `install.sh` (see Install above). Releases are cut by hand; there is no release workflow.

## How It Works

1. `git ls-files` enumerates all tracked files (respects `.gitignore` automatically)
2. Each file is split into ~60-line chunks with 10-line overlap, breaking at blank lines to keep functions intact
3. Chunks are embedded with one model for every language, [`nomic-ai/CodeRankEmbed`](https://huggingface.co/nomic-ai/CodeRankEmbed). No API key required, runs fully offline. The model runs on the GPU when torch can use one (see GPU acceleration above); otherwise CPU.
4. On re-index, only chunks whose content has changed (SHA-256 hash comparison) are re-embedded
5. `code-search search` queries the vector DB (and BM25 corpus if present) and merges overlapping result chunks before printing

## Eval

An evaluation framework in `eval/` measures search quality at two levels:

- **Unit eval**: scores search results against known expected files, no Claude needed. This is the part that works with v2, and the source of the provisional health ranges.
- **Integration eval**: compares Claude Code sessions with and without search enabled. Not yet ported to v2: it still expects the v1 scripts.

See [`eval/README.md`](eval/README.md) for usage details.
