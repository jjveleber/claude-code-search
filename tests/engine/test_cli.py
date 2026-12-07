# tests/engine/test_cli.py
import pytest
from engine import cli, paths, registry
from tests.engine.test_repoident import make_repo


@pytest.fixture(autouse=True)
def csh(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    paths.ensure_home()


def test_enable_registers_and_reports(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "_ensure_setup", lambda: True)
    monkeypatch.setattr(cli.client, "watch",
                        lambda r, p: {"ok": True, "repo_id": "x"})
    assert cli.main(["enable"]) == 0
    assert registry.resolve(repo).registered
    assert "enabled" in capsys.readouterr().out.lower()


def test_enable_outside_git_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["enable"]) == 1
    assert "not a git repo" in capsys.readouterr().err.lower()


def test_search_not_enabled_message(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert cli.main(["search", "anything"]) == 1
    assert "code-search enable" in capsys.readouterr().err


def test_search_prints_match_format(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    monkeypatch.setattr(
        cli.client, "search",
        lambda *a, **k: {"ok": True,
                         "results": [["auth.py", 1, 2, "def f(): pass\n", "prod"]]})
    assert cli.main(["search", "auth"]) == 0
    out = capsys.readouterr().out
    assert "MATCH 1: auth.py [prod] (lines 1-2)" in out


def test_disable_purge_removes_index(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    r = registry.enable(repo)
    idx = paths.index_dir(r.repo_id)
    idx.mkdir(parents=True)
    (idx / "chroma.sqlite3").write_text("x")
    monkeypatch.setattr(cli.client, "unwatch_all", lambda *a: {"ok": True})
    assert cli.main(["disable", "--purge"]) == 0
    assert not idx.exists()


def _enabled_with_index(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    r = registry.enable(repo)
    idx = paths.index_dir(r.repo_id)
    idx.mkdir(parents=True)
    (idx / "chroma.sqlite3").write_text("x")
    return idx


def test_disable_purge_withheld_when_daemon_busy(tmp_path, monkeypatch, capsys):
    # Daemon still draining its index queue -> unwatch_all returns ok=False.
    # Purging now would rmtree an index the worker is still writing, so withhold.
    idx = _enabled_with_index(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.client, "unwatch_all",
                        lambda *a: {"ok": False, "error": "queue busy"})
    assert cli.main(["disable", "--purge"]) == 1
    assert idx.exists()
    assert "retry" in capsys.readouterr().err.lower()


def test_disable_purge_proceeds_when_daemon_down(tmp_path, monkeypatch):
    # No daemon => nothing can be writing the index => purge is safe.
    idx = _enabled_with_index(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.client, "unwatch_all",
                        lambda *a: {"ok": False, "error": "daemon not running"})
    assert cli.main(["disable", "--purge"]) == 0
    assert not idx.exists()


def _raise_unavail(*a, **k):
    raise cli.client.DaemonUnavailable("down")


# --- search-status message mapping ---

@pytest.mark.parametrize("status,needle", [
    ("warming", "warming up"),
    ("empty", "no indexable files"),
    ("timeout", "timed out"),
    ("index_error", "code-search reindex"),
])
def test_search_status_messages(tmp_path, monkeypatch, capsys, status, needle):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    monkeypatch.setattr(cli.client, "search",
                        lambda *a, **k: {"ok": False, "status": status})
    assert cli.main(["search", "x"]) == 1
    assert needle in capsys.readouterr().err


def test_search_daemon_unavailable(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    monkeypatch.setattr(cli.client, "search", _raise_unavail)
    assert cli.main(["search", "x"]) == 1
    assert "daemon unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("env,expected", [
    ({}, None),
    ({"CLAUDE_SESSION_ID": "never-set-by-claude"}, None),
    ({"CLAUDE_CODE_SESSION_ID": "from-claude"}, "from-claude"),
    ({"CODE_SEARCH_SESSION_ID": "from-hook",
      "CLAUDE_CODE_SESSION_ID": "from-claude"}, "from-hook"),
    ({"CODE_SEARCH_SESSION_ID": "", "CLAUDE_CODE_SESSION_ID": "from-claude"},
     "from-claude"),
    ({"CODE_SEARCH_SESSION_ID": "", "CLAUDE_CODE_SESSION_ID": ""}, None),
])
def test_search_sends_session_id_hint(tmp_path, monkeypatch, env, expected):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    for name in ("CODE_SEARCH_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                 "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    sent = {}
    monkeypatch.setattr(
        cli.client, "search",
        lambda root, query, **kw: sent.update(kw) or {"ok": True, "results": []})
    assert cli.main(["search", "x"]) == 2
    assert sent["session_id"] == expected


# --- enable --dry-run / daemon-unavailable ---

def test_enable_dry_run_changes_nothing(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert cli.main(["enable", "--dry-run"]) == 0
    assert not registry.resolve(repo).registered
    assert "dry run" in capsys.readouterr().out.lower()


def test_enable_daemon_unavailable_still_registers(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "_ensure_setup", lambda: True)
    monkeypatch.setattr(cli.client, "watch", _raise_unavail)
    assert cli.main(["enable"]) == 0
    assert registry.resolve(repo).registered
    assert "daemon failed to start" in capsys.readouterr().err


# --- status ---

def test_status_reports_daemon_up(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    monkeypatch.setattr(cli.client, "status",
                        lambda: {"uptime_s": 7, "watched": ["a", "b"]})
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "daemon: up 7s, watching 2 repo(s)" in out


def test_status_reports_daemon_down(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    monkeypatch.setattr(cli.client, "status", _raise_unavail)
    assert cli.main(["status"]) == 0
    assert "daemon: not running" in capsys.readouterr().out


# --- reindex ---

def test_reindex_queued(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli.client, "watch", lambda *a: {"ok": True})
    monkeypatch.setattr(cli.client, "request", lambda *a, **k: {"ok": True})
    assert cli.main(["reindex"]) == 0
    assert "reindex queued" in capsys.readouterr().out


def test_reindex_error(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli.client, "watch", lambda *a: {"ok": True})
    monkeypatch.setattr(cli.client, "request",
                        lambda *a, **k: {"ok": False, "error": "boom"})
    assert cli.main(["reindex"]) == 1
    assert "boom" in capsys.readouterr().out


def test_reindex_daemon_unavailable(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli.client, "watch", _raise_unavail)
    assert cli.main(["reindex"]) == 1
    assert "down" in capsys.readouterr().err


# --- gc / setup ---

def test_gc_reports_reaped_count(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["gc"]) == 0
    assert "gc: reaped 0 index(es)" in capsys.readouterr().out


def test_setup_delegates_to_setup_venv(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.setup_venv, "main", lambda: 0)
    assert cli.main(["setup"]) == 0


# --- doctor ---

import copy
import json
import os
import sys

from engine import offline

PINNED = offline.MODEL_REVISIONS[offline.DEFAULT_MODEL]
READY = {"state": "ready", "device": "cuda:0", "name": "AMD Radeon RX 7900 XT",
         "model": offline.DEFAULT_MODEL, "revision": PINNED,
         "hub_cache": "/daemon/hub", "cached": True, "offline": True}
OBSERVER = {"kind": "InotifyObserver", "alive": True}


class FakeDaemon:
    """Answers the daemon commands doctor sends."""

    def __init__(self):
        self.model = dict(READY)
        self.watched = {}
        self.observer = dict(OBSERVER)
        self.watch_response = None
        self.sent = []
        self.unwatched = []

    def request(self, req, timeout=0):
        self.sent.append(req["cmd"])
        cmd = req["cmd"]
        if cmd == "status":
            return {"ok": True, "pid": 42, "uptime_s": 3,
                    "watched": copy.deepcopy(self.watched),
                    "queue_pending": [], "queue_active": None,
                    "model": dict(self.model)}
        if cmd == "watch":
            if self.watch_response is not None:
                return self.watch_response
            w = self.watched.setdefault("rid1", {
                "path": req["repo"], "sessions": [],
                "observer": self.observer})
            w["sessions"].append(req["session_pid"])
            return {"ok": True, "repo_id": "rid1"}
        return {"ok": True}

    def unwatch(self, repo, pid):
        self.unwatched.append((str(repo), pid))


@pytest.fixture
def fake(monkeypatch):
    """A healthy install; tests break one component at a time."""
    d = FakeDaemon()
    monkeypatch.setattr(cli, "_doctor_venv",
                        lambda: cli._check("venv", "pass", "fine"))
    monkeypatch.setattr(cli.client, "request", d.request)
    monkeypatch.setattr(cli.client, "unwatch", d.unwatch)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    return d


@pytest.fixture
def enabled_repo(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    return repo


def _ping_fails(fake, monkeypatch):
    def request(req, timeout=0):
        raise cli.client.DaemonUnavailable("[Errno 111] Connection refused")
    monkeypatch.setattr(cli.client, "request", request)


def test_doctor_outside_repo_skips_repo_checks(tmp_path, monkeypatch, capsys,
                                               fake):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "PASS  registry" in out
    assert "PASS  daemon          pid 42, up 3s\n" in out
    assert "PASS  compute device  cuda:0 (AMD Radeon RX 7900 XT)" in out
    assert "SKIP  watcher" in out and "SKIP  test search" in out
    assert "All checks passed." in out
    assert fake.unwatched == []


def test_doctor_json_in_enabled_repo(enabled_repo, monkeypatch, capsys, fake):
    seen = {}
    monkeypatch.setattr(cli.client, "search", lambda *a, **k: seen.update(k)
                        or {"ok": True, "results": [["a.py", 1, 2, "x", ""]]})
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["failed"] == []
    by_name = {c["name"]: c for c in report["checks"]}
    assert list(by_name) == ["registry", "venv", "daemon", "compute device",
                             "model cache", "watcher", "test search"]
    assert all(c["status"] == "pass" for c in report["checks"])
    assert by_name["compute device"]["detail"]["device"] == "cuda:0"
    assert by_name["watcher"]["detail"]["observer"]["alive"] is True
    assert report["system"]["home"] == str(paths.home())
    # the daemon's view of the cache, not this process's
    cache = by_name["model cache"]["detail"]
    assert cache["checked_by"] == "daemon"
    assert cache["hub_cache"] == "/daemon/hub" and cache["revision"] == PINNED
    assert PINNED[:12] in by_name["model cache"]["summary"]
    # the probe is not written to the usage log, and the watch is removed
    assert seen["no_log"] is True and seen["session_id"] == "doctor"
    assert fake.unwatched == [(str(enabled_repo), os.getpid())]


def test_doctor_text_prints_each_check_as_it_finishes(tmp_path, monkeypatch,
                                                      capsys, fake):
    monkeypatch.chdir(tmp_path)
    printed_before_device = []
    real = cli._doctor_device

    def device(model):
        printed_before_device.append(capsys.readouterr().out)
        return real(model)
    monkeypatch.setattr(cli, "_doctor_device", device)
    assert cli.main(["doctor"]) == 0
    assert "PASS  daemon" in printed_before_device[0]


def test_doctor_daemon_hung_holds_pid_lock(tmp_path, monkeypatch, capsys, fake):
    monkeypatch.chdir(tmp_path)
    _ping_fails(fake, monkeypatch)
    monkeypatch.setattr(cli.setup_venv, "_daemon_lock_free", lambda: False)
    paths.pid_path().write_text("4242")
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  daemon" in out and "pid 4242" in out
    assert "holds the pid lock" in out
    assert "SKIP  compute device" in out
    assert "1 check(s) failed" in out


def test_doctor_daemon_cannot_start_without_venv(tmp_path, monkeypatch, capsys,
                                                 fake):
    monkeypatch.chdir(tmp_path)
    _ping_fails(fake, monkeypatch)
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "cannot start without the venv" in out
    assert chr(0x2014) not in out     # no em-dash


def test_doctor_daemon_spawn_failed_reports_log(tmp_path, monkeypatch, capsys,
                                                fake):
    monkeypatch.chdir(tmp_path)
    _ping_fails(fake, monkeypatch)
    py = paths.venv_python()
    py.parent.mkdir(parents=True)
    py.touch()
    (paths.logs_dir() / "daemon.log").write_text("ImportError: no torch\n")
    monkeypatch.setattr(cli.client, "ensure_daemon", lambda: False)
    assert cli.main(["doctor", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    daemon = [c for c in report["checks"] if c["name"] == "daemon"][0]
    assert "failed to start" in daemon["summary"]
    assert daemon["detail"]["log_tail"] == ["ImportError: no torch"]


def test_doctor_fails_on_old_daemon_without_cache_status(tmp_path, monkeypatch,
                                                         capsys, fake):
    monkeypatch.chdir(tmp_path)
    fake.model = {"state": "ready", "device": "cpu", "name": None}
    assert cli.main(["doctor"]) == 1
    assert "older code" in capsys.readouterr().out


def test_doctor_waits_for_model_load(tmp_path, monkeypatch, capsys, fake):
    monkeypatch.chdir(tmp_path)
    states = iter([{"state": "not_loaded"},            # daemon check
                   {"state": "not_loaded"}, {"state": "loading"},
                   {"state": "ready", "device": "mps:0", "name": None}])
    real = fake.request

    def request(req, timeout=0):
        if req["cmd"] == "status":
            fake.model = {**READY, "name": None, **next(states)}
        return real(req, timeout)
    monkeypatch.setattr(cli.client, "request", request)
    assert cli.main(["doctor"]) == 0
    assert "load_model" in fake.sent        # doctor triggers the load itself
    assert "PASS  compute device  mps:0\n" in capsys.readouterr().out


def test_doctor_model_error_is_one_line_and_skips_search(
        enabled_repo, monkeypatch, capsys, fake):
    fake.model = dict(READY, state="error",
                      error="RuntimeError: the cached copy is broken\n"
                            "  second line\n  third line")
    monkeypatch.setattr(cli.client, "search", lambda *a, **k: pytest.fail(
        "doctor must not wait on a search when the model did not load"))
    assert cli.main(["doctor"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "FAIL  compute device  model failed to load: RuntimeError: the " \
           "cached copy is broken" in lines
    assert not any("second line" in l for l in lines)
    assert "SKIP  test search     needs the model" in lines
    assert fake.unwatched            # the watch is still removed


def test_doctor_model_still_loading(tmp_path, monkeypatch, capsys, fake):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DOCTOR_MODEL_WAIT", 0.0)
    fake.model = dict(READY, state="loading")
    assert cli.main(["doctor"]) == 1
    assert "still loading" in capsys.readouterr().out


def test_doctor_waits_longer_when_model_must_download(monkeypatch, fake):
    monkeypatch.setattr(cli, "DOCTOR_MODEL_WAIT", 0.0)
    monkeypatch.setattr(cli, "DOCTOR_DOWNLOAD_WAIT", 7.0)
    fake.model = dict(READY, state="loading", cached=False)
    clock = __import__("itertools").count()
    monkeypatch.setattr(cli.time, "time", lambda: float(next(clock)))
    check, _ = cli._doctor_device(dict(fake.model))
    assert "after 7s" in check["summary"]


def test_doctor_model_cache_uses_daemon_answer(fake):
    c = cli._doctor_model_cache(dict(READY, cached=False))
    assert c["status"] == "fail"
    assert "/daemon/hub" in c["summary"] and PINNED[:12] in c["summary"]


def test_doctor_model_cache_without_daemon_uses_loader_rules(tmp_path,
                                                             monkeypatch):
    hub = tmp_path / "hub"
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(hub))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    snaps = hub / "models--nomic-ai--CodeRankEmbed" / "snapshots"
    # a snapshot of some other revision does not count
    (snaps / "abc").mkdir(parents=True)
    (snaps / "abc" / "config.json").write_text("{}")
    c = cli._doctor_model_cache()
    assert c["status"] == "fail" and c["detail"]["checked_by"] == "cli"
    assert c["detail"]["hub_cache"] == str(hub)
    # nor does a partial download of the pinned one
    (snaps / PINNED).mkdir()
    (snaps / PINNED / "config.json").write_text("{}")
    assert cli._doctor_model_cache()["status"] == "fail"
    for f in offline._MODEL_FILES:
        (snaps / PINNED / f).parent.mkdir(parents=True, exist_ok=True)
        (snaps / PINNED / f).write_text("x")
    c = cli._doctor_model_cache()
    assert c["status"] == "pass" and c["detail"]["revision"] == PINNED


def test_doctor_watcher_fails_when_observer_dead(tmp_path, fake):
    fake.observer["alive"] = False
    assert cli._doctor_watcher(tmp_path)["status"] == "fail"


def test_doctor_watcher_reports_daemon_error_text(tmp_path, fake):
    fake.watch_response = {"ok": False,
                           "error": "OSError: inotify watch limit reached"}
    c = cli._doctor_watcher(tmp_path)
    assert c["status"] == "fail"
    assert "inotify watch limit reached" in c["summary"]


def test_doctor_watcher_says_whether_a_session_was_watching(tmp_path, fake):
    c = cli._doctor_watcher(tmp_path)
    assert c["status"] == "pass"
    assert "no session was watching" in c["summary"]
    assert c["detail"]["live_sessions_before"] == []
    # now a live session (this process) and a dead one hold the watch
    fake.watched["rid1"]["sessions"] = [os.getpid(), 2 ** 22 + 12345]
    c = cli._doctor_watcher(tmp_path)
    assert "1 live session(s) watching" in c["summary"]
    assert c["detail"]["live_sessions_before"] == [os.getpid()]


@pytest.mark.parametrize("resp,status", [
    ({"ok": False, "status": "empty"}, "pass"),
    ({"ok": False, "status": "timeout"}, "skip"),
    ({"ok": False, "status": "index_error", "error": "boom\nmore"}, "fail"),
])
def test_doctor_search_outcomes(tmp_path, monkeypatch, resp, status):
    monkeypatch.setattr(cli.client, "search", lambda *a, **k: resp)
    c = cli._doctor_search(tmp_path)
    assert c["status"] == status and "\n" not in c["summary"]


def test_doctor_venv_missing(tmp_path):
    c = cli._doctor_venv()
    assert c["status"] == "fail" and "code-search setup" in c["summary"]


def test_doctor_venv_reports_missing_package(tmp_path, monkeypatch):
    py = paths.venv_python()
    py.parent.mkdir(parents=True)
    py.symlink_to(sys.executable)
    monkeypatch.setattr(cli, "_required_packages",
                        lambda: ["pip", "no-such-package-xyz"])
    c = cli._doctor_venv()
    assert c["status"] == "fail" and "no-such-package-xyz" in c["summary"]
    assert c["detail"]["packages"]["pip"]


def test_doctor_required_packages_come_from_requirements():
    names = cli._required_packages()
    assert names[0] == "torch"
    assert {"chromadb", "sentence-transformers", "tree-sitter"} <= set(names)


def test_doctor_registry_states(tmp_path):
    assert cli._doctor_registry()["status"] == "pass"     # no file yet
    repo = make_repo(tmp_path)
    registry.enable(repo)
    c = cli._doctor_registry()
    assert c["status"] == "pass" and c["summary"] == "1 repo(s), 1 worktree(s)"
    reg = registry.load()
    for fam in reg["repos"].values():
        for wt in fam["worktrees"].values():
            wt["path"] = str(tmp_path / "gone")
    registry.save(reg)
    assert "1 dead path(s)" in cli._doctor_registry()["summary"]


def test_doctor_fails_on_corrupt_registry(enabled_repo, capsys, fake):
    paths.registry_path().write_text("{not json")
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  registry" in out and "unreadable" in out


def test_doctor_log_tail_is_readable(tmp_path):
    log = tmp_path / "daemon.log"
    log.write_bytes(b"Loading model\n\n"
                    b"\x1b[KScanning files... 1 / 3\r\x1b[KScanning files... 3 / 3\n"
                    b"Batches:   0%|\r"
                    b"Batches: 100%|##########| 1/1\r\n"
                    b"\n   \nDone\n")
    assert cli._log_tail(log) == ["Loading model", "Scanning files... 3 / 3",
                                  "Batches: 100%|##########| 1/1", "Done"]
    assert cli._log_tail(tmp_path / "missing.log") == []


def test_cli_never_imports_from_the_project_directory(tmp_path):
    """The CLI runs in the user's project. A project with its own `engine`
    package or a `json.py` must not be imported in place of the plugin's
    engine or the standard library, and the command must still work there."""
    import os
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    repo = make_repo(tmp_path)
    marker = tmp_path / "project-code-ran"
    (repo / "engine").mkdir()
    for shadow in (repo / "engine" / "__init__.py", repo / "json.py",
                   repo / "argparse.py"):
        shadow.write_text(f"open({str(marker)!r}, 'w').close()\n")
    registry.enable(repo)
    # a relative entry in the user's own PYTHONPATH must not help either
    env = dict(os.environ, CODE_SEARCH_HOME=str(tmp_path / "csh"),
               PYTHONPATH=".:")
    out = subprocess.run([str(root / "bin" / "code-search"), "status"],
                         cwd=repo, env=env, capture_output=True, text=True)
    assert not marker.exists(), "project code was imported by the CLI"
    assert out.returncode == 0, out.stderr
    # the repo is found from the working directory, as before
    assert str(repo.resolve()) in out.stdout
    assert "daemon: not running" in out.stdout
    out = subprocess.run([str(root / "bin" / "code-search"), "gc"],
                         cwd=repo / "engine", env=env, capture_output=True,
                         text=True)
    assert out.returncode == 0 and "gc:" in out.stdout, out.stderr
    assert not marker.exists()
    out = subprocess.run([str(root / "bin" / "code-search"), "--help"],
                         cwd=repo, env=env, capture_output=True, text=True)
    assert out.returncode == 0 and "usage: code-search" in out.stdout
