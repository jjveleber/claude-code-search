import subprocess
import threading
import time
from pathlib import Path
import pytest
from engine import watcher
from tests.engine.test_repoident import make_repo, _git


def test_ignored_dirs_fast_path(tmp_path):
    repo = make_repo(tmp_path)
    assert watcher.should_ignore(repo, "node_modules/x/y.js")
    assert watcher.should_ignore(repo, "__pycache__/m.pyc")
    assert not watcher.should_ignore(repo, "src/app.py")


def test_git_ignored_batch_single_subprocess(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    (repo / ".gitignore").write_text("*.log\n")
    _git("add", ".gitignore", cwd=repo)
    calls = []
    orig = subprocess.run
    def counting_run(*a, **k):
        calls.append(a)
        return orig(*a, **k)
    monkeypatch.setattr(watcher.subprocess, "run", counting_run)
    ignored = watcher.git_ignored_batch(repo, ["a.log", "b.log", "src.py"])
    assert ignored == {"a.log", "b.log"}
    assert len(calls) == 1  # ONE check-ignore --stdin call for the batch


def test_index_queue_coalesces():
    q = watcher.IndexQueue()
    ran = []
    gate = threading.Event()
    def slow():
        gate.wait(5)
        ran.append("slow")
    def fast():
        ran.append("fast")
    q.submit("r1", slow)
    time.sleep(0.1)          # worker picks up slow, blocks on gate
    q.submit("r1", fast)     # queued
    q.submit("r1", fast)     # coalesced away
    gate.set()
    q.stop()
    assert ran == ["slow", "fast"]


def test_repo_watch_triggers_on_change(tmp_path):
    repo = make_repo(tmp_path)
    fired = threading.Event()
    w = watcher.RepoWatch(repo, on_change=fired.set)
    try:
        time.sleep(0.3)
        (repo / "new.py").write_text("y = 2\n")
        assert fired.wait(5.0)
    finally:
        w.stop()


def test_repo_watch_ignores_noise(tmp_path):
    repo = make_repo(tmp_path)
    fired = threading.Event()
    w = watcher.RepoWatch(repo, on_change=fired.set)
    try:
        time.sleep(0.3)
        nm = repo / "node_modules" / "p"
        nm.mkdir(parents=True)
        (nm / "index.js").write_text("x\n")
        assert not fired.wait(2.0)
    finally:
        w.stop()


def test_index_queue_active_while_job_runs():
    """Idle-exit must be able to see a job as still running (not just
    queued), so the daemon can't shut down and kill it mid-index."""
    q = watcher.IndexQueue()
    started = threading.Event()
    gate = threading.Event()
    def slow():
        started.set()
        gate.wait(5)
    assert q.active() is False
    q.submit("r1", slow)
    assert started.wait(5)
    assert q.active() is True
    gate.set()
    deadline = time.time() + 5
    while q.active() and time.time() < deadline:
        time.sleep(0.02)
    assert q.active() is False
    q.stop()


def test_index_queue_records_and_clears_failure():
    """A repo whose index run raises must be flagged via failed() rather
    than silently dropped (which made search report a false 'empty' with
    no retry). A subsequent successful run clears the flag."""
    q = watcher.IndexQueue()
    def boom():
        raise ValueError("bad tree-sitter grammar")
    assert q.failed("r1") is None
    q.submit("r1", boom)
    deadline = time.time() + 5
    while q.failed("r1") is None and time.time() < deadline:
        time.sleep(0.02)
    assert q.failed("r1") == "ValueError: bad tree-sitter grammar"

    q.submit("r1", lambda: None)
    deadline = time.time() + 5
    while q.failed("r1") is not None and time.time() < deadline:
        time.sleep(0.02)
    assert q.failed("r1") is None
    q.stop()


def test_repo_watch_stop_prevents_flush_already_in_flight(tmp_path):
    """Regression: threading.Timer.cancel() is a no-op once the timer's
    function has already started, so a debounce flush racing stop() could
    still fire on_change after the watch was torn down. Simulate that race
    directly by calling _flush() after stop() (rather than relying on timer
    timing, which cancel() would usually win anyway)."""
    repo = make_repo(tmp_path)
    fired = threading.Event()
    w = watcher.RepoWatch(repo, on_change=fired.set)
    with w._lock:
        w._batch.append("x.py")
    w.stop()
    w._flush()   # simulates a flush that had already started before stop()
    assert not fired.is_set()


class _RecordingWatch:
    """Stands in for RepoWatch: records what the handler enqueues."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.enqueued = []

    def _enqueue(self, rel_path):
        self.enqueued.append(rel_path)


def _moved(root, src, dest):
    from watchdog.events import FileMovedEvent
    w = _RecordingWatch(root)
    watcher._Handler(w).on_any_event(
        FileMovedEvent(str(w.root / src), str(w.root / dest)))
    return w.enqueued


def test_move_out_of_ignored_dir_enqueues_dest(tmp_path):
    """Issue #28: the handler looked at src_path only, so a file moved from
    an ignored dir into the tracked tree was dropped."""
    assert _moved(tmp_path, "build/gen.py", "src/gen.py") == ["src/gen.py"]


def test_move_into_ignored_dir_enqueues_src_only(tmp_path):
    """The tracked source path vanished, so it must trigger a reindex; the
    ignored destination must not be enqueued."""
    assert _moved(tmp_path, "src/a.py", "node_modules/a.py") == ["src/a.py"]


def test_rename_within_tracked_area_enqueues_both(tmp_path):
    assert _moved(tmp_path, "old.py", "pkg/new.py") == ["old.py", "pkg/new.py"]


def test_move_between_ignored_dirs_enqueues_nothing(tmp_path):
    assert _moved(tmp_path, "build/a.js", "dist/a.js") == []


def test_move_from_outside_repo_enqueues_dest(tmp_path):
    """A source outside the watch root must not swallow the event."""
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _moved(repo, "../elsewhere/a.py", "a.py") == ["a.py"]
