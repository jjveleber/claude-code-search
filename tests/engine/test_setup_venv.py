# tests/engine/test_setup_venv.py
import subprocess

import pytest

import fcntl
import sys

from engine import paths, setup_venv

_REAL_PICK_PYTHON = setup_venv._pick_python
_REAL_PY_VERSION = setup_venv._py_version


@pytest.fixture(autouse=True)
def csh(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    paths.ensure_home()


def _fake_venv_python():
    """Create a fake venv interpreter so venv_ok()'s existence check passes."""
    py = paths.venv_python()
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("#!/bin/sh\n")


# --- venv_ok(): marker matches sha256 of requirements.txt AND venv exists ---

def test_venv_ok_true_when_marker_matches_and_venv_present():
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._req_hash())
    assert setup_venv.venv_ok() is True


def test_venv_ok_false_when_marker_missing():
    _fake_venv_python()
    assert setup_venv.venv_ok() is False


def test_venv_ok_false_when_marker_stale():
    _fake_venv_python()
    paths.venv_ok_path().write_text("not-the-hash")
    assert setup_venv.venv_ok() is False


def test_venv_ok_false_when_venv_deleted_despite_marker():
    # Marker survives but the venv dir was removed — must NOT report ok, else
    # setup says "already up to date" while the daemon can't start.
    paths.venv_ok_path().write_text(setup_venv._req_hash())
    assert not paths.venv_python().exists()
    assert setup_venv.venv_ok() is False


def test_venv_ok_ignores_surrounding_whitespace():
    _fake_venv_python()
    paths.venv_ok_path().write_text(f"  {setup_venv._req_hash()}\n")
    assert setup_venv.venv_ok() is True


# --- main(): success-only venv.ok invariant ---

class _Completed:
    def __init__(self, returncode):
        self.returncode = returncode


def _fake_run(returncode_for_pip):
    """subprocess.run stub: `python -m venv` materializes the interpreter and
    succeeds; pip gets the given returncode. Match on the pip *executable*
    (cmd[0]), not a substring — the tmp_path can itself contain 'pip'."""
    def run(cmd, *a, **k):
        if str(cmd[0]).endswith("pip"):
            return _Completed(returncode_for_pip)
        _fake_venv_python()      # `python -m venv` (check=True) must succeed
        return _Completed(0)
    return run


@pytest.fixture(autouse=True)
def supported_interpreters(monkeypatch):
    """Default: every interpreter probes as supported. Version tests override."""
    monkeypatch.setattr(setup_venv, "_py_version", lambda exe: (3, 12))
    monkeypatch.setattr(setup_venv, "_pick_python", lambda: "python3.12")


def test_main_writes_marker_on_pip_success(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", _fake_run(0))
    assert setup_venv.main() == 0
    assert paths.venv_ok_path().read_text() == setup_venv._req_hash()
    assert setup_venv.venv_ok() is True


def test_main_leaves_no_marker_on_pip_failure(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", _fake_run(1))
    assert setup_venv.main() == 1
    assert not paths.venv_ok_path().exists()
    assert setup_venv.venv_ok() is False
    assert "without venv.ok marker" in capsys.readouterr().err


def test_main_skips_build_when_already_ok(monkeypatch, capsys):
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._req_hash())

    def boom(*a, **k):
        raise AssertionError("subprocess.run must not be called when venv is ok")

    monkeypatch.setattr(subprocess, "run", boom)
    assert setup_venv.main() == 0
    assert "already up to date" in capsys.readouterr().out


# --- interpreter selection: tree-sitter-languages has no wheels past 3.12 ---

def test_supported_range():
    assert setup_venv._supported((3, 10)) and setup_venv._supported((3, 12))
    # pinned transformers / sentence-transformers require >= 3.10
    assert not setup_venv._supported((3, 9))
    assert not setup_venv._supported((3, 13))
    assert not setup_venv._supported(None)


def test_pick_python_falls_back_to_supported_on_path(monkeypatch):
    monkeypatch.setattr(setup_venv, "_pick_python", _REAL_PICK_PYTHON)
    monkeypatch.setattr(setup_venv.sys, "version_info", (3, 14, 0))
    monkeypatch.setattr(setup_venv.shutil, "which",
                        lambda n: "/x/python3.11" if n == "python3.11" else None)
    monkeypatch.setattr(setup_venv, "_py_version", lambda exe: (3, 11))
    assert setup_venv._pick_python() == "/x/python3.11"


def test_pick_python_skips_too_old_running_interpreter(monkeypatch):
    monkeypatch.setattr(setup_venv, "_pick_python", _REAL_PICK_PYTHON)
    monkeypatch.setattr(setup_venv.sys, "version_info", (3, 9, 6))
    monkeypatch.setattr(setup_venv.shutil, "which",
                        lambda n: "/x/python3.12" if n == "python3.12" else None)
    assert setup_venv._pick_python() == "/x/python3.12"


def test_pick_python_prefers_supported_running_interpreter(monkeypatch):
    monkeypatch.setattr(setup_venv, "_pick_python", _REAL_PICK_PYTHON)
    monkeypatch.setattr(setup_venv.sys, "version_info", (3, 12, 3))
    assert setup_venv._pick_python() == sys.executable


def test_py_version_probes_a_real_interpreter(monkeypatch):
    monkeypatch.setattr(setup_venv, "_py_version", _REAL_PY_VERSION)
    assert setup_venv._py_version(sys.executable) == tuple(sys.version_info[:2])
    assert setup_venv._py_version("/nonexistent/python") is None


def test_pick_python_none_when_nothing_supported(monkeypatch):
    monkeypatch.setattr(setup_venv, "_pick_python", _REAL_PICK_PYTHON)
    monkeypatch.setattr(setup_venv.sys, "version_info", (3, 14, 0))
    monkeypatch.setattr(setup_venv.shutil, "which", lambda n: None)
    assert setup_venv._pick_python() is None


def test_main_fails_clearly_without_supported_python(monkeypatch, capsys):
    monkeypatch.setattr(setup_venv, "_pick_python", lambda: None)

    def boom(*a, **k):
        raise AssertionError("must not build a venv with no interpreter")

    monkeypatch.setattr(subprocess, "run", boom)
    assert setup_venv.main() == 1
    assert "No supported Python" in capsys.readouterr().err
    assert not paths.venv_ok_path().exists()


def test_main_keeps_existing_venv_without_supported_python(monkeypatch, capsys):
    # Nothing to rebuild with: the stale venv must survive, not be deleted
    # and then left unreplaced.
    _fake_venv_python()
    monkeypatch.setattr(setup_venv, "_pick_python", lambda: None)
    assert setup_venv.main() == 1
    assert paths.venv_python().exists()


def test_main_refuses_to_rebuild_under_a_running_daemon(monkeypatch, capsys):
    # A daemon holding its pid lock runs out of the venv; deleting it under
    # the daemon breaks lazy imports and leaves the old packages serving.
    _fake_venv_python()
    monkeypatch.setattr(setup_venv, "DAEMON_STOP_WAIT", 0.3)
    paths.pid_path().write_text("1")
    with open(paths.pid_path()) as held:
        fcntl.flock(held, fcntl.LOCK_EX)

        def boom(*a, **k):
            raise AssertionError("must not rebuild while the daemon runs")

        monkeypatch.setattr(subprocess, "run", boom)
        assert setup_venv.main() == 1
    assert paths.venv_python().exists()
    assert "daemon is still busy" in capsys.readouterr().err


def test_main_unlinks_symlinked_venv_without_touching_target(
        monkeypatch, tmp_path, capsys):
    external = tmp_path / "external-venv"
    (external / "bin").mkdir(parents=True)
    (external / "bin" / "python3").write_text("#!/bin/sh\n")
    paths.venv_dir().symlink_to(external)
    monkeypatch.setattr(subprocess, "run", _fake_run(0))
    assert setup_venv.main() == 0
    assert (external / "bin" / "python3").exists()     # target untouched
    assert not paths.venv_dir().is_symlink()           # replaced by a real venv
    assert setup_venv.venv_ok() is True


def test_main_rebuilds_stale_venv_from_scratch(monkeypatch, capsys):
    # A venv without a matching marker (failed first run, unsupported
    # interpreter, or older requirements) is rebuilt, never installed over.
    _fake_venv_python()
    stale = paths.venv_dir() / "stale-package"
    stale.write_text("x")
    paths.venv_ok_path().write_text("hash-of-older-requirements")
    monkeypatch.setattr(subprocess, "run", _fake_run(0))
    assert setup_venv.main() == 0
    assert not stale.exists()
    assert paths.venv_python().exists()
    assert setup_venv.venv_ok() is True


# --- requirements: the model stack must be pinned ---

def test_model_stack_is_pinned_exactly():
    # An unpinned transformers upgrade broke CodeRankEmbed on a fresh install
    # (AttributeError: get_extended_attention_mask). Exact pins only.
    lines = [l.strip() for l in setup_venv.REQUIREMENTS.read_text().splitlines()
             if l.strip() and not l.startswith("#")]
    for pkg in ("transformers", "sentence-transformers", "chromadb"):
        match = [l for l in lines if l.split("==")[0] == pkg]
        assert match and "==" in match[0], f"{pkg} must be pinned with =="
