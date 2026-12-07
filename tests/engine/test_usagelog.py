# tests/engine/test_usagelog.py
import fcntl
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from engine import paths, usagelog

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def home(monkeypatch, tmp_path):
    h = tmp_path / "csh"
    monkeypatch.setenv("CODE_SEARCH_HOME", str(h))
    usagelog.secure_dirs()
    return h


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _ev(n=0, **extra):
    return dict({"v": 2, "type": "tool", "ts": usagelog.now_ts(), "n": n},
                **extra)


def _lines(p):
    return Path(p).read_text().splitlines()


def test_now_ts_format():
    ts = usagelog.now_ts()
    assert len(ts) == 24 and ts.endswith("Z") and ts[10] == "T" and ts[19] == "."


def test_append_writes_one_line(home):
    assert usagelog.append(_ev(1)) is True
    assert usagelog.append(_ev(2)) is True
    lines = _lines(paths.usage_log_path())
    assert [json.loads(line)["n"] for line in lines] == [1, 2]
    assert paths.usage_log_path() == home / "logs" / "search_usage.jsonl"
    assert paths.usage_lock_path() == home / "logs" / "usage.lock"
    assert paths.sessions_dir() == home / "state" / "sessions"


def test_append_creates_missing_logs_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "fresh"))
    assert usagelog.append(_ev()) is True
    assert _mode(tmp_path / "fresh" / "logs") == 0o700
    assert _mode(paths.usage_log_path()) == 0o600


def test_existing_0644_log_becomes_0600(home):
    log = paths.usage_log_path()
    log.write_text("")
    os.chmod(log, 0o644)
    usagelog.append(_ev())
    assert _mode(log) == 0o600
    assert _mode(paths.usage_lock_path()) == 0o600


def test_secure_dirs_makes_dirs_0700(monkeypatch, tmp_path):
    h = tmp_path / "csh"
    (h / "logs").mkdir(parents=True)
    (h / "state").mkdir()
    for d in (h, h / "logs", h / "state"):
        os.chmod(d, 0o755)
    monkeypatch.setenv("CODE_SEARCH_HOME", str(h))
    usagelog.secure_dirs()
    for d in (h, h / "logs", h / "state", h / "state" / "sessions"):
        assert _mode(d) == 0o700, d


def test_rotation_keeps_at_most_keep_files_and_loses_no_line(home, monkeypatch):
    monkeypatch.setattr(usagelog, "ROTATE_BYTES", 300)
    monkeypatch.setattr(usagelog, "KEEP", 3)
    log = paths.usage_log_path()
    total = 0
    # few enough lines that nothing has aged out yet: every line must survive
    while not (log.parent / (log.name + ".3")).exists():
        usagelog.append(_ev(total))
        total += 1
    files = sorted(p.name for p in log.parent.glob("search_usage.jsonl*"))
    assert files == ["search_usage.jsonl", "search_usage.jsonl.1",
                     "search_usage.jsonl.2", "search_usage.jsonl.3"]
    events, skipped = usagelog.read_events()
    assert skipped == 0
    assert [e["n"] for e in events] == list(range(total))
    for p in log.parent.glob("search_usage.jsonl*"):
        assert _mode(p) == 0o600, p
    # keep going: the oldest file is deleted, never a fifth file
    for i in range(200):
        usagelog.append(_ev(total + i))
    files = sorted(p.name for p in log.parent.glob("search_usage.jsonl*"))
    assert len(files) == 4
    events, _ = usagelog.read_events()
    ns = [e["n"] for e in events]
    assert ns == list(range(ns[0], total + 200)), "a gap means a lost line"


def test_rotated_file_from_old_install_becomes_0600(home, monkeypatch):
    monkeypatch.setattr(usagelog, "ROTATE_BYTES", 10)
    log = paths.usage_log_path()
    log.write_text(json.dumps(_ev()) + "\n")
    os.chmod(log, 0o644)
    usagelog.append(_ev())
    assert _mode(log.parent / "search_usage.jsonl.1") == 0o600


def _writer(home, proc, count):
    os.environ["CODE_SEARCH_HOME"] = home
    for i in range(count):
        usagelog.append({"v": 2, "type": "tool", "ts": usagelog.now_ts(),
                         "proc": proc, "i": i, "pad": "x" * 300})


def test_parallel_writers_lose_and_interleave_nothing(home, monkeypatch):
    # rotate several times while 8 processes write, like hooks and the daemon
    ctx = multiprocessing.get_context("fork")
    usagelog.ROTATE_BYTES, saved = 100 * 1024, usagelog.ROTATE_BYTES
    try:
        procs = [ctx.Process(target=_writer, args=(str(home), p, 200))
                 for p in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
            assert p.exitcode == 0
    finally:
        usagelog.ROTATE_BYTES = saved
    log = paths.usage_log_path()
    assert (log.parent / "search_usage.jsonl.1").exists(), "never rotated"
    seen = set()
    for f in log.parent.glob("search_usage.jsonl*"):
        for line in _lines(f):
            ev = json.loads(line)          # every line parses: no interleave
            seen.add((ev["proc"], ev["i"]))
    assert len(seen) == 1600


def test_nonblocking_append_drops_while_lock_is_held(home):
    usagelog.append(_ev(0))
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, sys, time\n"
         "f = open(sys.argv[1], 'a')\n"
         "fcntl.flock(f, fcntl.LOCK_EX)\n"
         "print('held', flush=True)\n"
         "time.sleep(30)\n", str(paths.usage_lock_path())],
        stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline().strip() == b"held"
        t0 = time.monotonic()
        assert usagelog.append(_ev(1), block=False) is False
        assert time.monotonic() - t0 < 0.3
    finally:
        holder.kill()
        holder.wait()
    assert len(_lines(paths.usage_log_path())) == 1
    assert usagelog.append(_ev(2), block=False) is True


def test_append_never_raises(home):
    assert usagelog.append({"bad": object()}) is False
    os.chmod(home / "logs", 0o500)
    try:
        assert usagelog.append(_ev()) is False
    finally:
        os.chmod(home / "logs", 0o700)


def test_read_events_skips_v1_and_corrupt_lines(home):
    log = paths.usage_log_path()
    usagelog.append(_ev(1))
    with log.open("a") as f:
        f.write('{"timestamp": "2026-01-01T00:00:00+00:00", '
                '"event_type": "search", "query": "old"}\n')   # v1: no "v"
        f.write("{not json\n")
        f.write("[1, 2]\n")
        f.write('{"v": 3, "ts": "x"}\n')
    usagelog.append(_ev(2))
    events, skipped = usagelog.read_events()
    assert [e["n"] for e in events] == [1, 2]
    assert skipped == 4


def test_read_events_empty_home(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "none"))
    assert usagelog.read_events() == ([], 0)


def test_read_events_orders_by_ts_and_filters_days(home):
    usagelog.append(_ev(1, ts="2021-12-06T10:00:00.500Z"))
    usagelog.append(_ev(2, ts="2021-12-06T10:00:00.100Z"))
    usagelog.append(_ev(3, ts="2020-01-01T00:00:00.000Z"))
    usagelog.append(_ev(4))
    events, _ = usagelog.read_events()
    assert [e["n"] for e in events] == [3, 2, 1, 4]
    events, skipped = usagelog.read_events(days=7)
    assert [e["n"] for e in events] == [4] and skipped == 0


def test_read_events_during_rotation_no_error_no_duplicate(home, monkeypatch):
    monkeypatch.setattr(usagelog, "ROTATE_BYTES", 2000)
    stop = threading.Event()
    written = []

    def write():
        i = 0
        while not stop.is_set():
            if usagelog.append(_ev(i, pad="y" * 100)):
                written.append(i)
            i += 1

    t = threading.Thread(target=write)
    t.start()
    try:
        deadline = time.time() + 2.0
        reads = 0
        while time.time() < deadline:
            events, skipped = usagelog.read_events()
            ns = [e["n"] for e in events]
            assert skipped == 0
            assert len(ns) == len(set(ns)), "a line was yielded twice"
            reads += 1
    finally:
        stop.set()
        t.join()
    log = paths.usage_log_path()
    assert reads > 5 and (log.parent / "search_usage.jsonl.9").exists()


def test_capture_enabled_default_and_off_switch(home):
    assert usagelog.capture_enabled() is True
    paths.config_path().write_text(json.dumps({"other": 1}))
    assert usagelog.capture_enabled() is True
    paths.config_path().write_text(json.dumps({"capture": True}))
    assert usagelog.capture_enabled() is True
    paths.config_path().write_text(json.dumps({"capture": False}))
    assert usagelog.capture_enabled() is False


def test_capture_disabled_when_config_is_unreadable(home):
    # when in doubt, store less
    paths.config_path().write_text("{capture: false")
    assert usagelog.capture_enabled() is False
    paths.config_path().write_text("[]")
    assert usagelog.capture_enabled() is False


def test_build_info_has_version_and_commit():
    info = usagelog.build_info()
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
    assert info["version"] == manifest["version"]
    assert set(info) == {"version", "commit"}


def test_usagelog_is_stdlib_only():
    # hooks import it with whatever python3 is on PATH, without the venv
    out = subprocess.run(
        [sys.executable, "-S", "-c",
         "import sys; import engine.usagelog, engine.capture; "
         "bad = [m for m in sys.modules if m.split('.')[0] in "
         "('chromadb', 'torch', 'watchdog', 'sentence_transformers')]; "
         "print(bad)"],
        cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.strip() == "[]", out.stderr


# ---- review round ----------------------------------------------------------
def test_short_write_leaves_no_partial_line(home, monkeypatch):
    usagelog.append(_ev(1))
    log = paths.usage_log_path()
    before = log.read_bytes()
    real = os.write

    def half(fd, data):
        return real(fd, data[:len(data) // 2])       # a full disk, say

    monkeypatch.setattr(usagelog.os, "write", half)
    assert usagelog.append(_ev(2, pad="z" * 500)) is False
    monkeypatch.setattr(usagelog.os, "write", real)
    assert log.read_bytes() == before
    assert usagelog.append(_ev(3)) is True
    events, skipped = usagelog.read_events()
    assert [e["n"] for e in events] == [1, 3] and skipped == 0


def test_failed_write_leaves_no_partial_line(home, monkeypatch):
    usagelog.append(_ev(1))
    log = paths.usage_log_path()
    before = log.read_bytes()
    real = os.write

    def broken(fd, data):
        real(fd, data[:10])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(usagelog.os, "write", broken)
    assert usagelog.append(_ev(2)) is False
    monkeypatch.setattr(usagelog.os, "write", real)
    assert log.read_bytes() == before


def test_read_events_survives_a_deeply_nested_line(home):
    usagelog.append(_ev(1))
    with paths.usage_log_path().open("a") as f:
        f.write("[" * 200000 + "\n")
    usagelog.append(_ev(2))
    events, skipped = usagelog.read_events()
    assert [e["n"] for e in events] == [1, 2] and skipped == 1


@pytest.mark.parametrize("query,expected", [
    ("daemon idle exit", "daemon idle exit"),
    ("/Users/alice/x", "<abs>"),
    ("where is ~/notes/todo.md used", "where is <abs> used"),
    ("config in ../../other/repo  and ..", "config in <abs>  and <abs>"),
    ("a/b/c.py path/with/slash", "a/b/c.py path/with/slash"),
    ("x\t/etc/passwd\ny", "x\t<abs>\ny"),
    ("", ""),
])
def test_scrub_query(query, expected):
    assert usagelog.scrub_query(query) == expected


# ---- the read path (review round of step 10) ---------------------------------
def test_read_events_creates_no_directory_and_no_lock(monkeypatch, tmp_path):
    h = tmp_path / "fresh"
    monkeypatch.setenv("CODE_SEARCH_HOME", str(h))
    assert usagelog.read_events() == ([], 0)
    assert usagelog.read_events(30) == ([], 0)
    assert not h.exists()
    h.mkdir()
    assert usagelog.read_events() == ([], 0)
    assert list(h.iterdir()) == []


def test_read_events_reads_without_the_lock_file(home):
    usagelog.append(_ev(1))
    paths.usage_lock_path().unlink()
    events, skipped = usagelog.read_events()
    assert [e["n"] for e in events] == [1] and skipped == 0
    assert not paths.usage_lock_path().exists()


def test_read_events_says_when_a_log_is_there_but_unreadable(home):
    usagelog.append(_ev(1))
    log = paths.usage_log_path()
    kept = log.read_bytes()
    log.unlink()
    log.mkdir()
    with pytest.raises(usagelog.LogUnreadable):
        usagelog.read_events()
    log.rmdir()
    log.write_bytes(kept)
    rotated = log.with_name(log.name + ".1")
    rotated.mkdir()                           # a rotated file counts too
    with pytest.raises(usagelog.LogUnreadable):
        usagelog.read_events()
    rotated.rmdir()
    if os.geteuid() != 0:                     # root reads through mode 000
        log.chmod(0)
        try:
            with pytest.raises(usagelog.LogUnreadable):
                usagelog.read_events()
        finally:
            log.chmod(0o600)
    assert [e["n"] for e in usagelog.read_events()[0]] == [1]


@pytest.mark.parametrize("days", [36500, 36501, 1000000, 10 ** 20, 0, -5])
def test_read_events_clamps_days(home, days):
    """A huge value used to overflow the date arithmetic."""
    usagelog.append(_ev(1, ts="2001-01-01T00:00:00.000Z"))
    usagelog.append(_ev(2))
    events, _ = usagelog.read_events(days)
    assert (1 in [e["n"] for e in events]) == (days > 0)
    if days > 0:
        assert [e["n"] for e in events] == [1, 2]
