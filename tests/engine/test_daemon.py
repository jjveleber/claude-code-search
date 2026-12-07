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
        with d._handlers_lock:
            assert not d._handlers, "no logging thread for a no_log search"
        assert not log.exists()
        assert d.cmd_search(req)["ok"]
        # the record is written after the response, on its own thread
        assert len(_search_records(d)) == 1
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


# ---- usage log: schema v2 search records ------------------------------------
def _search_records(d=None, want=1, timeout=10.0):
    """The logged search records. The record is written after the response,
    on its own thread, so wait for it (bounded)."""
    from engine import usagelog
    deadline = time.time() + timeout
    while True:
        if d is not None:
            with d._handlers_lock:
                threads = list(d._handlers)
            for t in threads:
                t.join(timeout)
        events, skipped = usagelog.read_events()
        recs = [e for e in events if e["type"] == "search"]
        if len(recs) >= want or time.time() > deadline:
            assert skipped == 0
            return recs
        time.sleep(0.05)


class _FakeTraceRI:
    """Stands in for RepoIndex: two chunks of one file merged into MATCH 1,
    one chunk of another file as MATCH 2, one candidate not returned."""
    def __init__(self, results=None):
        self.results = results

    def count(self):
        return 7

    def search(self, query, n_results=5, all_files=False, use_bm25=False,
               trace=None, bm25_weight=1.0):
        self.settings = (use_bm25, bm25_weight)
        if self.results is not None:
            trace.update(candidates=[], bm25_active=False, n_candidates=7,
                         filter="file_type")
            return self.results

        def cand(rank, path, start, end, returned=True):
            return {"rank": rank, "returned": returned,
                    "chunk_id": f"{path}::{rank}", "path": path,
                    "start_line": start, "end_line": end, "file_type": "prod",
                    "lang": "python", "hash": "0123456789abcdef",
                    "sem_rank": rank, "sem_dist": 0.1 * rank,
                    "bm25_rank": None, "bm25_score": None, "rrf": None}
        trace.update(
            candidates=[cand(1, "b.py", 1, 10), cand(2, "a.py", 30, 40),
                        cand(3, "a.py", 41, 50),
                        cand(4, "c.py", 1, 5, returned=False)],
            bm25_active=False, n_candidates=7, filter="file_type")
        return [["a.py", 30, 50, "CHUNKTEXTCANARY a", "prod"],
                ["b.py", 1, 10, "CHUNKTEXTCANARY b", "prod"]]


def _inproc_daemon(monkeypatch, tmp_path, ri):
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)
    d = daemon_mod.Daemon()
    d.model_ready.set()
    d.indexes[reg.repo_id] = ri
    return d, repo, reg


def test_search_record_block_matches_printed_results(monkeypatch, tmp_path):
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    resp = d.cmd_search({"repo": str(repo), "query": "idle exit",
                         "n_results": 3, "session_id": "sess-1"})
    assert resp["ok"] and len(resp["results"]) == 2
    (rec,) = _search_records(d)
    d.queue.stop()
    assert rec["status"] == "ok" and rec["result_count"] == 2
    assert rec["session_id"] == "sess-1"
    # printed order is path order, relevance order is rank: both are kept
    assert [(c["rank"], c["path"], c["returned"], c["block"])
            for c in rec["candidates"]] == [
        (1, "b.py", True, 2), (2, "a.py", True, 1), (3, "a.py", True, 1),
        (4, "c.py", False, None)]
    assert rec["settings"] == {
        "n_results": 3, "all_files": False, "use_bm25": False,
        "bm25_active": False, "bm25_weight": 1.0, "rrf_k": 60,
        "n_candidates": 7, "filter": "file_type"}
    assert rec["index"]["chunks"] == 7 and rec["index"]["pending"] is False
    raw = paths.usage_log_path().read_text()
    assert "CHUNKTEXTCANARY" not in raw, "chunk text must never be logged"


def test_search_record_no_results_and_null_session(monkeypatch, tmp_path):
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI([]))
    for sid in (None, "unknown value; rm -rf", 17):
        req = {"repo": str(repo), "query": "nothing like this"}
        if sid is not None:
            req["session_id"] = sid
        resp = d.cmd_search(req)
        assert resp["ok"] and resp["results"] == []
    recs = _search_records(d, want=3)
    d.queue.stop()
    assert len(recs) == 3
    for rec in recs:
        assert rec["status"] == "no_results"
        assert rec["candidates"] == [] and rec["result_count"] == 0
        assert rec["session_id"] is None
        assert rec["settings"]["n_results"] == 5
    raw = paths.usage_log_path().read_text()
    assert "rm -rf" not in raw


def test_search_record_for_empty_and_index_error(monkeypatch, tmp_path):
    class Empty:
        def count(self):
            return 0
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, Empty())
    d.queue._succeeded.add(reg.repo_id)
    assert d.cmd_search({"repo": str(repo), "query": "x"})["status"] == "empty"
    d.queue._succeeded.discard(reg.repo_id)
    d.queue._failed[reg.repo_id] = "ValueError: boom"
    assert d.cmd_search({"repo": str(repo), "query": "x"})["status"] \
        == "index_error"
    # warming is polled every 2 s by the client: never logged
    del d.queue._failed[reg.repo_id]
    d.queue._pending.add(reg.repo_id)
    assert d.cmd_search({"repo": str(repo), "query": "x"})["status"] == "warming"
    d.queue._pending.discard(reg.repo_id)
    recs = _search_records(d, want=2)
    d.queue.stop()
    assert [r["status"] for r in recs] == ["empty", "index_error"]
    for rec in recs:
        assert rec["candidates"] == [] and rec["result_count"] == 0
        assert rec["index"]["chunks"] == 0
        assert rec["index"]["indexed_at"] is None
    assert recs[1]["index"]["pending"] is True     # the last index run failed


def test_search_response_is_not_delayed_by_logging(monkeypatch, tmp_path):
    """head and dirty come from git, which can be slow on a large repo. That
    work happens after the response, never before it."""
    from engine import daemon as daemon_mod, usagelog
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    calls = []

    def slow_git(root, *args):
        calls.append(args)
        time.sleep(0.7)
        return None

    monkeypatch.setattr(usagelog, "git_out", slow_git)
    t0 = time.time()
    resp = d.cmd_search({"repo": str(repo), "query": "q"})
    took = time.time() - t0
    assert resp["ok"]
    after_response = usagelog.now_ts()
    assert took < 0.5, f"response waited for the usage log ({took:.2f}s)"
    assert not paths.usage_log_path().exists(), "record written before response"
    (rec,) = _search_records(d)
    d.queue.stop()
    assert len(calls) == 2
    assert rec["index"]["head"] is None and rec["index"]["dirty"] is None
    # ts is when the search finished, not when the record was written
    assert rec["ts"] <= after_response


def test_capture_false_writes_no_search_record(monkeypatch, tmp_path):
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    paths.config_path().write_text(json.dumps({"capture": False}))
    assert d.cmd_search({"repo": str(repo), "query": "q"})["ok"]
    with d._handlers_lock:
        assert not d._handlers, "no logging thread when capture is off"
    assert not paths.usage_log_path().exists()
    paths.config_path().write_text(json.dumps({"capture": True}))
    assert d.cmd_search({"repo": str(repo), "query": "q"})["ok"]
    assert len(_search_records(d)) == 1
    d.queue.stop()


def test_dropped_search_record_is_reported_not_raised(monkeypatch, tmp_path,
                                                      capsys):
    from engine import usagelog
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    seen = []
    monkeypatch.setattr(usagelog, "append",
                        lambda event, block=True: seen.append(block) or False)
    assert d.cmd_search({"repo": str(repo), "query": "q"})["ok"]
    _search_records(d, want=0)
    d.queue.stop()
    assert seen == [False], "the daemon must never block on the usage log"
    assert "[usage-log] search record dropped" in capsys.readouterr().out


def test_real_search_writes_full_v2_record(daemon, tmp_path):
    from engine import registry
    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def authenticate(u, p):\n    return True\n")
    (repo / "README.md").write_text("# docs\nauthenticate users here\n")
    _git("add", ".", cwd=repo)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "more",
         cwd=repo)
    reg = registry.enable(repo)
    assert _req({"cmd": "watch", "repo": str(repo),
                 "session_pid": os.getpid()})["ok"]
    res = _req({"cmd": "search", "repo": str(repo), "query": "authentication",
                "n_results": 5, "session_id": None})
    assert res["ok"] and res["results"]
    (rec,) = _search_records()
    assert set(rec) == {
        "v", "type", "ts", "session_id", "repo_id", "family_id", "search_id",
        "status", "query", "settings", "index", "build", "latency_ms",
        "result_count", "candidates"}
    assert rec["v"] == 2 and rec["type"] == "search" and rec["status"] == "ok"
    assert rec["session_id"] is None
    assert rec["repo_id"] == reg.repo_id and rec["family_id"] == reg.family_id
    assert len(rec["search_id"]) == 32 and int(rec["search_id"], 16) >= 0
    assert rec["query"] == "authentication"
    assert rec["settings"] == {
        "n_results": 5, "all_files": False, "use_bm25": False,
        "bm25_active": False, "bm25_weight": 1.0, "rrf_k": 60,
        "n_candidates": 3, "filter": "file_type"}
    idx = rec["index"]
    assert set(idx) == {"indexed_at", "chunks", "model", "head", "dirty",
                        "pending"}
    assert idx["chunks"] == 3 and idx["model"] == "nomic-ai/CodeRankEmbed"
    assert idx["indexed_at"].endswith("Z") and idx["indexed_at"] <= rec["ts"]
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert idx["head"] == head and len(head) == 40
    assert idx["dirty"] is False and idx["pending"] is False
    manifest = json.loads((Path(__file__).resolve().parents[2]
                           / ".claude-plugin" / "plugin.json").read_text())
    assert rec["build"]["version"] == manifest["version"]
    assert set(rec["build"]) == {"version", "commit"}
    assert isinstance(rec["latency_ms"], int)
    assert rec["result_count"] == len(res["results"])
    # README.md is a doc: filtered out, so not a candidate
    assert sorted(c["path"] for c in rec["candidates"]) == ["a.py", "auth.py"]
    for c in rec["candidates"]:
        assert c["returned"] is True
        row = res["results"][c["block"] - 1]
        assert row[0] == c["path"] and row[1] <= c["start_line"] \
            and c["end_line"] <= row[2]
    raw = paths.usage_log_path().read_text()
    assert "return True" not in raw, "chunk text must never be logged"
    assert oct(paths.usage_log_path().stat().st_mode & 0o777) == "0o600"
    assert oct(paths.home().stat().st_mode & 0o777) == "0o700"

    # a tracked file modified after the commit: dirty
    (repo / "auth.py").write_text("def authenticate(u, p):\n    return False\n")
    assert _req({"cmd": "search", "repo": str(repo), "query": "zzz",
                 "n_results": 1})["ok"]
    recs = _search_records(want=2)
    assert recs[1]["index"]["dirty"] is True
    assert [c["returned"] for c in recs[1]["candidates"]] == [True, False]
    assert [c["block"] for c in recs[1]["candidates"]] == [1, None]


# ---- replay (insights and eval; spec 4.7) ------------------------------------
class _FakeReplayRI(_FakeTraceRI):
    def __init__(self, results=None, raises=None):
        super().__init__(results)
        self.raises = raises
        self.calls = []
        self.weights = []

    def search(self, query, n_results=5, all_files=False, use_bm25=False,
               trace=None, replay_bm25=False, bm25_weight=1.0):
        self.calls.append((query, n_results, all_files, use_bm25, replay_bm25))
        self.weights.append(bm25_weight)
        if self.raises is not None:
            raise self.raises
        return super().search(query, n_results, all_files, use_bm25, trace)


def test_replay_returns_ranked_candidates_without_text(monkeypatch, tmp_path):
    ri = _FakeReplayRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    registry_before = paths.registry_path().read_bytes()
    resp = d.handle({"cmd": "replay", "repo": str(repo), "query": "idle exit",
                     "n_results": 3, "all_files": False, "use_bm25": True})
    assert resp == {"ok": True, "candidates": [
        {"rank": 1, "path": "b.py", "start_line": 1, "end_line": 10,
         "returned": True, "file_type": "prod", "lang": "python"},
        {"rank": 2, "path": "a.py", "start_line": 30, "end_line": 40,
         "returned": True, "file_type": "prod", "lang": "python"},
        {"rank": 3, "path": "a.py", "start_line": 41, "end_line": 50,
         "returned": True, "file_type": "prod", "lang": "python"},
        {"rank": 4, "path": "c.py", "start_line": 1, "end_line": 5,
         "returned": False, "file_type": "prod", "lang": "python"}]}
    assert "CHUNKTEXTCANARY" not in json.dumps(resp)
    assert ri.calls == [("idle exit", 3, False, True, True)]
    # read-only: no usage record, no logging thread, nothing queued
    with d._handlers_lock:
        assert not d._handlers
    assert not paths.usage_log_path().exists()
    assert d.queue.pending() == [] and not d.queue.active()
    assert paths.registry_path().read_bytes() == registry_before
    # defaults
    d.handle({"cmd": "replay", "repo": str(repo), "query": "q"})
    assert ri.calls[-1] == ("q", 5, False, False, True)
    d.queue.stop()


def test_replay_never_registers_a_worktree_or_queues_an_index(monkeypatch,
                                                             tmp_path):
    from engine import registry
    ri = _FakeReplayRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", "-q", cwd=repo)
    before = paths.registry_path().read_bytes()
    # an unregistered worktree of an enabled family: a search would register
    # it and queue its first index, replay does neither
    assert d.handle({"cmd": "replay", "repo": str(wt), "query": "q"}) \
        == {"ok": False, "error": "not enabled"}
    assert d.handle({"cmd": "replay", "repo": str(tmp_path), "query": "q"}) \
        == {"ok": False, "error": "not enabled"}
    assert paths.registry_path().read_bytes() == before
    assert not registry.resolve(wt).registered
    assert d.queue.pending() == [] and not d.queue.active()
    assert ri.calls == []
    d.queue.stop()


def test_replay_statuses(monkeypatch, tmp_path):
    from engine.repo_index import IndexMissingError, ReplayBM25Unavailable

    class Empty:
        def count(self):
            return 0
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, Empty())
    req = {"cmd": "replay", "repo": str(repo), "query": "q", "use_bm25": True}
    # never indexed in this daemon's lifetime: a search would queue the first
    # index, replay only reports
    assert d.handle(req) == {"ok": False, "status": "empty"}
    assert d.queue.pending() == [] and not d.queue.active()
    d.queue._pending.add(reg.repo_id)
    assert d.handle(req) == {"ok": False, "status": "warming"}
    d.queue._pending.discard(reg.repo_id)
    d.queue._failed[reg.repo_id] = "ValueError: boom"
    assert d.handle(req) == {"ok": False, "status": "index_error"}
    del d.queue._failed[reg.repo_id]

    d.indexes[reg.repo_id] = _FakeReplayRI(raises=ReplayBM25Unavailable("x"))
    assert d.handle(req) == {"ok": False, "status": "bm25_unavailable"}
    d.indexes[reg.repo_id] = _FakeReplayRI(raises=IndexMissingError("x"))
    assert d.handle(req) == {"ok": False, "status": "warming"}

    # model not loaded: warming, or index_error after a failed load
    d.indexes[reg.repo_id] = _FakeReplayRI()
    d.model_ready.clear()
    monkeypatch.setattr(d, "_ensure_model_async", lambda: None)
    assert d.handle(req) == {"ok": False, "status": "warming"}
    d.model_error = "OSError: offline"
    assert d.handle(req) == {"ok": False, "status": "index_error"}
    assert not paths.usage_log_path().exists()
    d.queue.stop()


def test_real_replay_with_bm25_writes_nothing(daemon, tmp_path):
    from engine import registry
    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def authenticate(u, p):\n    return True\n")
    _git("add", ".", cwd=repo)
    reg = registry.enable(repo)
    assert _req({"cmd": "watch", "repo": str(repo),
                 "session_pid": os.getpid()})["ok"]
    # wait for the first index through a (logged) search
    assert _req({"cmd": "search", "repo": str(repo), "query": "warm up"})["ok"]
    idx = paths.index_dir(reg.repo_id)
    before = sorted(str(p.relative_to(idx)) for p in idx.rglob("*"))
    assert "bm25_corpus.json" not in before

    for use_bm25 in (False, True):
        resp = _req({"cmd": "replay", "repo": str(repo),
                     "query": "authenticate", "n_results": 5,
                     "all_files": False, "use_bm25": use_bm25})
        assert resp["ok"], resp
        assert [c["rank"] for c in resp["candidates"]] \
            == list(range(1, len(resp["candidates"]) + 1))
        assert "auth.py" in [c["path"] for c in resp["candidates"]]
        for c in resp["candidates"]:
            assert set(c) == {"rank", "path", "start_line", "end_line",
                              "returned", "file_type", "lang"}
        assert "return True" not in json.dumps(resp)
    assert sorted(str(p.relative_to(idx)) for p in idx.rglob("*")) == before

    # the replay's in-memory BM25 is not the search's: a real --bm25 search
    # in the same daemon still has no corpus to fuse
    assert _req({"cmd": "search", "repo": str(repo), "query": "authenticate",
                 "use_bm25": True})["ok"]
    recs = _search_records(want=2)
    assert [r["query"] for r in recs] == ["warm up", "authenticate"]
    assert recs[1]["settings"]["use_bm25"] is True
    assert recs[1]["settings"]["bm25_active"] is False


# ---- review round ----------------------------------------------------------
def test_search_record_query_has_no_outside_paths(monkeypatch, tmp_path):
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    assert d.cmd_search({"repo": str(repo),
                         "query": "auth in /Users/alice/proj ~/x ../up"})["ok"]
    (rec,) = _search_records(d)
    d.queue.stop()
    assert rec["query"] == "auth in <abs> <abs> <abs>"
    assert "alice" not in paths.usage_log_path().read_text()


def test_log_thread_git_calls_take_no_locks_and_spawn_no_extra_git(
        monkeypatch, tmp_path):
    """`git status` after a search must not take .git/index.lock (a concurrent
    `git add` would fail), and the log thread asks git two things only."""
    real = subprocess.run
    seen = []

    def spy(argv, *a, **kw):
        if argv and argv[0] == "git" \
                and threading.current_thread().name == "usage-log":
            seen.append((list(argv), kw.get("env")))
        return real(argv, *a, **kw)

    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    monkeypatch.setattr(subprocess, "run", spy)
    assert d.cmd_search({"repo": str(repo), "query": "q"})["ok"]
    (rec,) = _search_records(d)
    d.queue.stop()
    assert len(rec["index"]["head"]) == 40 and rec["index"]["dirty"] is False
    assert [argv[4] for argv, _ in seen] == ["rev-parse", "status"], seen
    for argv, env in seen:
        assert argv[:2] == ["git", "--no-optional-locks"], argv
        assert env["GIT_OPTIONAL_LOCKS"] == "0"


def test_search_status_does_not_touch_the_git_index(monkeypatch, tmp_path):
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    index = repo / ".git" / "index"
    os.utime(repo / "a.py")           # stale stat info: plain status rewrites
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    assert d.cmd_search({"repo": str(repo), "query": "q"})["ok"]
    _search_records(d)
    d.queue.stop()
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


@pytest.mark.parametrize("words", [
    ["how", "/api/users", "route", "works"],
    ["~/.config", "loader"],
    ["two words /home/alice/x", "../up"],
    ["--", "--flag=/abs", "q"],
])
def test_stored_query_equals_the_hook_search_pattern(monkeypatch, tmp_path,
                                                     words):
    """The join between a search record and the Bash event of the same
    command is on text: the daemon's `query` and the hook's segment `pattern`
    must be the same string, also when a term was replaced by <abs>."""
    import argparse
    import shlex
    from engine import capture
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, _FakeTraceRI())
    # the query as the CLI builds it from its arguments
    p = argparse.ArgumentParser()
    p.add_argument("query", nargs="+")
    p.add_argument("--top", type=int, default=5)
    query = " ".join(p.parse_args(words).query)
    assert d.cmd_search({"repo": str(repo), "query": query})["ok"]
    (rec,) = _search_records(d)
    d.queue.stop()
    command = "code-search search " + " ".join(shlex.quote(w) for w in words)
    kind, (seg,) = capture.bash_segments(command, str(repo), str(repo))
    assert kind == "search"
    assert seg["pattern"] == rec["query"]
    if any(w.startswith(("/", "~", "..")) for w in " ".join(words).split()):
        assert "<abs>" in rec["query"]


# ---- effective search settings (step 11; spec 5.5) ---------------------------
TUNED = {"at": "2026-12-01T10:00:00Z", "queries": 60, "mrr_before": 0.3,
         "mrr_after": 0.6, "previous": {"bm25": False, "bm25_weight": 1.0}}


def test_search_uses_the_flag_or_the_registry_and_logs_what_it_used(
        monkeypatch, tmp_path):
    from engine import registry
    ri = _FakeTraceRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    req = {"repo": str(repo), "query": "idle exit"}
    # defaults: no BM25, weight 1.0
    assert d.cmd_search(dict(req))["ok"]
    assert ri.settings == (False, 1.0)
    # the caller's flag alone
    assert d.cmd_search(dict(req, use_bm25=True))["ok"]
    assert ri.settings == (True, 1.0)
    # the registry alone, as `tune --apply` writes it
    registry.set_search_settings(repo, True, 2.0, TUNED)
    assert d.cmd_search(dict(req))["ok"]
    assert ri.settings == (True, 2.0)
    assert d.cmd_search(dict(req, use_bm25=False))["ok"]
    assert ri.settings == (True, 2.0)
    # BM25 off in the registry, weight kept: the flag still turns it on
    registry.set_search_settings(repo, False, 0.5, TUNED)
    assert d.cmd_search(dict(req))["ok"]
    assert ri.settings == (False, 0.5)
    assert d.cmd_search(dict(req, use_bm25=True))["ok"]
    assert ri.settings == (True, 0.5)
    # after a reset the defaults are back
    registry.set_search_settings(repo, False, 1.0, None)
    assert d.cmd_search(dict(req))["ok"]
    assert ri.settings == (False, 1.0)
    recs = _search_records(d, want=7)
    d.queue.stop()
    assert sorted((r["settings"]["use_bm25"], r["settings"]["bm25_weight"])
                  for r in recs) == sorted([
        (False, 1.0), (True, 1.0), (True, 2.0), (True, 2.0), (False, 0.5),
        (True, 0.5), (False, 1.0)])


def test_file_change_reindex_follows_the_registry_bm25_flag(monkeypatch,
                                                            tmp_path):
    """The watch was created while BM25 was off. After the registry flag
    flips (tune --apply), the next file-change reindex must build the
    corpus, or searches would fuse a stale one."""
    from engine import daemon as daemon_mod, registry
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)
    made = []

    class FakeWatch:
        def __init__(self, root, on_change):
            self.on_change = on_change
            made.append(self)

        def stop(self):
            pass

    monkeypatch.setattr(daemon_mod, "RepoWatch", FakeWatch)
    d = daemon_mod.Daemon()
    monkeypatch.setattr(d, "_ensure_model_async", lambda: None)
    queued = []
    monkeypatch.setattr(d, "_queue_index",
                        lambda rid, root, bm25, seed_from=None:
                        queued.append((rid, bm25)))
    assert d.cmd_watch({"repo": str(repo), "session_pid": os.getpid()})["ok"]
    made[0].on_change()
    assert queued == [(reg.repo_id, False)] * 2
    registry.set_search_settings(repo, True, 1.0, TUNED)
    made[0].on_change()
    assert queued[-1] == (reg.repo_id, True)
    registry.set_search_settings(repo, False, 1.0, None)
    made[0].on_change()
    assert queued[-1] == (reg.repo_id, False)
    d.queue.stop()


def test_replay_accepts_bm25_weight(monkeypatch, tmp_path):
    from engine import registry
    ri = _FakeReplayRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    req = {"cmd": "replay", "repo": str(repo), "query": "q", "use_bm25": True}
    for sent, used in ((2.0, 2.0), (0.5, 0.5), (1, 1.0), (100, 100.0)):
        assert d.handle(dict(req, bm25_weight=sent))["ok"]
        assert ri.weights[-1] == used and isinstance(ri.weights[-1], float)
    assert d.handle(req)["ok"] and ri.weights[-1] == 1.0
    # replay never reads the family's own weight: the request decides
    registry.set_search_settings(repo, True, 2.0, TUNED)
    assert d.handle(req)["ok"] and ri.weights[-1] == 1.0
    assert d.handle(dict(req, use_bm25=False))["ok"]
    assert ri.calls[-1][3] is False
    assert not paths.usage_log_path().exists()
    d.queue.stop()


def test_replay_refuses_a_bad_bm25_weight(monkeypatch, tmp_path):
    """Spec 4.7: a bad argument is a bad request. A weight silently turned
    into 1.0 would be scored under the label of the weight asked for."""
    ri = _FakeReplayRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    req = {"cmd": "replay", "repo": str(repo), "query": "q", "use_bm25": True}
    for bad in (None, "2.0", 0, -1.0, True, False, [2.0], 100.5, 10 ** 400,
                0.009, 5e-324,
                float("nan"), float("inf")):
        assert d.handle(dict(req, bm25_weight=bad)) == {
            "ok": False, "error": "bad request"}, bad
        # ... also when BM25 is not asked for
        assert d.handle(dict(req, use_bm25=False, bm25_weight=bad)) == {
            "ok": False, "error": "bad request"}, bad
    assert ri.calls == []
    d.queue.stop()


def test_index_job_reads_the_bm25_flag_when_it_runs(monkeypatch, tmp_path):
    """A queued job absorbs later submits for the same repo. If it kept the
    flag from queue time, the reindex that `tune --apply` or `--reset` asks
    for could run with the old value and leave a stale corpus (or none)."""
    from engine import daemon as daemon_mod, registry, repoident
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    reg = registry.enable(repo)
    d = daemon_mod.Daemon()
    d.model_ready.set()
    ran = []
    monkeypatch.setattr(daemon_mod.RepoIndex, "index",
                        lambda self, use_bm25=False: ran.append(use_bm25))
    gate, started = threading.Event(), threading.Event()
    d.queue.submit("blocker", lambda: (started.set(), gate.wait(5)))
    assert started.wait(5)
    root = repoident.repo_root(repo)
    d._queue_index(reg.repo_id, root, False)      # queued while BM25 is off
    registry.set_search_settings(repo, True, 1.0, TUNED)
    d._queue_index(reg.repo_id, root, True)       # absorbed by the first
    gate.set()
    d.queue.stop()
    assert ran == [True]
    # and the other way round
    d = daemon_mod.Daemon()
    d.model_ready.set()
    d._queue_index(reg.repo_id, root, True)
    registry.reset_search_settings(repo)
    d.queue.stop()
    assert ran[1:] in ([False], [True])   # (may start before the reset)
    d = daemon_mod.Daemon()
    d.model_ready.set()
    d._queue_index(reg.repo_id, root, True)
    d.queue.stop()
    assert ran[-1] is False


def test_real_search_after_apply_uses_and_logs_the_applied_settings(
        daemon, tmp_path):
    """The real daemon: the registry turns BM25 on with weight 2.0, the
    reindex builds the corpus without the caller asking for BM25, and a plain
    search then fuses BM25 and logs the effective settings. Replay with a
    stored corpus honours the weight it is given."""
    from engine import registry
    repo = make_repo(tmp_path)
    for i in range(30):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(request):\n    return dispatch_{i}(request)\n")
    (repo / "widget.py").write_text(
        "def zebra_crossing_signal():\n    return 'walk'\n")
    _git("add", ".", cwd=repo)
    reg = registry.enable(repo)
    assert _req({"cmd": "watch", "repo": str(repo),
                 "session_pid": os.getpid()})["ok"]
    search = {"cmd": "search", "repo": str(repo),
              "query": "zebra_crossing_signal"}
    assert _req(search)["ok"]
    corpus = paths.index_dir(reg.repo_id) / "bm25_corpus.json"
    assert not corpus.exists()

    registry.set_search_settings(repo, True, 2.0, TUNED)
    assert _req({"cmd": "reindex", "repo": str(repo)})["ok"]
    deadline = time.time() + 120
    while not corpus.exists():
        assert time.time() < deadline, "corpus was never built"
        time.sleep(0.2)
    while True:                           # the job drops the caches last
        st = _req({"cmd": "status"})
        if not st["queue_pending"] and not st["queue_active"]:
            break
        assert time.time() < deadline
        time.sleep(0.2)
    assert _req(search)["ok"]
    recs = _search_records(want=2)
    assert recs[0]["settings"]["use_bm25"] is False
    assert recs[0]["settings"]["bm25_active"] is False
    assert recs[0]["settings"]["bm25_weight"] == 1.0
    s = recs[1]["settings"]
    assert (s["use_bm25"], s["bm25_active"], s["bm25_weight"]) \
        == (True, True, 2.0)
    top = recs[1]["candidates"][0]
    assert top["rrf"] == pytest.approx(
        (1.0 / (60 + top["sem_rank"]) if top["sem_rank"] else 0.0)
        + (2.0 / (60 + top["bm25_rank"]) if top["bm25_rank"] else 0.0))

    def replay(weight):
        resp = _req({"cmd": "replay", "repo": str(repo), "use_bm25": True,
                     "query": "zebra_crossing_signal", "n_results": 5,
                     "bm25_weight": weight})
        assert resp["ok"], resp
        return [(c["path"], c["start_line"]) for c in resp["candidates"]]
    # the weight the search used gives the order the search logged
    assert replay(2.0) == [(c["path"], c["start_line"])
                           for c in recs[1]["candidates"]]
    assert replay(1.0)[0] == ("widget.py", 1)
    # replay wrote no usage record
    assert len(_search_records(want=2)) == 2


@pytest.mark.parametrize("change", [
    {"query": None}, {"query": 7}, {"query": ""}, {"query": ["q"]},
    {"query": "q" * 4097}, {"repo": None}, {"repo": 7}, {"repo": ""},
    {"n_results": "5"}, {"n_results": 0}, {"n_results": -1},
    {"n_results": 51}, {"n_results": 1000000}, {"n_results": 2.5},
    {"n_results": True}, {"n_results": None}, {"all_files": "yes"},
    {"all_files": 1}, {"use_bm25": "CANARYVALUE"}, {"use_bm25": None},
])
def test_replay_refuses_a_bad_request_with_a_fixed_error(monkeypatch,
                                                         tmp_path, change):
    ri = _FakeReplayRI()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    req = dict({"cmd": "replay", "repo": str(repo), "query": "q"}, **change)
    assert d.handle(req) == {"ok": False, "error": "bad request"}
    assert ri.calls == []
    missing = {"cmd": "replay", "repo": str(repo)}
    assert d.handle(missing) == {"ok": False, "error": "bad request"}
    assert d.handle({"cmd": "replay", "query": "q"}) == {
        "ok": False, "error": "bad request"}
    # the bounds themselves are fine
    assert d.handle(dict(req, repo=str(repo), query="q" * 4096,
                         n_results=50, all_files=True, use_bm25=True))["ok"]
    assert d.handle({"cmd": "replay", "repo": str(repo), "query": "q",
                     "n_results": 1})["ok"]
    d.queue.stop()


def test_prune_loop_drops_idle_replay_caches(monkeypatch, tmp_path):
    class Counting(_FakeReplayRI):
        dropped = 0

        def drop_idle_replay_bm25(self):
            Counting.dropped += 1
    ri = Counting()
    d, repo, reg = _inproc_daemon(monkeypatch, tmp_path, ri)
    assert d.indexes[reg.repo_id] is ri
    waits = iter([False, True])
    monkeypatch.setattr(d.shutting_down, "wait", lambda t: next(waits))
    monkeypatch.setattr(d, "_persist_watches", lambda: None)
    d.prune_loop()
    assert Counting.dropped == 1
    d.queue.stop()

# ---- insights against the daemon's own request handling ----------------------
# Here and not in test_insights_contract.py: that file also runs on the
# stdlib side alone (Python 3.9 in CI), where the daemon cannot be imported.
from engine import client, insights                        # noqa: E402
from tests.engine.test_insights_contract import (          # noqa: E402,F401
    Log, SESSION, START, assert_vocabulary, home, run, write)


class _TargetRI:
    """Stands in for RepoIndex inside a real Daemon object."""

    def __init__(self):
        self.queries = []

    def count(self):
        return 7

    def search(self, query, n_results=5, all_files=False, use_bm25=False,
               trace=None, replay_bm25=False, bm25_weight=1.0):
        self.queries.append(query)
        trace.update(candidates=[{
            "rank": 1, "path": "target.py" if query == "beta" else "no.py",
            "start_line": 1, "end_line": 9, "returned": True,
            "file_type": "prod", "lang": "python"}])
        return []


@pytest.fixture
def real_daemon(home, monkeypatch):
    """The daemon's own request handling, in this process: client.request
    goes straight to Daemon.handle."""
    from engine import daemon as daemon_mod
    d = daemon_mod.Daemon()
    d.model_ready.set()
    ri = d.indexes[home.repo_id] = _TargetRI()
    d.answers = []

    def request(payload, timeout=30.0):
        resp = d.handle(payload)
        if payload["cmd"] == "replay":
            d.answers.append((payload["query"], resp))
        return resp
    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "ensure_daemon", lambda: pytest.fail(
        "insights must never start the daemon"))
    yield d, ri
    d.queue.stop()


@pytest.mark.parametrize("text", ["", "x" * 4097], ids=["empty", "long"])
def test_the_daemon_refuses_the_text_and_that_is_a_skip(home, real_daemon,
                                                        text):
    d, ri = real_daemon
    replay = insights._daemon_replay()
    assert replay(home.repo_id, text, False) == insights.SKIPPED
    assert d.answers == [(text, {"ok": False, "error": "bad request"})]
    assert replay(home.repo_id, "beta", False)[0]["path"] == "target.py"
    assert ri.queries == ["beta"]


@pytest.mark.parametrize("text", ["", "x" * 4097], ids=["empty", "long"])
def test_empty_or_too_long_pattern_keeps_under_use_evaluated(
        home, real_daemon, capsys, text):
    """One thrash episode whose pattern the daemon would refuse must not
    turn the finding into "not evaluated (replay unavailable)"."""
    d, ri = real_daemon
    log = Log(session=SESSION, repo=home.repo_id, family=home.family_id,
              start=START)
    log.session_start(0)
    for i in range(22):
        at = 1000 * (i + 1)
        log.prompt(at, "P%d" % i)
        log.grep(at + 5, text if i < 2 else "alpha")
        log.glob(at + 6, "gamma" if i < 2 else "beta")
        log.grep(at + 7, "delta")
        log.edit(at + 20, "target.py")
    write(log)
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert "not evaluated" not in out and "replay unavailable" not in out
    assert ("  2 episodes left out: one of their calls cannot be replayed "
            "as stored (a term was\n    removed at capture, or it is empty "
            "or too long).") in out
    assert "replay: 4 of 4 queries replayed, 1 excluded (not replayable " \
           "as stored)" in out
    assert_vocabulary(out)
    # nothing the daemon refuses was sent
    assert text not in [q for q, _ in d.answers]
    assert all(resp["ok"] for _, resp in d.answers)
    rc, out, err = run(capsys, "--json")
    rep = json.loads(out)
    assert rep["counts"]["unclear_reasons"]["replay_excluded"] == 2
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    under = [f for f in rep["findings"] if f["id"] == "under_use"][0]
    assert under["values"]["evaluated"] is True
    assert (under["values"]["n"], under["values"]["excluded"]) == (20, 2)
