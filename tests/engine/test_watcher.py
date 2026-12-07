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


def test_src_outside_root_does_not_skip_dest(tmp_path):
    """Guards the outside-root branch of the path loop only. Real observers
    on Linux report a file moved in from outside as a create, not as a move
    with an outside source, so this is not a scenario seen in the field."""
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _moved(repo, "../elsewhere/a.py", "a.py") == ["a.py"]


def test_moved_symlink_is_not_resolved_to_its_target(tmp_path):
    """A tracked symlink is a file in its own right (git ls-files lists it).
    Resolving the whole event path followed the link, so a link whose target
    is outside the repo or under an ignored dir was dropped."""
    repo = tmp_path / "repo"
    (repo / "build").mkdir(parents=True)
    (tmp_path / "outside.py").write_text("x = 1\n")
    (repo / "build" / "real.py").write_text("y = 2\n")
    (repo / "out.py").symlink_to(tmp_path / "outside.py")
    (repo / "ign.py").symlink_to(repo / "build" / "real.py")
    assert _moved(repo, "build/l.py", "out.py") == ["out.py"]
    assert _moved(repo, "build/l.py", "ign.py") == ["ign.py"]


def _dir_event(root, cls, *rel_paths):
    w = _RecordingWatch(root)
    watcher._Handler(w).on_any_event(
        cls(*(str(w.root / p) for p in rel_paths)))
    return w.enqueued


def test_directory_delete_enqueues_the_directory(tmp_path):
    """inotify reports a directory moved out of the repo as one
    DirDeletedEvent with no per-file events, so the directory itself has to
    trigger the reindex. The trailing slash keeps directory-only .gitignore
    patterns matching once the directory is gone."""
    from watchdog.events import DirDeletedEvent
    assert _dir_event(tmp_path, DirDeletedEvent, "pkg") == ["pkg/"]
    assert _dir_event(tmp_path, DirDeletedEvent, "build/pkg") == []


def test_directory_move_enqueues_tracked_sides(tmp_path):
    from watchdog.events import DirMovedEvent
    assert _dir_event(tmp_path, DirMovedEvent, "build/sub", "src/sub") \
        == ["src/sub/"]
    assert _dir_event(tmp_path, DirMovedEvent, "src/sub", "dist/sub") \
        == ["src/sub/"]


def test_directory_create_and_modify_stay_ignored(tmp_path):
    from watchdog.events import DirCreatedEvent, DirModifiedEvent
    assert _dir_event(tmp_path, DirCreatedEvent, "pkg") == []
    assert _dir_event(tmp_path, DirModifiedEvent, "pkg") == []


def test_flush_honors_dir_only_gitignore_for_missing_directory(tmp_path):
    """_flush asks git about a directory that no longer exists. With the
    trailing slash a `gone/` pattern still matches, so no reindex fires;
    an unignored missing directory does fire."""
    repo = make_repo(tmp_path)
    (repo / ".gitignore").write_text("gone/\n")
    fired = threading.Event()
    w = watcher.RepoWatch(repo, on_change=fired.set)
    try:
        with w._lock:
            w._batch.append("gone/")
        w._flush()
        assert not fired.is_set()
        with w._lock:
            w._batch.append("pkg/")
        w._flush()
        assert fired.is_set()
    finally:
        w.stop()


def _real_observer_watch(repo, monkeypatch, fired):
    """RepoWatch on a real (non-polling) observer with a short debounce."""
    monkeypatch.setattr(watcher, "DEBOUNCE_SECONDS", 0.1)
    w = watcher.RepoWatch(repo, on_change=fired.set)
    if type(w._observer) is not watcher.Observer:
        w.stop()
        pytest.skip("native observer not in use on this filesystem")
    time.sleep(0.3)
    return w


def test_real_observer_dir_renamed_out_of_ignored_dir(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    (repo / "build" / "sub").mkdir(parents=True)
    (repo / "build" / "sub" / "f.py").write_text("z = 3\n")
    (repo / "src").mkdir()
    fired = threading.Event()
    w = _real_observer_watch(repo, monkeypatch, fired)
    try:
        (repo / "build" / "sub").rename(repo / "src" / "sub")
        assert fired.wait(5.0)
    finally:
        w.stop()


def test_real_observer_dir_moved_out_of_repo(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "m.py").write_text("z = 3\n")
    (tmp_path / "out").mkdir()
    fired = threading.Event()
    w = _real_observer_watch(repo, monkeypatch, fired)
    try:
        (repo / "pkg").rename(tmp_path / "out" / "pkg")
        assert fired.wait(5.0)
    finally:
        w.stop()
