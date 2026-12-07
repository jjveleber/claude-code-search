# tests/engine/test_daemon.py
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
import pytest
from engine import paths
from tests.engine.test_repoident import make_repo, _git

pytestmark = pytest.mark.slow


def _req(payload, timeout=120.0):
    """Send one request; retry through 'warming' responses."""
    deadline = time.time() + timeout
    while True:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(paths.socket_path()))
            s.sendall(json.dumps(payload).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        resp = json.loads(buf.split(b"\n")[0])
        if resp.get("status") == "warming" and time.time() < deadline:
            time.sleep(1.0)
            continue
        return resp


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    env = dict(os.environ, CODE_SEARCH_HOME=str(tmp_path / "csh"),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    proc = subprocess.Popen([sys.executable, "-m", "engine.daemon"], env=env)
    deadline = time.time() + 30
    while not paths.socket_path().exists():
        assert time.time() < deadline, "daemon socket never appeared"
        assert proc.poll() is None, "daemon died on startup"
        time.sleep(0.2)
    yield proc
    try:
        _req({"cmd": "shutdown"}, timeout=10)
    except OSError:
        pass
    proc.wait(timeout=15)


def test_ping(daemon):
    assert _req({"cmd": "ping"})["ok"]


def test_watch_requires_enabled_repo(daemon, tmp_path):
    repo = make_repo(tmp_path)
    r = _req({"cmd": "watch", "repo": str(repo), "session_pid": os.getpid()})
    assert not r["ok"] and "not enabled" in r["error"]


def test_watch_index_search_unwatch(daemon, tmp_path):
    from engine import registry
    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def authenticate(u, p):\n    return True\n")
    _git("add", ".", cwd=repo)
    registry.enable(repo)
    r = _req({"cmd": "watch", "repo": str(repo), "session_pid": os.getpid()})
    assert r["ok"]
    res = _req({"cmd": "search", "repo": str(repo),
                "query": "authentication", "n_results": 5})
    assert res["ok"] and any("auth.py" in row[0] for row in res["results"])
    st = _req({"cmd": "status"})
    assert st["ok"] and len(st["watched"]) == 1
    assert _req({"cmd": "unwatch", "repo": str(repo),
                 "session_pid": os.getpid()})["ok"]


def test_watch_table_persisted(daemon, tmp_path):
    from engine import registry
    repo = make_repo(tmp_path)
    registry.enable(repo)
    _req({"cmd": "watch", "repo": str(repo), "session_pid": os.getpid()})
    table = json.loads(paths.watches_path().read_text())
    assert any(w["path"] == str(repo.resolve()) for w in table["watches"])


def test_singleton_second_daemon_exits(daemon, tmp_path):
    env = dict(os.environ, CODE_SEARCH_HOME=os.environ["CODE_SEARCH_HOME"],
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    p2 = subprocess.Popen([sys.executable, "-m", "engine.daemon"], env=env)
    assert p2.wait(timeout=15) == 0  # loser exits cleanly, does NOT touch socket
    assert _req({"cmd": "ping"})["ok"]  # original still serving


def test_prune_loop_waits_for_active_queue_job(monkeypatch, tmp_path):
    """Idle-exit must not fire while an index job is queued/running, even
    with zero watches — killing RepoIndex.index() mid-job loses all
    computed embeddings and the respawned daemon restarts from zero."""
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    monkeypatch.setattr(daemon_mod, "IDLE_EXIT_SECONDS", 0.3)
    monkeypatch.setattr(daemon_mod, "PRUNE_INTERVAL", 0.1)

    d = daemon_mod.Daemon()
    started = threading.Event()
    gate = threading.Event()
    def slow_job():
        started.set()
        gate.wait(5)
    d.queue.submit("r1", slow_job)
    assert started.wait(5)

    t = threading.Thread(target=d.prune_loop, daemon=True)
    t.start()
    try:
        time.sleep(1.0)   # several prune cycles, well past IDLE_EXIT_SECONDS
        assert not d.shutting_down.is_set(), \
            "daemon idle-exited while an index job was still active"
    finally:
        gate.set()
        d.shutting_down.set()
        t.join(timeout=5)
        d.queue.stop()


def test_prune_loop_idle_exits_once_queue_and_watches_are_empty(monkeypatch, tmp_path):
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    monkeypatch.setattr(daemon_mod, "IDLE_EXIT_SECONDS", 0.2)
    monkeypatch.setattr(daemon_mod, "PRUNE_INTERVAL", 0.05)

    d = daemon_mod.Daemon()
    t = threading.Thread(target=d.prune_loop, daemon=True)
    t.start()
    try:
        assert d.shutting_down.wait(5), \
            "daemon never idle-exited with an empty queue and no watches"
    finally:
        t.join(timeout=5)
        d.queue.stop()


def test_unwatch_all_removes_watch_and_stops_it(monkeypatch, tmp_path):
    """`disable` uses unwatch_all (not the pid-based unwatch) because the
    CLI's own pid was never registered as a session."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()
    r = d.cmd_watch({"repo": str(repo), "session_pid": os.getpid()})
    assert r["ok"]
    watch = d.watches[reg.repo_id]["watch"]

    resp = d.cmd_unwatch_all({"repo": str(repo)})
    assert resp["ok"]
    assert reg.repo_id not in d.watches
    assert watch._stopped is True

    st = d.cmd_status({})
    assert st["watched"] == {}


def test_unwatch_stops_watch_outside_lock(monkeypatch, tmp_path):
    """RepoWatch.stop() joins the observer thread (up to 5s) — it must never
    be called while daemon.lock is held, or all daemon commands stall on
    WSL2 (issue #35)."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()
    r = d.cmd_watch({"repo": str(repo), "session_pid": os.getpid()})
    assert r["ok"]

    watch = d.watches[reg.repo_id]["watch"]
    real_stop = watch.stop
    stop_calls = []

    def fake_stop():
        acquired = d.lock.acquire(blocking=False)
        assert acquired, "watch.stop() was called while daemon.lock was held"
        d.lock.release()
        stop_calls.append(True)
        real_stop()

    monkeypatch.setattr(watch, "stop", fake_stop)

    resp = d.cmd_unwatch({"repo": str(repo), "session_pid": os.getpid()})
    assert resp["ok"]
    assert stop_calls == [True]


def test_search_returns_empty_for_genuinely_empty_repo(monkeypatch, tmp_path):
    """A repo whose index has been built with zero chunks must report a
    distinct 'empty' status; a repo whose first index is still
    queued/running must keep reporting 'warming' (issue #29)."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()
    d.model_ready.set()

    class FakeRI:
        def count(self):
            return 0

    d.indexes[reg.repo_id] = FakeRI()
    # "built with zero chunks" == an index run that completed successfully but
    # found nothing. That's what distinguishes a genuinely-empty repo from one
    # that has simply never been indexed this daemon lifetime (which now
    # self-heals to 'warming' — see test_search_self_heals_...).
    d.queue._succeeded.add(reg.repo_id)

    resp = d.cmd_search({"repo": str(repo), "query": "x"})
    assert resp == {"ok": False, "status": "empty"}

    d.queue._pending.add(reg.repo_id)
    try:
        resp = d.cmd_search({"repo": str(repo), "query": "x"})
        assert resp == {"ok": False, "status": "warming"}
    finally:
        d.queue._pending.discard(reg.repo_id)

    # A DIFFERENT repo actively indexing must NOT flip this empty repo to
    # 'warming' — the active-repo check is per-repo, not global.
    d.queue._active_repo = "some-other-repo"
    try:
        resp = d.cmd_search({"repo": str(repo), "query": "x"})
        assert resp == {"ok": False, "status": "empty"}
    finally:
        d.queue._active_repo = None

    # This repo's own first index actively running -> 'warming'.
    d.queue._active_repo = reg.repo_id
    try:
        resp = d.cmd_search({"repo": str(repo), "query": "x"})
        assert resp == {"ok": False, "status": "warming"}
    finally:
        d.queue._active_repo = None
    d.queue.stop()


def test_search_reports_index_error_when_first_index_raised(monkeypatch, tmp_path):
    """A repo whose first index run RAISED must not be reported as
    genuinely 'empty' (which claims 'no indexable files' and offers no
    retry) — it must surface as 'index_error' instead."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()
    d.model_ready.set()

    class FakeRI:
        def count(self):
            return 0

    d.indexes[reg.repo_id] = FakeRI()
    d.queue._failed[reg.repo_id] = "ValueError: bad tree-sitter grammar"

    resp = d.cmd_search({"repo": str(repo), "query": "x"})
    assert resp == {"ok": False, "status": "index_error",
                     "error": "ValueError: bad tree-sitter grammar"}
    d.queue.stop()


def test_search_self_heals_when_never_indexed(monkeypatch, tmp_path):
    """count==0 with no index run yet this daemon lifetime (fresh restart, or a
    just-registered worktree) must NOT report 'empty' with no remedy — it must
    queue an index and report 'warming' so the repo self-heals (issue #32 /
    the S-F2 false-empty-after-restart gap)."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()
    d.model_ready.set()

    class FakeRI:
        def count(self):
            return 0
    d.indexes[reg.repo_id] = FakeRI()

    queued = []
    monkeypatch.setattr(d, "_queue_index",
                        lambda rid, root, bm25, **k: queued.append(rid))

    resp = d.cmd_search({"repo": str(repo), "query": "x"})
    assert resp == {"ok": False, "status": "warming"}
    assert queued == [reg.repo_id]   # self-heal queued the first index
    d.queue.stop()


def test_search_reports_index_error_on_model_load_failure(monkeypatch, tmp_path):
    """If the embedding model fails to load, search must surface 'index_error'
    rather than polling 'warming' to a dead-end timeout with a useless remedy."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    registry.enable(repo)

    d = daemon_mod.Daemon()
    monkeypatch.setattr(d, "_ensure_model_async", lambda: None)  # don't retry
    with d.lock:
        d.model_error = "OSError: no network"   # model_ready stays unset

    resp = d.cmd_search({"repo": str(repo), "query": "x"})
    assert resp["status"] == "index_error"
    assert "embedding model unavailable" in resp["error"]
    assert "OSError: no network" in resp["error"]
    d.queue.stop()


def test_unwatch_all_stops_and_closes_whole_family(monkeypatch, tmp_path):
    """disable is per-family: unwatch_all must stop every watch and close every
    RepoIndex for the rids the CLI passes (not just the cwd's), and report the
    queue drained so the CLI may purge — closing the sibling-worktree leak."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    registry.enable(repo)

    d = daemon_mod.Daemon()

    class FakeWatch:
        def __init__(self):
            self.stopped = False
        def stop(self):
            self.stopped = True

    class FakeRI:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True
        def is_closed(self):
            return self.closed

    w_a, w_b = FakeWatch(), FakeWatch()
    ri_a, ri_b = FakeRI(), FakeRI()
    with d.lock:
        d.watches["ridA"] = {"path": str(repo), "sessions": {1}, "watch": w_a}
        d.watches["ridB"] = {"path": str(repo), "sessions": {2}, "watch": w_b}
        d.indexes["ridA"] = ri_a
        d.indexes["ridB"] = ri_b

    resp = d.cmd_unwatch_all({"repo": str(repo), "rids": ["ridA", "ridB"]})
    assert resp == {"ok": True}       # queue idle -> drained
    assert w_a.stopped and w_b.stopped
    assert ri_a.closed and ri_b.closed
    assert not d.watches and "ridA" not in d.indexes and "ridB" not in d.indexes
    d.queue.stop()


def test_unwatch_all_drains_active_index_job_before_closing(monkeypatch, tmp_path):
    """A job that already passed the start-of-job disabled-check and is
    mid-write when disable lands must finish before cmd_unwatch_all closes
    the RepoIndex — otherwise the CLI's rmtree (which runs right after
    unwatch_all returns) can race a live write. Wires watch/index state
    directly rather than going through cmd_watch, whose real catch-up job
    would block forever on model_ready (never set in this test) — same
    trick as test_queued_index_job_skipped_for_disabled_repo below."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)

    d = daemon_mod.Daemon()

    class FakeWatch:
        def __init__(self):
            self.stopped = False
        def stop(self):
            self.stopped = True

    class FakeRI:
        def __init__(self):
            self.closed_at = None
        def close(self):
            self.closed_at = time.time()
        def is_closed(self):
            return self.closed_at is not None

    fake_watch = FakeWatch()
    fake_ri = FakeRI()
    with d.lock:
        d.watches[reg.repo_id] = {"path": str(repo), "sessions": {os.getpid()},
                                   "watch": fake_watch}
        d.indexes[reg.repo_id] = fake_ri

    started = threading.Event()
    gate = threading.Event()
    finished_at = {}

    def slow_job():
        started.set()
        gate.wait(5)
        finished_at["t"] = time.time()

    d.queue.submit(reg.repo_id, slow_job)  # simulates a job already in-flight
    assert started.wait(5)

    result = {}
    def call_unwatch_all():
        result["resp"] = d.cmd_unwatch_all({"repo": str(repo)})

    t = threading.Thread(target=call_unwatch_all)
    t.start()
    try:
        time.sleep(0.3)
        assert t.is_alive(), \
            "unwatch_all returned before the active index job finished"
        assert fake_ri.closed_at is None, \
            "RepoIndex was closed while an index job was still writing to it"
    finally:
        gate.set()
        t.join(timeout=5)

    assert not t.is_alive()
    assert result["resp"]["ok"]
    assert fake_watch.stopped is True
    assert not d.queue.active() and not d.queue.pending()
    assert fake_ri.closed_at is not None
    assert fake_ri.closed_at >= finished_at["t"], \
        "RepoIndex was closed before the in-flight job actually finished"

    d.queue.stop()


def test_queued_index_job_skipped_for_disabled_repo(monkeypatch, tmp_path):
    """A job queued for a repo that is no longer registered (disable raced
    a stale on_change / catch-up index) must not recreate the just-purged
    index directory."""
    from engine import daemon as daemon_mod, registry, repoident
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def f(): pass\n")
    _git("add", ".", cwd=repo)
    r = registry.enable(repo)
    registry.disable(repo)   # repo no longer registered

    d = daemon_mod.Daemon()
    d._queue_index(r.repo_id, repoident.repo_root(repo), r.bm25)
    d.queue.stop()   # drains synchronously; job must skip immediately

    idx_dir = paths.index_dir(r.repo_id)
    assert not idx_dir.exists(), \
        "index job ran against a disabled repo and recreated its index dir"


def test_cmd_watch_clone_serialized_through_queue(monkeypatch, tmp_path):
    """#30: cmd_watch must not clone a worktree's seed index inline (it can copy
    a torn sqlite while the main repo is mid-reindex). The clone must be routed
    through IndexQueue so it serializes behind the active index job."""
    from engine import daemon as daemon_mod, registry, repoident
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def f(): pass\n")
    _git("add", ".", cwd=repo)
    r_main = registry.enable(repo)
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", cwd=repo)

    r_wt = registry.resolve(wt)
    assert r_wt.repo_id != r_main.repo_id, "worktree must get a distinct repo_id"
    main_idx = paths.index_dir(r_wt.main_repo_id)
    main_idx.mkdir(parents=True)
    (main_idx / "sentinel").write_text("x")   # proves the clone copied main's index
    wt_idx = paths.index_dir(r_wt.repo_id)

    d = daemon_mod.Daemon()
    d.model_ready.set()
    monkeypatch.setattr(daemon_mod.RepoIndex, "index",
                        lambda self, use_bm25=False: {"upserted": 0, "deleted": 0})

    # Occupy the single queue worker with a blocking job.
    gate = threading.Event()
    started = threading.Event()
    d.queue.submit("blocker", lambda: (started.set(), gate.wait(5)))
    assert started.wait(5), "blocker job never started"

    d.cmd_watch({"repo": str(wt), "session_pid": os.getpid()})
    assert not wt_idx.exists(), \
        "clone ran inline in the handler instead of behind the queue's active job"

    gate.set()
    d.queue.stop()   # drain: blocker returns, then the seed-clone + catch-up runs
    assert (wt_idx / "sentinel").exists(), \
        "queued job never seeded the worktree index from main"

    with d.lock:
        stops = [w["watch"] for w in d.watches.values()]
    for w in stops:
        w.stop()


def test_shutdown_drains_inflight_handler(monkeypatch, tmp_path):
    """#37: on shutdown the daemon must wait for an in-flight request handler
    to finish instead of tearing it down mid-response."""
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    paths.ensure_home()
    d = daemon_mod.Daemon()

    entered = threading.Event()
    gate = threading.Event()

    def slow_handle(req):
        entered.set()
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(d, "handle", slow_handle)

    sock = paths.socket_path()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock))
    srv.listen(8)
    serve_t = threading.Thread(target=daemon_mod._serve, args=(d, srv), daemon=True)
    serve_t.start()

    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.connect(str(sock))
    c.sendall(b'{"cmd":"ping"}\n')
    assert entered.wait(5), "handler never began"

    d.shutting_down.set()
    serve_t.join(5)                      # accept loop stops
    with d._handlers_lock:
        assert len(d._handlers) == 1, "in-flight handler not tracked"

    threading.Thread(target=lambda: (time.sleep(0.2), gate.set()),
                     daemon=True).start()
    d.drain_handlers(time.time() + 5)
    with d._handlers_lock:
        assert d._handlers == set(), "handler still live after drain"
    c.close()
    srv.close()


def test_drain_handlers_is_bounded(monkeypatch, tmp_path):
    """#37: drain must not hang shutdown on a stuck handler — it honors a
    deadline."""
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    d = daemon_mod.Daemon()

    stuck = threading.Event()   # never set within the deadline
    t = threading.Thread(target=lambda: stuck.wait(30), daemon=True)
    with d._handlers_lock:
        d._handlers.add(t)
    t.start()

    t0 = time.monotonic()
    d.drain_handlers(time.time() + 0.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 3, "drain ignored its deadline"
    stuck.set()
    t.join(1)


def test_restore_watches_on_startup(monkeypatch, tmp_path):
    """A pre-existing watches.json with a live pid must be restored, not crash
    the daemon (regression: restore_watches used to call a nonexistent
    self._watch(path, pid))."""
    from engine import registry

    home = tmp_path / "csh"
    monkeypatch.setenv("CODE_SEARCH_HOME", str(home))
    repo = make_repo(tmp_path)
    r = registry.enable(repo)

    watches_file = paths.watches_path()
    watches_file.parent.mkdir(parents=True, exist_ok=True)
    watches_file.write_text(json.dumps({"watches": [
        {"repo_id": r.repo_id, "path": str(repo.resolve()),
         "sessions": [os.getpid()]}]}))

    env = dict(os.environ, CODE_SEARCH_HOME=str(home),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    proc = subprocess.Popen([sys.executable, "-m", "engine.daemon"], env=env)
    try:
        deadline = time.time() + 30
        while not paths.socket_path().exists():
            assert time.time() < deadline, "daemon socket never appeared"
            assert proc.poll() is None, "daemon died on startup"
            time.sleep(0.2)

        st = _req({"cmd": "status"})
        assert st["ok"]
        assert r.repo_id in st["watched"]
        assert st["watched"][r.repo_id]["path"] == str(repo.resolve())
    finally:
        try:
            _req({"cmd": "shutdown"}, timeout=10)
        except OSError:
            pass
        proc.wait(timeout=15)


def test_status_reports_model_state_and_device(monkeypatch, tmp_path):
    """`doctor` reads the device the model actually loaded on from status."""
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    d = daemon_mod.Daemon()

    def model():
        m = d.cmd_status({})["model"]
        return {k: m[k] for k in m if k in ("state", "device", "name", "error")}
    try:
        assert model() == {"state": "not_loaded"}
        with d.lock:
            d.model_loading = True
        assert model() == {"state": "loading"}
        with d.lock:
            d.model_loading = False
            d.model_error = "OSError: no network"
        assert model() == {"state": "error", "error": "OSError: no network"}
        with d.lock:
            d.model_error = None
            d.model_device = {"device": "cuda:0", "name": "Some GPU"}
        d.model_ready.set()
        assert model() == {"state": "ready", "device": "cuda:0",
                           "name": "Some GPU"}
    finally:
        d.queue.stop()


def test_status_reports_the_daemons_own_model_cache(monkeypatch, tmp_path):
    """The daemon answers for its own environment: doctor must not guess the
    cache location from the CLI's."""
    from engine import daemon as daemon_mod, offline
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    d = daemon_mod.Daemon()
    try:
        m = d.cmd_status({})["model"]
        assert m["model"] == "nomic-ai/CodeRankEmbed"
        assert m["revision"] == offline.MODEL_REVISIONS[m["model"]]
        assert m["hub_cache"] == str(tmp_path / "hub")
        assert m["cached"] is False and m["offline"] is False
        snap = offline.model_cache_dir() / "snapshots" / m["revision"]
        for f in offline._MODEL_FILES:
            (snap / f).parent.mkdir(parents=True, exist_ok=True)
            (snap / f).write_text("x")
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        m = d.cmd_status({})["model"]
        assert m["cached"] is True and m["offline"] is True
    finally:
        d.queue.stop()


def test_search_reports_model_error_even_though_it_retries(monkeypatch, tmp_path):
    """Every search asks for the model again, and a new attempt clears the
    last error. The search must read the error first, or it would answer
    'warming' forever after a failed load."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    registry.enable(repo)
    d = daemon_mod.Daemon()
    retries = []

    def ensure():   # what the real one does on a new attempt
        retries.append(1)
        with d.lock:
            d.model_error = None
            d.model_loading = True
    monkeypatch.setattr(d, "_ensure_model_async", ensure)
    with d.lock:
        d.model_error = "OSError: no network"
    try:
        resp = d.cmd_search({"repo": str(repo), "query": "x"})
        assert resp["status"] == "index_error"
        assert "OSError: no network" in resp["error"]
        assert retries == [1]            # the next demand still retries
        # while that retry is loading, the answer is "warming" again
        assert d.cmd_search({"repo": str(repo), "query": "x"})["status"] \
            == "warming"
    finally:
        d.queue.stop()


def test_search_with_no_log_is_not_written_to_usage_log(monkeypatch, tmp_path):
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)
    d = daemon_mod.Daemon()
    d.model_ready.set()

    class FakeIndex:
        def count(self): return 1
        def search(self, *a, **k): return []
    d.indexes[reg.repo_id] = FakeIndex()
    log = paths.logs_dir() / "search_usage.jsonl"
    try:
        req = {"repo": str(repo), "query": "x"}
        assert d.cmd_search(dict(req, no_log=True))["ok"]
        assert not log.exists()
        assert d.cmd_search(req)["ok"]
        assert len(log.read_text().splitlines()) == 1
    finally:
        d.queue.stop()


def test_load_model_cmd_starts_the_load(monkeypatch, tmp_path):
    from engine import daemon as daemon_mod
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    d = daemon_mod.Daemon()
    called = []
    monkeypatch.setattr(d, "_ensure_model_async", lambda: called.append(1))
    try:
        assert d.handle({"cmd": "load_model"}) == {"ok": True}
        assert called == [1]
    finally:
        d.queue.stop()


def test_status_reports_observer_alive(monkeypatch, tmp_path):
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)
    d = daemon_mod.Daemon()
    monkeypatch.setattr(d, "_ensure_model_async", lambda: None)
    monkeypatch.setattr(d, "_queue_index", lambda *a, **k: None)
    try:
        d.cmd_watch({"repo": str(repo), "session_pid": os.getpid()})
        obs = d.cmd_status({})["watched"][reg.repo_id]["observer"]
        assert obs["alive"] is True and "Observer" in obs["kind"]
    finally:
        d.cmd_unwatch_all({"repo": str(repo)})
        d.queue.stop()


def test_loaded_model_records_its_device(daemon):
    """Real load: status must name the device the model is on."""
    _req({"cmd": "load_model"})
    deadline = time.time() + 300
    while True:
        model = _req({"cmd": "status"})["model"]
        if model["state"] == "ready" or time.time() > deadline:
            break
        assert model["state"] != "error", model
        time.sleep(1.0)
    assert model["state"] == "ready"
    assert model["device"].split(":")[0] in ("cpu", "cuda", "mps")
