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

def _pass(name):
    return lambda *a: cli._check(name, "pass", "fine")


def _doctor_status(model, watched=None):
    return {"ok": True, "pid": 42, "uptime_s": 3, "watched": watched or {},
            "queue_pending": [], "queue_active": None, "model": model}


@pytest.fixture
def healthy(monkeypatch):
    """Every doctor component passing; tests break one at a time."""
    st = _doctor_status({"state": "ready", "device": "cuda:0",
                         "name": "AMD Radeon RX 7900 XT"})
    monkeypatch.setattr(cli, "_doctor_venv", _pass("venv"))
    monkeypatch.setattr(cli, "_doctor_model_cache", _pass("model cache"))
    monkeypatch.setattr(cli.client, "status", lambda: st)
    monkeypatch.setattr(cli.client, "request", lambda req, timeout=0: st)
    return st


def test_doctor_outside_repo_skips_repo_checks(tmp_path, monkeypatch, capsys,
                                               healthy):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "PASS  compute device  cuda:0 (AMD Radeon RX 7900 XT)" in out
    assert "SKIP  watcher" in out and "SKIP  test search" in out
    assert "All checks passed." in out


def test_doctor_json_in_enabled_repo(tmp_path, monkeypatch, capsys, healthy):
    import json
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    registry.enable(repo)
    healthy["watched"]["rid1"] = {
        "path": str(repo), "sessions": [1],
        "observer": {"kind": "InotifyObserver", "alive": True}}
    monkeypatch.setattr(cli.client, "watch",
                        lambda r, p: {"ok": True, "repo_id": "rid1"})
    seen = {}
    monkeypatch.setattr(cli.client, "search", lambda *a, **k: seen.update(k)
                        or {"ok": True, "results": [["a.py", 1, 2, "x", ""]]})
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["failed"] == []
    by_name = {c["name"]: c for c in report["checks"]}
    assert set(by_name) == {"venv", "model cache", "compute device", "daemon",
                            "watcher", "test search"}
    assert all(c["status"] == "pass" for c in report["checks"])
    assert by_name["compute device"]["detail"]["device"] == "cuda:0"
    assert by_name["watcher"]["detail"]["observer"]["alive"] is True
    assert report["system"]["home"] == str(paths.home())
    assert seen["session_id"] == "doctor"   # keeps it out of usage stats


def test_doctor_fails_when_daemon_cannot_start(tmp_path, monkeypatch, capsys,
                                               healthy):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.client, "status", _raise_unavail)
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  daemon" in out
    assert "SKIP  compute device" in out
    assert "1 check(s) failed" in out


def test_doctor_fails_on_old_daemon_without_model_status(tmp_path, monkeypatch,
                                                         capsys, healthy):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.client, "status",
                        lambda: {"ok": True, "uptime_s": 1, "watched": {}})
    assert cli.main(["doctor"]) == 1
    assert "older code" in capsys.readouterr().out


def test_doctor_waits_for_model_load(tmp_path, monkeypatch, capsys, healthy):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    sent = []
    models = iter([{"state": "not_loaded"}, {"state": "loading"},
                   {"state": "ready", "device": "mps:0", "name": None}])

    def request(req, timeout=0):
        sent.append(req["cmd"])
        return {"ok": True} if req["cmd"] == "load_model" \
            else _doctor_status(next(models))
    monkeypatch.setattr(cli.client, "request", request)
    assert cli.main(["doctor"]) == 0
    assert sent[0] == "load_model"          # doctor triggers the load itself
    assert "PASS  compute device  mps:0" in capsys.readouterr().out


@pytest.mark.parametrize("model,needle", [
    ({"state": "error", "error": "OSError: no network"}, "OSError: no network"),
    ({"state": "loading"}, "still loading"),
])
def test_doctor_device_failures(tmp_path, monkeypatch, capsys, healthy,
                                model, needle):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DOCTOR_MODEL_WAIT", 0.0)
    monkeypatch.setattr(cli.client, "request",
                        lambda req, timeout=0: _doctor_status(model))
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  compute device" in out and needle in out


def test_doctor_watcher_fails_when_observer_dead(tmp_path, monkeypatch, healthy):
    repo = make_repo(tmp_path)
    healthy["watched"]["rid1"] = {
        "path": str(repo), "sessions": [1],
        "observer": {"kind": "Observer", "alive": False}}
    monkeypatch.setattr(cli.client, "watch",
                        lambda r, p: {"ok": True, "repo_id": "rid1"})
    assert cli._doctor_watcher(repo)["status"] == "fail"


@pytest.mark.parametrize("resp,status", [
    ({"ok": False, "status": "empty"}, "pass"),
    ({"ok": False, "status": "timeout"}, "fail"),
    ({"ok": False, "status": "index_error", "error": "boom"}, "fail"),
])
def test_doctor_search_outcomes(tmp_path, monkeypatch, resp, status):
    monkeypatch.setattr(cli.client, "search", lambda *a, **k: resp)
    assert cli._doctor_search(tmp_path)["status"] == status


def test_doctor_venv_missing(tmp_path):
    c = cli._doctor_venv()
    assert c["status"] == "fail" and "code-search setup" in c["summary"]


def test_doctor_venv_reports_missing_package(tmp_path, monkeypatch):
    import sys
    py = paths.venv_python()
    py.parent.mkdir(parents=True)
    py.symlink_to(sys.executable)
    monkeypatch.setattr(cli, "_required_packages",
                        lambda: ["pytest", "no-such-package-xyz"])
    c = cli._doctor_venv()
    assert c["status"] == "fail" and "no-such-package-xyz" in c["summary"]
    assert c["detail"]["packages"]["pytest"]


def test_doctor_required_packages_come_from_requirements():
    names = cli._required_packages()
    assert names[0] == "torch"
    assert {"chromadb", "sentence-transformers", "tree-sitter"} <= set(names)


def test_doctor_model_cache(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    c = cli._doctor_model_cache()
    assert c["status"] == "fail" and "nomic-ai/CodeRankEmbed" in c["summary"]
    snap = hub / "models--nomic-ai--CodeRankEmbed" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}")
    c = cli._doctor_model_cache()
    assert c["status"] == "pass"
    assert c["detail"]["snapshots"] == {"nomic-ai/CodeRankEmbed": ["abc"],
                                        "nomic-ai/nomic-bert-2048": []}
