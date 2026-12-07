# v2 landing plan

Written 2026-12-06. This file is the single source of truth for landing v2.0.0. It supersedes
`docs/central-install-followups-plan.md` (kept for history; its "stop and ask the user to
/clear after each wave" duty no longer applies).

**If you are a fresh session: read this whole file first, then run the "Session start" checks,
then continue from the first unchecked step in "Progress".**

## What this project is for

claude-code-search gives Claude Code a local semantic index so it finds code by meaning
instead of spending turns and context on grep, glob, and speculative reads. The Precision
Protocol (search first, grep the exact spot, read to confirm, then edit) is the habit it
teaches. Payoff: fewer tokens, fewer wrong-file edits, everything local.

## Goals (set by the user, 2026-12-06)

1. **One install per user, enable per project.** Built in PR #27, unmerged at time of writing.
2. **Runs on WSL2 and a MacBook Pro.** Designed for both. Never run on a Mac. No CI yet.
3. **Nothing leaves the local machine.** True for repo content today, but by accident and untested.
4. **Learns and improves from locally stored usage.** Learn how Claude sessions use the tool:
   when they succeed, when they fail, why, and what to adjust.

## Hard constraints

- **The MacBook Pro belongs to the user's employer.** Nothing travels from it back to the
  user's own machines: no logs, reports, screenshots, index files, or code. Code flows one
  way, GitHub to Mac. Improvements that come from Mac experience cross over only as the
  user's own understanding, and are then written on WSL2.
- **No project code is written on the Mac.** It receives releases only.
- **The Claude session running on a given machine is inside that machine's boundary.** It may
  read `doctor` output, the insights report, and raw local logs there, to diagnose and
  explain. It does not author project patches on the Mac.
- **Mac usage data never drives project design.** WSL2 dogfood data and the `eval/` benchmark
  do. The Mac still captures locally, because it needs local data to answer "is it working
  as expected here?".
- **No network use beyond `setup` (pip) and the first model download.**
- **No plugin marketplace work.** Install stays `claude --plugin-dir <clone>`.
- **One release.** No tag until every step through 11 is done. Then v2.0.0, hand-cut.
- **Rerank is not built in this release.** Collect the data it will need now. Design it later
  from WSL2 dogfooding.
- Global user rule: never use an em-dash anywhere (prose, code, commits, PR text).

## How to work

**Timing.** The user said: "We have a full reset available until the 10th at 2pm" and "the
reset needs to happen by the 10th. Before the 10th would be much better." Working reading:
spend effort freely and move fast; finish well before 2026-12-10 14:00 local time. Run
independent work in parallel. Do not conserve at the cost of speed.

**Autonomy.** The user wants as much as possible done without a human. Work through the
steps without stopping to check in. Stop only for the items under "Needs the human".

**Gates on every PR (these replace human review):**
- `.venv/bin/python -m pytest tests/ -q` green locally before pushing.
- CI green on ubuntu and macos once step 5 has landed.
- An adversarial review by a separate agent that did not write the code. Give it the diff,
  not your conclusions. Fix every confirmed-real finding before merge. Drop cosmetic and
  theoretical ones, and say so in the PR body.
- Tests land with the fix they cover.

**PR conventions.** After step 3, every PR targets `main` from its own branch. Merge with a
merge commit (`gh pr merge <n> --merge`), not squash. Commit messages follow the existing
Conventional Commits style and end with the attribution line the session provides.

**Subagents.** Per the user's saved preference, omit the `model` parameter on Agent calls
unless a task specifically needs a different model. Brief each agent with this file's path
and the step it owns. Parallelize steps marked parallel.

**State.** Durable state is this file, GitHub issues, and PR history. After finishing a step,
tick it in "Progress", add a one-line note (PR number, anything surprising), and commit.
Never clear or compact with uncommitted work.

**Precision Protocol caveat.** The repo's `CLAUDE.md` says to run `code-search search` before
Read, Grep, or Glob. Until step 1 completes, `code-search` is not on `PATH` and the old v1
watcher is dead. Before step 1, use Grep directly. After step 1, follow the protocol: this
is the dogfooding the project needs.

### Needs the human

- **Release sign-off (step 12).** Do not push the `v2.0.0` tag or create the release. Prepare
  everything, then tell the user it is ready. This is where the human review happens.
- **Mac install (step 13).** Only the user can do it.
- **Anything irreversible not listed in this plan**, and any deviation from the hard
  constraints above.
- Merging #46 and #27 (steps 2 and 3) is part of this plan. Proceed when the step's own
  conditions are met and the user's kickoff message has told you to execute the plan.

The learning spec (step 8) does not block on the user. Write it, have an agent review it
adversarially, proceed, and leave a short summary for the user to read when they return.

## Session start checks

```bash
git status --short && git branch --show-current
gh pr list --state open
git log --oneline -5 main
ls ~/.code-search 2>/dev/null
```

Compare against "Progress" below. Trust the repo and GitHub over this file if they disagree,
then fix this file.

## State at time of writing (2026-12-06)

- `main` is at `79c93e1` (v1.0.1, old per-repo install model).
- PR #27 `feature/central-install` into `main`: the rewrite, +69 commits, mergeable.
- PR #46 `fix/pr27-adversarial-review` into `feature/central-install`: review fixes, mergeable.
- PR #24 `feature/search-usage-tracking`: obsolete. `feature/central-install` was cut from
  it, so its commits land with #27 and it should flip to merged on its own.
- `tests/engine/`: 99 passed on `fix/pr27-adversarial-review`.
- `~/.code-search` does not exist. v2 has never run for real on any machine.
- No CI checks and no human reviews on any open PR.
- This repo itself carries an old v1 install: `.code-search-version`, a dead
  `.watch_index.pid`, `.watch_index.log`, `chroma_db/`.
- `origin/debug/wsl2-gpu-diag` was deleted on 2026-12-06. Its script is saved in a comment
  on issue #21.
- The repo is public.

## Progress

Phase A: land and harden
- [x] 1. Real run on WSL2. Six real failures found and fixed with tests (commit `b394463`):
  default python3 was 3.14 (no tree-sitter-languages wheel), stale venv installed over,
  unpinned transformers broke CodeRankEmbed, unlocked chroma client creation
  (KeyError on first index), `RepoIndex.close()` never closed chromadb (ghost index after
  purge), daemon closed an index mid-build after a bare `enable`. Device was `cpu`
  (confirms step 6); first index of this repo took 167 s on CPU. The v1 `.venv` still has
  working `torch 2.11.0+rocm7.2` on the RX 7900 XT. Migration edits `.gitignore` even
  when tracked (accepted here: the lines were v1's own).
- [x] 2. Merge PR #46 into `feature/central-install`. Merged after an independent review of
  the step 1 fixes (8 findings, all real ones fixed in `5289a96`). 116 engine tests pass.
- [x] 3. Merge PR #27 into `main` (`0777ad0`). `pytest tests/`: 167 passed. The dev `.venv`
  had drifted to tree-sitter 0.25.2 (11 chunker tests failed); restored the 0.21.3 pin
  with the user's OK.
- [x] 4. Local-only guarantee (parallel with 5, 6, 7). PR #50. Review found the model's own
  loader fetched weights from `main`, not the pin: now loads from the pinned local snapshot
  (`engine/offline.py`), offline once cached, no HF token sent at all, `huggingface_hub`
  pinned. Blocked-network test passes locally and in CI on both OSes (fails, not skips,
  under `CODE_SEARCH_REQUIRE_MODEL=1`). Limit: the tripwire sees Python-level sockets only.
  An `HF_TOKEN` in this machine's shell env was being sent to the Hub before this change.
- [x] 5. CI on ubuntu and macos, plus `code-search doctor` (parallel). PR #49, CI green on
  `ubuntu-latest` and `macos-15` (`macos-14` is no longer offered): 264 passed, 0 skipped,
  real install every run, stdlib side also checked under Python 3.9 (stock macOS python3).
  Found and fixed: session hooks did not run at all under macOS bash 3.2; hooks were in
  shell form, so under dash the watch was registered to a short-lived pid and pruned within
  60 s (now exec form); CLI and hooks could not import on Python 3.9. MPS is unverified
  (the macOS runner loads on cpu).
- [x] 6. Restore AMD GPU on WSL2, fix stale README model claims (parallel). PR #48: setup
  installs `torch==2.11.0+rocm7.2` when `/dev/dxg` exists and `rocminfo` lists a gfx device.
  `code-search doctor` on this machine: `compute device cuda:0 (AMD Radeon RX 7900 XT)`.
  First index of this repo: 15 s (167 s on CPU). README model and GPU sections corrected.
- [x] 7. Housekeeping: issue #28, close fixed issues, delete merged branches (parallel).
  PR #47 fixes #28 (review added: directory moved out of the repo was dropped on inotify,
  symlink resolved to its target). Closed after verifying on `main`: #38, #40, #33, #35,
  #30, #36, #37, #32 (#29 was already closed). PR #24 shows merged. Deleted the four
  merged branches. #31 and #19 left open. #21 was already closed.
- [x] 7b. One-off cleanup of this machine's ten other v1 installs (after 6). Done 2026-12-06.
  No v1 hook or process remains; wa-creel is enabled and indexed (53 s on GPU); no `.venv`
  touched; TIC-80's `.venv-code-search` deleted; nothing committed in other repos.
  Before/after reports, the `.venv` report and the script: `~/.code-search/7b-cleanup-report/`.
  Trash: `~/.code-search/trash/` (`code-search gc` empties entries older than 30 days).
  Deviations: (1) the v1 Precision Protocol block was removed by its own markers before the
  migration ran, because the migration's regex would have deleted the user's own text after
  it in three repos (issue #52, not fixed, decision needed before release); (2) the nine
  repos not on the enable list got `migrate.migrate()` directly instead of enable then
  disable, to avoid indexing them for nothing. Left in place and reported: TIC-80
  `hooks/test_pretool.sh` and its PreToolUse entry (not on the v1 list), a `search_code.py`
  permission entry in PrivateBin, a prose mention of `search_code.py` in wa-creel's root
  `CLAUDE.md`. The survey's "Precision Protocol text also in root CLAUDE.md" was not so.

Phase B: learning
- [x] 8. Learning spec. PR #51: `docs/superpowers/specs/2026-12-06-usage-learning-design.md`,
  user summary in `2026-12-06-usage-learning-summary.md` next to it. Hook inputs verified
  against the official docs and by a live probe (Claude Code 2.1.337). Adversarial review:
  4 critical, 14 important, 10 minor, all applied; second pass: ready to implement.
  Notable: raw Bash commands are never stored; result-count tuning cut; three health
  measures judged (skip rate reported without a verdict). Prerequisites from PR #49:
  exec-form hooks, stdlib side imports on Python 3.9.
- [x] 9. Capture. PR #53: `engine/usagelog.py`, `engine/capture.py`, `hooks/capture.sh`,
  search records with the full candidate trace. 482 tests, CI green on both OSes. Hook cost
  on this machine: about 1.9 ms for a session in a repo that is not enabled, about 23 ms
  when enabled. Three review rounds; the first found a privacy escape (a `#` comment made
  the next command line land in a stored pattern), a `git status` that took `index.lock`,
  unbounded lock waits in session hooks, and project code shadowing plugin imports: all
  fixed. Stored queries have outside-path terms replaced by `<abs>` (spec amended).
  Not verified: a live Claude Code session (hooks were driven by fixtures and a driver).
- [x] 10. Insights, health check, episode review. PR #54: `code-search insights` (default
  report is closed vocabulary: no queries, paths or repo names; held under a 10,563-case
  mutation fuzz), `--json`, `--episodes` (local only), daemon `replay`, repaired
  `eval/unit.py`. 736 tests, CI green on both OSes. Health ranges are provisional, seeded
  from the cpython benchmark (13 of 16 hit, 5 of 16 at rank 1): three measures judged, skip
  rate reported without a verdict; a provisional range never prints OUT OF RANGE. Under-use
  is an upper bound (replay runs on today's index). Three review rounds, all findings fixed.
  Open: with binding (non-provisional) ranges the summary still says "Working as expected:
  X of Y" when X is below Y.
- [x] 11. Replay tuning. PR #55: `code-search tune` (proposes only), `--apply`, `--reset`.
  Tunes BM25 on or off and the fusion weight (0.5, 1.0, 2.0); result count not evaluated.
  1005 tests, CI green on both OSes. Evidence rule after review: at least 50 queries from at
  least 20 sessions, all made under the current settings, no session above 40 percent, MRR
  gain at least 0.03, session bootstrap adjusted for the number of settings, gain holds
  without the largest session. False proposals under noise: about 2.5 percent (up to about
  5 percent when a few sessions dominate); small real gains usually read "not enough
  evidence". Defaults are exactly neutral (byte-identical results to before). Note: a repo
  enabled with `--bm25` now searches with BM25 by default.

Phase C: release
- [x] 12. Prepare v2.0.0, hand to the user. Prepared, not tagged: `plugin.json` is 2.0.0;
  README checked against the code (install, local-only guarantee, learning commands,
  upgrade from v1 with the issue #52 warning, keep `~/.code-search` out of dotfile sync and
  backups); release notes drafted in `docs/release-notes-v2.0.0.md`, leading with the
  breaking change. The tag and the release are the user's to make.
- [ ] 13. User installs on the work Mac

## Phase A: land and harden

### 1. Real run on WSL2

Every test so far uses temp directories. Run it the way a user would, from the
`fix/pr27-adversarial-review` branch, on this repo. This also exercises v1 migration.

```bash
export PATH="$PWD/bin:$PATH"       # or load the plugin: claude --plugin-dir "$PWD"
code-search setup                  # builds ~/.code-search/venv, several GB, takes minutes
code-search enable --dry-run       # read what migration would move
code-search enable
code-search status
code-search search "daemon idle exit"
bash tests/engine/test_e2e_central.sh
bash tests/engine/test_hooks.sh
```

Check how `bin/code-search` expects to be invoked before running; adjust the first line if
needed. Migration moves old v1 files to a trash folder (recoverable). Read the dry-run
output before the real run.

Done when: search returns real results; `git status` shows no new untracked or modified
files from the tool; old v1 files are in the trash, not deleted; both shell tests pass.
If anything fails, fix it on this branch with a test, then continue. Record what broke.

### 2. Merge PR #46 into `feature/central-install`

```bash
gh pr merge 46 --merge
git fetch origin && git checkout feature/central-install && git pull
.venv/bin/python -m pytest tests/engine/ -q
```

Done when: tests pass on the updated branch.

### 3. Merge PR #27 into `main`

`main` has not moved since the branch was cut, so there are no conflicts. Merge commit, not
squash: it keeps the wave history and lets GitHub see PR #24's commits landed. No tag.

```bash
gh pr merge 27 --merge
git checkout main && git pull
.venv/bin/python -m pytest tests/ -q
```

Done when: tests pass on `main`. Note: the v1 `install.sh` path stops working from `main`
at this point. v1.0.1 stays available as a release.

### 4. Local-only guarantee

Verified on 2026-12-06: daemon and client use a Unix socket only (`engine/daemon.py`,
`engine/client.py`); no HTTP client anywhere in `engine/`, `bin/`, `hooks/`; ChromaDB 1.5.9's
telemetry class is an empty stub and `posthog` is not installed. Three things rest on luck:

- **Hugging Face check-in on every daemon start.** Set `HF_HUB_OFFLINE=1` and
  `HF_HUB_DISABLE_TELEMETRY=1` once the model is cached. First download must still work.
- **`trust_remote_code=True`, unpinned** (`engine/embedding.py`, the `SentenceTransformer(...)`
  call). Pin `nomic-ai/CodeRankEmbed` to a specific `revision` hash so the remote code that
  runs is fixed.
- **ChromaDB telemetry setting defaults to on**, and `engine/requirements.txt` has
  `chromadb>=1.0` with no upper bound. Pass `Settings(anonymized_telemetry=False)` to
  `PersistentClient` in `engine/repo_index.py`.

Add a test that indexes and searches with outbound network blocked (model pre-cached), so CI
enforces the rule. State the guarantee in the README: network use is `setup` and the first
model download, nothing else.

Done when: the blocked-network test passes locally and in CI.

### 5. CI on ubuntu and macos, plus `code-search doctor`

`.github/workflows/release.yml` packages the deleted `install.sh` and is known broken (see
its header comment). Delete it. Add a CI workflow: matrix of `ubuntu-latest` and `macos-14`
(Apple Silicon), Python 3.12, running pytest, both shell tests, and a real
`setup` / `enable` / `search` smoke. Cache the venv and model to keep runs reasonable.

Unverified on macOS, expect to fix some of these:
- `tree-sitter<0.22` and `tree-sitter-languages` wheels on macOS arm64, Python 3.12.
- Hook scripts (`hooks/session_start.sh`, `hooks/session_end.sh`) under bash 3.2.
- Device selection picking MPS.
- `/proc/mounts` in `engine/watcher.py` (`_needs_polling`) and `/proc/<pid>/cmdline` in
  `engine/migrate.py` (`_kill_old_processes`). Both should fall through on `OSError`.

Add `code-search doctor`: pass or fail per component (venv, model cache, compute device,
daemon, watcher, a test search). Two views: plain for the user, `--json` with enough detail
for a Claude session on the same machine to diagnose a failure. Nothing in it is designed
to leave the machine.

Done when: the macos job is green including the smoke test.

### 6. Restore AMD GPU on WSL2, fix stale README model claims

v1's `install.sh` (see `git show main:install.sh`, "Step 3b") installed ROCm and a ROCm
build of torch when `/dev/dxg` exists. The rewrite kept the runtime flag
(`engine/embedding.py`, `HSA_ENABLE_DXG_DETECTION`) but `engine/setup_venv.py` installs
stock torch. The ROCm pin survives only in `requirements-dev.txt`
(`torch==2.11.0+rocm7.2`). A fresh v2 install on WSL2 likely runs on CPU. Confirm in step 1
by checking the device line the model prints on load.

- Make `code-search setup` choose the torch build per platform: ROCm on WSL2 with
  `/dev/dxg`, default elsewhere. macOS gets MPS from the stock build.
- `doctor` reports the device the model actually loaded on.
- The README says the model is chosen by language (UniXcoder, GraphCodeBERT, CodeBERT).
  `engine/classify.py` `choose_model` always returns `nomic-ai/CodeRankEmbed`. Fix the README.

Done when: `code-search doctor` on this machine reports the GPU, not CPU.

### 7. Housekeeping

- **Fix #28.** `engine/watcher.py` handler reads `event.src_path` only and ignores
  `event.dest_path`, so a file moved into or out of an ignored directory is misclassified
  until the next catch-up index. Handle `dest_path`, add a move-event test.
- **Close issues whose fixes are now on `main`**, each with a pointer to the fixing PR:
  #38, #40, #33 (PR #41); #35, #29 (PR #42); #30, #36, #37 (PR #43); #32 (PR #45).
  Verify each against `main` before closing.
- **Keep open:** #31 (warmup hardcodes CodeRankEmbed; blocked on multi-model support).
- **#19 "Suggestions":** leave open for the user to triage.
- **PR #24:** should show as merged after step 3. If not, close it as superseded by #27.
- **Delete merged branches** after confirming each is fully contained in `main`
  (`git branch -r --merged origin/main`):
  `fix/pr27-adversarial-review`, `feature/central-install`,
  `feature/search-usage-tracking`, `feature/eval-framework`. Remote and local.

### 7b. One-off cleanup of this machine's other v1 installs

Besides this repo, ten repos on this machine carry a per-project v1 install (surveyed
2026-12-06, no v1 processes running at the time):

| Repo | Migration evidence | Notes |
|---|---|---|
| `~/projects/wa-creel` | `chroma_db/model.txt` | Active project (last commit 2026-10-28), 73 uncommitted changes. `.venv` 16G. Precision Protocol text also in root `CLAUDE.md`. |
| `~/projects/TIC-80` | version file + `model.txt` | `.venv-code-search` 16G (migration deletes it). |
| `~/projects/sonata-14` | `model.txt` | `.venv` 16G |
| `~/projects/tic-tac-toe` | `model.txt` | `.venv` 16G |
| `~/upwork-demos/authkit` | `model.txt` | `.venv` 16G |
| `~/upwork-demos/webhook-relay` | `model.txt` | `.venv` 16G |
| `~/upwork-demos/api-gateway-hub` | `model.txt` | `.venv` 16G. **Five install files are committed to git.** |
| `~/upwork-demos/eventstream-api` | **none** | No `chroma_db`. **Five install files are committed to git.** v1 hook still in `.claude/settings.local.json`. |
| `~/code-search-sandbox/cpython` | `model.txt` | Eval sandbox. `.venv` 5G |
| `~/code-search-sandbox/PrivateBin` | **none** | Eval sandbox. `chroma_db` has no `model.txt`. |

**This is a one-off cleanup of this machine, not a product feature.** The user decided:
no general migration work. Do not change `engine/migrate.py`, do not add a `migrate`
command, do not widen detection. Use what exists where it works and clean the rest by hand.

Things the existing migration does not cover, so the cleanup must:

- Two repos (`eventstream-api`, `PrivateBin`) are not detected by `detect_old_install`.
  Clean them by hand.
- Old installs put dependencies in the project's own `.venv`, not `.venv-code-search`.
  The existing migration never touches `.venv`. Roughly 100 GB.
- v1 hooks in `.claude/settings.local.json` start the old watcher on every prompt
  (`UserPromptSubmit`). Every one must be gone, or an enabled repo indexes twice.
- Install files committed to git in two repos are skipped by the existing migration.

Per repo, in this order:

1. Record `git status --short` before touching anything.
2. Where the repo is detected, run `code-search enable --dry-run`, read it, then
   `code-search enable`, then `code-search disable` unless the repo is on the enable list.
   Where it is not detected, do the same cleanup by hand.
3. Remove what is left: untracked v1 files (`search_code.py`, `watch_index.py`,
   `index_project.py`, `chunker.py`, `search_server.py`, `chroma_db/`, `.watch_index.*`,
   v1 hook scripts), v1 hook entries in `.claude/settings.local.json`, v1 Precision Protocol
   text in `CLAUDE.md` and `.claude/CLAUDE.md`. Move files to
   `~/.code-search/trash/<repo>/`, do not delete them. Edit settings and markdown in place,
   keeping everything that is not v1 code-search.
4. `.venv`: **never delete it, and never uninstall packages from it.** The project may be
   using it. Report only: size, whether the repo tracks Python project files
   (`requirements*.txt`, `pyproject.toml`, `setup.py`, `Pipfile`), and which installed
   packages are not code-search dependencies. That gives the user what they need to decide.
   The only venv deleted is TIC-80's `.venv-code-search`, which v1 created for itself.
5. Record `git status --short` after, and list exactly what changed.

Enable list: `~/projects/wa-creel` only (active project, main WSL2 dogfood source), plus
any repo the user names in the kickoff message.

Rules:

- **Do not commit or push in any repo other than this one.**
- wa-creel has uncommitted work. Change nothing there beyond the cleanup itself.
- Leave git-tracked install files in `api-gateway-hub` and `eventstream-api` in place.
  Removing them needs a commit.
- Any one-off script used for this lives in the scratchpad, not in this repo.

Done when: no v1 hook remains in any of the ten repos, no v1 process runs,
`code-search status` shows wa-creel watched, and a before/after report per repo exists.

Left for the user, listed in the step 12 hand-off:

- Every old `.venv` (about 100 GB in total), with the per-repo report from item 4.
- `git rm` plus push for the committed install files in `api-gateway-hub` and
  `eventstream-api`.
- Committing the cleanup's edits in each repo.

## Phase B: learning

### The model

Sort every locating task into one of four boxes, then ask why it landed there.

| | Search was the right tool | Search was the wrong tool |
|---|---|---|
| **Claude searched** | Good use. Then: did search find it? If not, a retrieval failure. | Over-use |
| **Claude did not search** | Under-use | Good skip |

| Failure | How the log shows it | What gets adjusted |
|---|---|---|
| Retrieval | Search, then re-query, or grep for the same thing, or the edited file was not in the results | The engine: chunking, BM25, fusion weights, later rerank |
| Under-use | No search, several grep or glob calls with changing terms, then an edit in a file search would have returned (checked by replay) | The instructions: Precision Protocol wording, session-start injection, a hook nudge |
| Over-use | Searched although the prompt named the file, or results never opened and the task went fine | The instructions: say when not to search |

**One outcome measure:** tool calls spent locating before the first edit. Every adjustment
is judged by whether it moves.

"Should have searched" is a judgment. The thrash-then-replay test catches clear cases.
Label ambiguous episodes "unclear" and leave them for a Claude session to read. Do not
count them as failures.

### Roles of the two machines

| | WSL2 (the user's) | MacBook Pro (employer's) |
|---|---|---|
| Captures usage locally | Yes | Yes |
| Data used to design improvements | Yes: dogfood machine, future rerank source | No, never |
| Where fixes are written | Here | Nowhere |
| Question asked of the tool | Why does it miss, and what would fix it? | Is it working as expected here, and if not, how? |

### 8. Learning spec

Write `docs/superpowers/specs/<date>-usage-learning-design.md`. Existing material: section A
(tracking) and B (rerank) of `docs/superpowers/specs/2026-07-07-central-install-design.md`,
and `docs/ruvector-self-learning-integration.md`. Nothing yet covers insights or replay.

**First task: verify what Claude Code hooks actually deliver.** Capture depends on hook
stdin JSON (tool name, tool input, session id, prompt text for `UserPromptSubmit`). Check
the current hook documentation before fixing any design. Do not assume fields exist.

**Do not port the v1 hooks.** They read environment variables Claude Code never sets
(`$TOOL_NAME`, `$TOOL_PARAMS`, and so on) and never logged anything. Rebuild against stdin
JSON with file-based state under `~/.code-search/state/`.

The spec must fix the capture schema with rerank in mind, because data not captured cannot
be collected later. It must also define what the insights report is allowed to show.

Have a separate agent review the spec adversarially, then proceed. Leave a short summary for
the user.

### 9. Capture

The daemon already logs each search to `~/.code-search/logs/search_usage.jsonl`
(`engine/daemon.py`, `_log_search`): query, result count, latency, BM25 flag, repo, session.
Extend it and add hooks so each record or session has:

- Every returned chunk with rank and score, not only the ones opened.
- Settings in effect (BM25, result count), index version, tool version, protocol-text version.
- What Claude did next in the session:

| What Claude did next | Meaning |
|---|---|
| Read a returned file | Hit, with the rank |
| Edit landed inside a returned chunk | Strongest hit |
| Searched again within seconds | Miss |
| Grepped the same term after searching | Miss |
| Read or Grep with no search first | Skip; good or bad depends on what follows |
| Several grep or glob calls with changing terms, no search | Thrash: likely under-use |
| Searched although the prompt named the file | Likely over-use |
| Results never opened, task continued | Likely over-use, or a silent miss |

- The session's other locating calls (tool name and target), the first edit of each task,
  and whether the prompt named a file (a yes or no, never the prompt text).

Capture is on by default for every enabled repo. Hooks must be registry-gated so repos that
are not enabled get zero overhead and zero logging. Logs rotate by size. All of it stays
under `~/.code-search`.

### 10. Insights, health check, episode review

`code-search insights` turns the local log into findings about the tool, not about the code.
Default output contains no query text, no file paths, no repo names. A test enforces that.
Each finding carries a likely cause and, where possible, a replay result. Target shape:

```
Identifier-style queries (camelCase, snake_case): 41% miss rate
  vs natural-language queries: 12%
  replay with BM25 on: miss rate drops to 15%
Misses concentrate in: config files (yaml, toml), test fixtures
Top result ignored, rank 3-5 read instead: 28% of hits
Under-use: 22% of locating tasks. Median 6 tool calls to first edit,
  vs 2 when search was used. 60% start in the first 2 calls of a session.
Over-use: 9% of searches. Mostly when the prompt already named the file.
```

**Health check.** Each release ships expected ranges for the main measures (hit rate,
top-result hit rate, miss rate, skip rate), as plain numbers in the repo. The command
compares local numbers to those ranges and says which are out of range and in what way.
For v2.0.0 there is no dogfood history, so seed the ranges from the `eval/` benchmark and
mark them as provisional.

```
Working as expected: 3 of 4 measures in range
  hit rate            71%   expected 60-80%   ok
  miss rate           38%   expected under 25%   OUT OF RANGE
    misses concentrate in: identifier-style queries, yaml files
```

**Episode review.** `code-search insights --episodes` outputs the failed and unclear
episodes in full local detail, for a Claude session on the same machine to read and explain
why. This view does contain queries and paths. It is for local use only and must say so.

### 11. Replay tuning

Logged queries plus their hits form a private per-machine benchmark. `code-search tune`
replays them against alternative settings (BM25 on or off, fusion weights, result count,
chunk merging) and shows which wins. It changes nothing by default. `code-search tune --apply`
adopts the winner for that repo.

If time runs short, cut from the end: replay tuning first, then episode review. Capture and
the health check are the core.

## Phase C: release

### 12. Prepare v2.0.0, hand to the user

Do not tag. Prepare: `plugin.json` version is 2.0.0; README is accurate (install, the
local-only guarantee, learning commands, upgrade from v1, keep `~/.code-search` out of
dotfile sync and backups); draft release notes leading with the breaking change. Then tell
the user it is ready, with a summary of every PR merged and anything they should look at.

The user runs, or approves:

```bash
git tag v2.0.0 && git push origin v2.0.0
gh release create v2.0.0 --generate-notes --title "v2.0.0: central install"
```

### 13. User installs on the work Mac

Clone the tag, load the plugin, `code-search setup`, `code-search doctor`,
`code-search enable` per project. The model download and `trust_remote_code` need to clear
the employer's policy; the revision pin from step 4 is what makes that reviewable.

## Later, not in this release

- **Rerank.** A daemon layer that reorders results from click-through history. Design it
  from WSL2 dogfooding once the capture log holds weeks of real usage. Ship to the Mac in a
  normal release; the Mac health check then reports whether it holds up there.
- **Multi-model support**, which unblocks #31.
- **Eval experiments.** `docs/eval-experiments-working-doc.md` lists 18 benchmark prompts.
- **Plugin marketplace listing.** Out of scope by the user's decision.

## Known risks

| Risk | Handling |
|---|---|
| Time is tight for Phase B | Cut from the end (see step 11). |
| macOS behaviour unverified | Step 5 runs early and in parallel, so breakage shows first. |
| Hook capabilities assumed | First task of step 8. |
| Health-check ranges start rough | Seeded from `eval/`, marked provisional. |
| A public repo once held a Windows kernel crash dump (commit `a03566d`, deleted branch) | User informed. GitHub Support can purge it on request. No action for agents. |
