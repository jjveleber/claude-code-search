# engine/daemon.py
"""Multiplexed search daemon. One per CODE_SEARCH_HOME."""
import fcntl
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

from engine import offline, paths, registry, repoident, usagelog
from engine.repo_index import (RepoIndex, clone_index, IndexMissingError,
                               ReplayBM25Unavailable, RRF_K)
from engine.watcher import IndexQueue, RepoWatch

IDLE_EXIT_SECONDS = 600
PRUNE_INTERVAL = 60
SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
HANDLER_DRAIN_TIMEOUT = 5.0   # bounded wait for in-flight handlers at shutdown


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def acquire_pid_lock(pid_file: Path):
    """flock singleton — copied pattern from watch_index.py."""
    try:
        fh = open(pid_file, "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0); fh.truncate(); fh.write(str(os.getpid())); fh.flush()
        return fh
    except OSError:
        try:
            fh.close()
        except Exception:
            pass
        return None


class Daemon:
    def __init__(self):
        self.started = time.time()
        self.lock = threading.Lock()          # guards watches/indexes dicts
        self.watches = {}    # repo_id -> {"path", "sessions": set[int], "watch": RepoWatch}
        self.indexes = {}    # repo_id -> RepoIndex
        self.queue = IndexQueue()
        self.model_ready = threading.Event()   # set only on successful load
        self.model_loading = False
        self.model_error = None                # last load failure, or None
        self.model_device = {}                 # device the model loaded on
        self.shutting_down = threading.Event()
        self._handlers = set()                 # live request-handler threads
        self._handlers_lock = threading.Lock()
        self.build = usagelog.build_info()     # read once, for the usage log

    # ---- model warmup ------------------------------------------------
    def _ensure_model_async(self):
        with self.lock:
            if self.model_ready.is_set() or self.model_loading:
                return
            self.model_loading = True
            self.model_error = None   # a fresh attempt supersedes a past failure

        def load():
            try:
                from engine.embedding import HFCodeEmbeddingFunction, device_info
                HFCodeEmbeddingFunction("nomic-ai/CodeRankEmbed")
                with self.lock:
                    self.model_loading = False
                    self.model_device = device_info()
                self.model_ready.set()
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                print(f"[model-load] {msg}", flush=True)
                # Record the error and clear `loading` so the next demand
                # retries, and so index jobs waiting on the model fail fast
                # instead of blocking on model_ready forever (which would wedge
                # the single worker and pin the daemon alive).
                with self.lock:
                    self.model_loading = False
                    self.model_error = msg
        threading.Thread(target=load, daemon=True).start()

    def _await_model(self):
        """Block until the model loads; raise if the load failed so the caller
        (an index job) surfaces it as a per-repo failure rather than hanging."""
        while not self.model_ready.wait(timeout=2.0):
            with self.lock:
                err = self.model_error
            if err is not None:
                raise RuntimeError(f"embedding model unavailable: {err}")

    # ---- watch table persistence --------------------------------------
    def _persist_watches(self):
        data = {"watches": [
            {"repo_id": rid, "path": w["path"],
             "sessions": sorted(w["sessions"])}
            for rid, w in self.watches.items()]}
        tmp = paths.watches_path().with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data))
        os.replace(tmp, paths.watches_path())

    def restore_watches(self):
        try:
            data = json.loads(paths.watches_path().read_text())
        except (OSError, json.JSONDecodeError):
            return
        for w in data.get("watches", []):
            live = [p for p in w["sessions"] if _pid_alive(p)]
            if live and Path(w["path"]).exists():
                for pid in live:
                    try:
                        self.cmd_watch({"repo": w["path"], "session_pid": pid})
                    except Exception as e:
                        print(f"[restore_watches] {w['path']}: "
                              f"{type(e).__name__}: {e}", flush=True)

    def drain_handlers(self, deadline: float):
        """Wait (bounded by deadline) for in-flight request handlers to finish,
        so shutdown doesn't cut a response mid-send."""
        with self._handlers_lock:
            threads = list(self._handlers)
        for t in threads:
            remaining = deadline - time.time()
            if remaining > 0:
                try:
                    t.join(timeout=remaining)
                except RuntimeError:
                    # thread was registered but start() raised (fd/thread
                    # exhaustion) — joining a never-started thread raises;
                    # don't let it abort the rest of the shutdown sequence
                    pass

    # ---- repo helpers --------------------------------------------------
    def _repo_index(self, rid: str, root: Path) -> RepoIndex:
        with self.lock:
            if rid not in self.indexes:
                self.indexes[rid] = RepoIndex(root, paths.index_dir(rid))
            return self.indexes[rid]

    def _queue_index(self, rid: str, root: Path, bm25: bool, seed_from: Path = None):
        ri = self._repo_index(rid, root)
        def job():
            # Re-check at job start (not just at submit time): the repo may
            # have been disabled between when this job was queued/coalesced
            # and when the worker actually picks it up (e.g. disable racing
            # a stale on_change), which would otherwise resurrect an index
            # that was just purged.
            r = registry.resolve(root)
            if not (r.family_enabled and r.registered):
                return
            # Seed a fresh worktree from the main index here, on the single
            # queue worker, so the copy serializes behind any active reindex
            # (no torn sqlite) and two racing watches can't double-clone.
            my_idx = paths.index_dir(rid)
            if seed_from is not None and seed_from.exists() and not my_idx.exists():
                clone_index(seed_from, my_idx)
            self._await_model()   # raises if the model failed to load
            # r.bm25 as resolved here, not the value passed at queue time:
            # a queued job absorbs later submits for the same repo, and the
            # run that follows `tune --apply` or `--reset` must build or
            # remove the corpus as the registry says now
            ri.index(use_bm25=r.bm25)
            ri.invalidate_caches()
        self.queue.submit(rid, job)

    def _on_repo_change(self, rid: str, root: Path, bm25: bool):
        # Guard the fs-watch callback itself too: RepoWatch.stop() can race
        # a debounce flush already in flight (see RepoWatch._stopped), so a
        # stale on_change can still fire right after disable/unwatch_all.
        r = registry.resolve(root)
        if not (r.family_enabled and r.registered):
            return
        with self.lock:
            if rid not in self.watches:
                return   # watch was removed (unwatch/prune) while this
                         # debounce flush was in flight — don't resurrect a
                         # RepoIndex and reindex a repo nobody is watching
        # r.bm25, not the value bound into the watch when it was created:
        # `tune --apply` can turn BM25 on later, and the corpus must then
        # follow every reindex
        self._queue_index(rid, root, r.bm25)

    # ---- commands -------------------------------------------------------
    def cmd_ping(self, req):
        return {"ok": True, "pid": os.getpid()}

    def cmd_watch(self, req):
        root = Path(req["repo"])
        r = registry.resolve(root)
        if not r.family_enabled:
            return {"ok": False, "error": "not enabled"}
        seed_from = None
        if not r.registered:
            r = registry.register_worktree(root)
            # seed from main worktree's index if it exists — but do the copy
            # on the queue worker (see _queue_index), not inline here, so it
            # can't clone a torn sqlite mid-reindex.
            main_idx = paths.index_dir(r.main_repo_id)
            my_idx = paths.index_dir(r.repo_id)
            if r.main_repo_id != r.repo_id and main_idx.exists() \
                    and not my_idx.exists():
                seed_from = main_idx
        self._ensure_model_async()
        pid = int(req["session_pid"])
        resolved_root = repoident.repo_root(root)
        with self.lock:
            w = self.watches.get(r.repo_id)
            if w is None:
                watch = RepoWatch(resolved_root, on_change=lambda rid=r.repo_id,
                                  rr=resolved_root, b=r.bm25:
                                  self._on_repo_change(rid, rr, b))
                w = {"path": str(resolved_root), "sessions": set(),
                     "watch": watch}
                self.watches[r.repo_id] = w
            w["sessions"].add(pid)
            self._persist_watches()
        self._queue_index(r.repo_id, resolved_root, r.bm25,
                          seed_from=seed_from)  # seed (if new) + catch-up
        return {"ok": True, "repo_id": r.repo_id}

    def cmd_unwatch(self, req):
        root = Path(req["repo"])
        rid = repoident.repo_id(repoident.repo_root(root) or root)
        pid = int(req["session_pid"])
        to_stop = []
        to_close = []
        with self.lock:
            w = self.watches.get(rid)
            if w:
                w["sessions"].discard(pid)
                if not w["sessions"]:
                    to_stop.append(w["watch"])
                    del self.watches[rid]
                    ri = self.indexes.pop(rid, None)
                    if ri:
                        to_close.append(ri)
                self._persist_watches()
        # close/stop outside daemon.lock: close() -> invalidate_caches() can
        # block on _bm25_lock behind a live search's BM25 build (see #35).
        for w in to_stop:
            w.stop()
        for ri in to_close:
            ri.close()
        return {"ok": True}

    def cmd_unwatch_all(self, req):
        """Unconditionally drop the watch for a repo, regardless of which
        session pids hold it. Used by `disable` — the CLI invocation is
        never itself a registered session pid, so the per-pid cmd_unwatch
        above can't remove the watch; leaving it live lets on_change keep
        queuing indexes after disable/purge."""
        root = Path(req["repo"])
        # `disable` is per-family and the CLI purges every worktree's index
        # dir, so stop/close every rid in the family — not just the cwd's.
        # The CLI passes them (from registry.disable); fall back to the cwd rid.
        rids = req.get("rids") \
            or [repoident.repo_id(repoident.repo_root(root) or root)]
        to_stop = []
        with self.lock:
            for rid in rids:
                w = self.watches.pop(rid, None)
                if w:
                    to_stop.append(w["watch"])
            self._persist_watches()
        # Stop observers outside daemon.lock (join can block; see #35).
        for w in to_stop:
            w.stop()
        # A job that already passed the start-of-job registry re-check (see
        # _queue_index) and is mid-ri.index() when disable lands is not stopped
        # by RepoWatch.stop() above. If the CLI's rmtree ran while that job is
        # still writing, we'd get a torn write / a purged dir partially
        # repopulated — so wait for the single global worker to go idle before
        # returning ok. The CLI purges ONLY when we report drained. This must
        # run even when no watch existed here: a sibling worktree can trigger
        # disable while the main worktree's first index is mid-write on the
        # shared worker. Bounded so a stuck worker can't hang disable forever;
        # generous enough to cover a job parked awaiting the model. Must NOT
        # hold daemon.lock while waiting — other commands need it meanwhile.
        deadline = time.time() + 120
        while (self.queue.active() or self.queue.pending()) \
                and time.time() < deadline:
            time.sleep(0.1)
        drained = not (self.queue.active() or self.queue.pending())
        if not drained:
            print("[unwatch_all] timed out waiting for index queue to drain; "
                  "purge withheld", flush=True)
        with self.lock:
            to_close = [self.indexes.pop(rid, None) for rid in rids]
        for ri in to_close:
            if ri:
                ri.close()
        # close() is deferred while a search is still running on the index.
        # The CLI deletes the index dir as soon as we report ok, so wait
        # (bounded) until chromadb has really let go of every one.
        close_deadline = time.time() + 30
        for ri in to_close:
            while ri and not ri.is_closed() and time.time() < close_deadline:
                time.sleep(0.05)
            if ri and not ri.is_closed():
                print("[unwatch_all] index still in use; purge withheld",
                      flush=True)
                drained = False
        return {"ok": drained}

    def cmd_search(self, req):
        root = Path(req["repo"])
        r = registry.resolve(root)
        if not r.family_enabled:
            return {"ok": False, "error": "not enabled"}
        if not r.registered:
            # A worktree searched before its session hook watched it: register
            # it here (mirrors cmd_watch) so an enabled family never reports
            # the contradictory "not enabled"; the count==0 path below queues
            # its first index.
            r = registry.register_worktree(root)
        # Read the last load failure BEFORE asking for a retry: the retry
        # clears model_error, and a search that only ever saw the cleared
        # state would answer "warming" forever after a failed load.
        with self.lock:
            err = self.model_error
        self._ensure_model_async()
        if not self.model_ready.is_set():
            if err is not None:
                # Model load failed (e.g. offline first download): don't leave
                # the user polling "warming" to a dead-end timeout.
                self._log_search_async(r, root, req, "index_error")
                return {"ok": False, "status": "index_error",
                        "error": f"embedding model unavailable: {err}"}
            return {"ok": False, "status": "warming"}
        repo_root = repoident.repo_root(root)
        ri = self._repo_index(r.repo_id, repo_root)
        count = ri.count()
        if count == 0:
            # "empty" only if THIS repo's first index has finished (or was
            # never queued) — a global active() check would mis-report a
            # genuinely-empty repo as "warming" whenever any OTHER repo is
            # indexing, which is the daemon's normal multi-repo state.
            if r.repo_id in self.queue.pending() \
                    or self.queue.active_repo() == r.repo_id:
                return {"ok": False, "status": "warming"}
            err = self.queue.failed(r.repo_id)
            if err:
                self._log_search_async(r, repo_root, req, "index_error")
                return {"ok": False, "status": "index_error", "error": err}
            if self.queue.succeeded(r.repo_id):
                # We indexed it and it really has no indexable files.
                self._log_search_async(r, repo_root, req, "empty")
                return {"ok": False, "status": "empty"}
            # count==0 but never indexed this daemon lifetime (fresh restart,
            # or a just-registered worktree). Self-heal: queue the first index
            # rather than falsely reporting "empty" with no remedy.
            self._queue_index(r.repo_id, repoident.repo_root(root), r.bm25)
            return {"ok": False, "status": "warming"}
        t0 = time.time()
        trace = {}
        try:
            results = ri.search(
                req["query"], n_results=req.get("n_results", 5),
                all_files=req.get("all_files", False),
                use_bm25=bool(req.get("use_bm25", False)) or r.bm25 is True,
                bm25_weight=r.bm25_weight, trace=trace)
        except IndexMissingError:
            return {"ok": False, "status": "warming"}
        self._log_search_async(
            r, repo_root, req, "ok" if results else "no_results",
            results=results,
            trace=trace, chunks=count, secs=time.time() - t0)
        resp = {"ok": True, "results": results}
        err = self.queue.failed(r.repo_id)
        if err:
            # Index is populated and usable, but the most recent (re)index
            # attempt failed — surface it; results may be stale.
            resp["warning"] = (f"last index update failed ({err}); results may "
                               f"be stale — run 'code-search reindex'")
        return resp

    def cmd_replay(self, req):
        """Run a query for `insights` (and eval) and return the ranked
        candidates, without chunk text. Read-only: it never registers a
        worktree, never queues an index, never writes to the usage log.
        It does load the embedding model in an idle daemon."""
        repo, query = req.get("repo"), req.get("query")
        n_results = req.get("n_results", 5)
        if not (isinstance(repo, str) and 0 < len(repo) <= 4096
                and isinstance(query, str) and 0 < len(query) <= 4096
                and type(n_results) is int and 1 <= n_results <= 50
                and type(req.get("all_files", False)) is bool
                and type(req.get("use_bm25", False)) is bool):
            return {"ok": False, "error": "bad request"}
        # a weight that is not usable is refused, never replaced: the caller
        # would report the answer under the weight it asked for
        weight = registry.valid_weight(req.get("bm25_weight", 1.0))
        if weight is None:
            return {"ok": False, "error": "bad request"}
        root = Path(repo)
        r = registry.resolve(root)
        if not (r.family_enabled and r.registered):
            return {"ok": False, "error": "not enabled"}
        ri = self._repo_index(r.repo_id, repoident.repo_root(root))
        if ri.count() == 0:
            if r.repo_id in self.queue.pending() \
                    or self.queue.active_repo() == r.repo_id:
                return {"ok": False, "status": "warming"}
            if self.queue.failed(r.repo_id):
                return {"ok": False, "status": "index_error"}
            return {"ok": False, "status": "empty"}
        # An index exists, so the model has been loaded on this machine
        # before: loading it again here needs no download.
        with self.lock:
            err = self.model_error
        self._ensure_model_async()
        if not self.model_ready.is_set():
            return {"ok": False,
                    "status": "index_error" if err is not None else "warming"}
        trace = {}
        try:
            ri.search(query, n_results=n_results,
                      all_files=req.get("all_files", False),
                      use_bm25=req.get("use_bm25", False), trace=trace,
                      replay_bm25=True, bm25_weight=weight)
        except IndexMissingError:
            return {"ok": False, "status": "warming"}
        except ReplayBM25Unavailable:
            return {"ok": False, "status": "bm25_unavailable"}
        keys = ("rank", "path", "start_line", "end_line", "returned",
                "file_type", "lang")
        return {"ok": True, "candidates": [
            {k: c[k] for k in keys} for c in trace.get("candidates", [])]}

    def cmd_reindex(self, req):
        root = Path(req["repo"])
        r = registry.resolve(root)
        if not r.registered:
            return {"ok": False, "error": "not enabled"}
        self._ensure_model_async()
        self._queue_index(r.repo_id, repoident.repo_root(root), r.bm25)
        return {"ok": True}

    def cmd_load_model(self, req):
        """Start the model load if it has not started (used by `doctor`,
        which then polls status for the device)."""
        self._ensure_model_async()
        return {"ok": True}

    def cmd_status(self, req):
        with self.lock:
            watched = {rid: {"path": w["path"],
                             "sessions": sorted(w["sessions"]),
                             "observer": w["watch"].describe()}
                       for rid, w in self.watches.items()}
            if self.model_ready.is_set():
                model = dict(self.model_device, state="ready")
            elif self.model_error is not None:
                model = {"state": "error", "error": self.model_error}
            else:
                model = {"state": "loading" if self.model_loading
                         else "not_loaded"}
        # The cache as THIS process sees it: a daemon keeps the environment
        # of the session that spawned it, which can differ from the CLI's.
        name = offline.DEFAULT_MODEL
        model.update(model=name, revision=offline.MODEL_REVISIONS[name],
                     hub_cache=str(offline.hub_cache_dir()),
                     cached=offline.is_cached(),
                     offline=os.environ.get("HF_HUB_OFFLINE") == "1")
        return {"ok": True, "pid": os.getpid(), "watched": watched,
                "uptime_s": int(time.time() - self.started),
                "queue_pending": self.queue.pending(),
                "queue_active": self.queue.active_repo(),
                "model": model}

    # ---- logging --------------------------------------------------------
    def _log_search_async(self, r, root, req, status, results=(), trace=None,
                          chunks=0, secs=0.0):
        """Hand one search to the usage log without delaying the response:
        the record is built and appended on its own thread. That thread is
        tracked like a request handler so shutdown waits for it (bounded)."""
        try:
            # `doctor` keeps its probe out of the log
            if req.get("no_log") or not usagelog.capture_enabled():
                return
            # what only this moment knows: the finish time and the queue state
            rid = r.repo_id
            pending = (rid in self.queue.pending()
                       or self.queue.active_repo() == rid
                       or bool(self.queue.failed(rid)))
            args = (r, root, req, status, results, trace or {}, chunks, secs,
                    usagelog.now_ts(), pending)
            t = threading.Thread(target=self._log_search, args=args,
                                 name="usage-log", daemon=True)
            with self._handlers_lock:
                self._handlers.add(t)
            t.start()
        except Exception:
            pass

    def _log_search(self, r, root, req, status, results, trace, chunks, secs,
                    ts, pending):
        try:
            session_id = req.get("session_id")
            if not (isinstance(session_id, str)
                    and SESSION_ID_RE.fullmatch(session_id)):
                session_id = None
            n_results = req.get("n_results", 5)
            candidates = []
            if status == "ok":
                for c in trace.get("candidates", []):
                    c = dict(c, block=None)
                    if c["returned"]:
                        # the printed MATCH that contains this chunk
                        for i, row in enumerate(results, 1):
                            if row[0] == c["path"] \
                                    and row[1] <= c["start_line"] \
                                    and c["end_line"] <= row[2]:
                                c["block"] = i
                                break
                    candidates.append(c)
            idx_dir = paths.index_dir(r.repo_id)
            try:
                indexed_at = json.loads(
                    (idx_dir / "index_meta.json").read_text())["indexed_at"]
            except (OSError, ValueError, KeyError, TypeError):
                indexed_at = None
            try:
                model = (idx_dir / "model.txt").read_text().strip()
            except OSError:
                model = None
            # root is the repo root when the caller had it resolved
            head = usagelog.git_out(root, "rev-parse", "HEAD")
            status_out = usagelog.git_out(root, "status", "--porcelain",
                                          "--untracked-files=no")
            event = {
                "v": usagelog.SCHEMA_VERSION, "type": "search", "ts": ts,
                "session_id": session_id, "repo_id": r.repo_id,
                "family_id": r.family_id,
                "search_id": uuid.uuid4().hex,
                "status": status,
                "query": usagelog.scrub_query(req["query"])
                if isinstance(req.get("query"), str) else None,
                "settings": {
                    "n_results": n_results,
                    "all_files": bool(req.get("all_files", False)),
                    # the effective values: the flag or the registry
                    "use_bm25": bool(req.get("use_bm25", False))
                    or r.bm25 is True,
                    "bm25_active": bool(trace.get("bm25_active", False)),
                    "bm25_weight": r.bm25_weight, "rrf_k": RRF_K,
                    "n_candidates": trace.get("n_candidates", 0),
                    "filter": trace.get("filter", "none")},
                "index": {"indexed_at": indexed_at, "chunks": chunks,
                          "model": model, "head": head,
                          "dirty": None if status_out is None
                          else bool(status_out),
                          "pending": pending},
                "build": self.build,
                "latency_ms": int(secs * 1000),
                "result_count": len(results) if status == "ok" else 0,
                "candidates": candidates,
            }
            if not usagelog.append(event, block=False):
                print("[usage-log] search record dropped: log busy or "
                      "not writable", flush=True)
        except Exception as e:
            print(f"[usage-log] search record dropped: {type(e).__name__}",
                  flush=True)
        finally:
            with self._handlers_lock:
                self._handlers.discard(threading.current_thread())

    # ---- housekeeping -----------------------------------------------------
    def prune_loop(self):
        idle_since = time.time()
        while not self.shutting_down.wait(PRUNE_INTERVAL):
            to_stop = []
            to_close = []
            with self.lock:
                for rid in list(self.watches):
                    w = self.watches[rid]
                    w["sessions"] = {p for p in w["sessions"] if _pid_alive(p)}
                    if not w["sessions"]:
                        to_stop.append(w["watch"])
                        del self.watches[rid]
                        ri = self.indexes.pop(rid, None)
                        if ri:
                            to_close.append(ri)
                self._persist_watches()
                empty = not self.watches
            # close/stop outside daemon.lock: close() -> invalidate_caches()
            # can block on _bm25_lock behind a live search's BM25 build (#35).
            for w in to_stop:
                w.stop()
            for ri in to_close:
                ri.close()
            with self.lock:
                live = list(self.indexes.values())
            for ri in live:
                ri.drop_idle_replay_bm25()   # memory only replay used
            # A pending/active index job must block idle-exit even with no
            # watches left: RepoIndex.index() computes all embeddings before
            # the first upsert, so killing it mid-job discards everything
            # and the respawned daemon restarts from zero.
            queue_busy = bool(self.queue.pending()) or self.queue.active()
            if empty and not queue_busy:
                if time.time() - idle_since > IDLE_EXIT_SECONDS:
                    self.shutting_down.set()
            else:
                idle_since = time.time()

    # ---- request dispatch --------------------------------------------------
    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        fn = getattr(self, f"cmd_{cmd}", None)
        if cmd == "shutdown":
            self.shutting_down.set()
            return {"ok": True}
        if fn is None:
            return {"ok": False, "error": f"unknown cmd: {cmd}"}
        try:
            return fn(req)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _serve(daemon: Daemon, srv: socket.socket):
    srv.settimeout(1.0)
    while not daemon.shutting_down.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        t = threading.Thread(target=_handle_conn, args=(daemon, conn),
                             daemon=True)
        with daemon._handlers_lock:
            daemon._handlers.add(t)
        t.start()


def _handle_conn(daemon, conn):
    try:
        with conn:
            conn.settimeout(30.0)
            buf = b""
            try:
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                req = json.loads(buf.split(b"\n")[0])
                resp = daemon.handle(req)
                conn.sendall(json.dumps(resp).encode() + b"\n")
            except (OSError, json.JSONDecodeError):
                pass
    finally:
        with daemon._handlers_lock:
            daemon._handlers.discard(threading.current_thread())


def main():
    paths.ensure_home()
    usagelog.secure_dirs()
    lock_fh = acquire_pid_lock(paths.pid_path())
    if lock_fh is None:
        sys.exit(0)   # another daemon holds the lock; never touch its socket

    daemon = Daemon()
    sock_final = paths.socket_path()
    sock_tmp = sock_final.with_suffix(f".tmp{os.getpid()}")
    for p in (sock_tmp,):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_tmp))
    srv.listen(64)
    os.rename(sock_tmp, sock_final)   # atomic claim — no unlink-before-bind race

    def _term(signum=None, frame=None):
        daemon.shutting_down.set()
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    daemon.restore_watches()
    pruner = threading.Thread(target=daemon.prune_loop, daemon=True)
    pruner.start()

    _serve(daemon, srv)

    # shutdown order: unlink socket -> drain in-flight handlers -> stop
    # watches -> persist -> release lock
    try:
        os.unlink(sock_final)
    except FileNotFoundError:
        pass
    daemon.drain_handlers(time.time() + HANDLER_DRAIN_TIMEOUT)
    with daemon.lock:
        to_stop = [w["watch"] for w in daemon.watches.values()]
        daemon._persist_watches()
    for w in to_stop:
        w.stop()
    daemon.queue.stop()
    lock_fh.close()


if __name__ == "__main__":
    main()
