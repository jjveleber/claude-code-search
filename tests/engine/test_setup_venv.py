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


@pytest.fixture(autouse=True)
def stock_torch(monkeypatch):
    """Default: no GPU probe, stock torch. Build tests override."""
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "stock")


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


# --- torch build: ROCm on WSL2 with a usable AMD GPU, stock elsewhere ---

_REAL_TORCH_BUILD = setup_venv._torch_build
_ROCMINFO_GPU = "  Name:                    gfx1100\n"


_REAL_EXISTS = setup_venv.os.path.exists


def _fake_dxg(monkeypatch, present):
    """Fake only /dev/dxg; every other path is answered for real."""
    monkeypatch.setattr(
        setup_venv.os.path, "exists",
        lambda p: present if str(p) == "/dev/dxg" else _REAL_EXISTS(p))


def _fake_machine(monkeypatch, dxg, rocminfo, returncode=0):
    """Fake the two probes: /dev/dxg and `rocminfo`. rocminfo is its stdout,
    or None for "not installed". Returns the env the probe was run with.
    venv and pip calls behave like _fake_run(0)."""
    monkeypatch.setattr(setup_venv, "_torch_build", _REAL_TORCH_BUILD)
    _fake_dxg(monkeypatch, dxg)
    seen = {"pip": []}

    def run(cmd, *a, **k):
        if cmd == ["rocminfo"]:
            seen["env"] = k.get("env")
            if rocminfo is None:
                raise FileNotFoundError("rocminfo")
            return subprocess.CompletedProcess(
                cmd, returncode, stdout=rocminfo, stderr="")
        if str(cmd[0]).endswith("pip"):
            seen["pip"].append([str(c) for c in cmd[1:]])
        else:
            _fake_venv_python()
        return _Completed(0)
    monkeypatch.setattr(subprocess, "run", run)
    return seen


def test_torch_build_rocm_on_wsl2_with_usable_rocm(monkeypatch):
    seen = _fake_machine(monkeypatch, dxg=True, rocminfo=_ROCMINFO_GPU)
    assert setup_venv._torch_build() == "rocm"
    # rocminfo sees nothing through /dev/dxg without this flag
    assert seen["env"]["HSA_ENABLE_DXG_DETECTION"] == "1"


@pytest.mark.parametrize("rocminfo", [
    None, "", "ROCk module is NOT loaded\n",
    # "gfx" somewhere is not a device line
    "error: no gfx device found\n",
    "      Name:                    amdgcn-amd-amdhsa--gfx1100\n",
])
def test_torch_build_stock_on_wsl2_without_usable_rocm(monkeypatch, rocminfo):
    _fake_machine(monkeypatch, dxg=True, rocminfo=rocminfo)
    assert setup_venv._torch_build() == "stock"


def test_torch_build_stock_when_rocminfo_exits_nonzero(monkeypatch):
    _fake_machine(monkeypatch, dxg=True, rocminfo=_ROCMINFO_GPU, returncode=1)
    assert setup_venv._torch_build() == "stock"


def test_rocm_probe_survives_undecodable_output(monkeypatch, tmp_path):
    # Real subprocess, real decoding: bytes that are not UTF-8 must not
    # crash setup, and the device line after them still counts.
    monkeypatch.setattr(setup_venv, "_torch_build", _REAL_TORCH_BUILD)
    _fake_dxg(monkeypatch, True)
    fake = tmp_path / "bin" / "rocminfo"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nprintf '\\377\\376 junk\\n"
                    "  Name:                    gfx1100\\n'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    assert setup_venv._torch_build() == "rocm"


def test_torch_build_stock_when_rocminfo_hangs(monkeypatch):
    _fake_machine(monkeypatch, dxg=True, rocminfo=_ROCMINFO_GPU)

    def hang(cmd, *a, **k):
        raise subprocess.TimeoutExpired(cmd, k["timeout"])
    monkeypatch.setattr(subprocess, "run", hang)
    assert setup_venv._torch_build() == "stock"


def test_torch_build_stock_without_dxg(monkeypatch):
    # Plain Linux and macOS (MPS comes with the stock build): no /dev/dxg,
    # so ROCm is not even probed.
    _fake_machine(monkeypatch, dxg=False, rocminfo=_ROCMINFO_GPU)

    def boom(*a, **k):
        raise AssertionError("rocminfo must not run without /dev/dxg")
    monkeypatch.setattr(subprocess, "run", boom)
    assert setup_venv._torch_build() == "stock"


def _record_pip(monkeypatch):
    """Like _fake_run(0), recording the arguments of every pip call."""
    calls = []

    def run(cmd, *a, **k):
        if str(cmd[0]).endswith("pip"):
            calls.append([str(c) for c in cmd[1:]])
        else:
            _fake_venv_python()
        return _Completed(0)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


_PIP_REQUIREMENTS = ["install", "-r", str(setup_venv.REQUIREMENTS)]


def test_main_installs_only_requirements_for_stock(monkeypatch, capsys):
    _fake_dxg(monkeypatch, False)
    calls = _record_pip(monkeypatch)
    assert setup_venv.main() == 0
    assert calls == [_PIP_REQUIREMENTS]
    assert "ROCm" not in capsys.readouterr().out


def test_main_installs_rocm_torch_before_requirements(monkeypatch, capsys):
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")
    calls = _record_pip(monkeypatch)
    assert setup_venv.main() == 0
    assert calls == [
        ["install", "torch==2.11.0+rocm7.2",
         "--index-url", "https://download.pytorch.org/whl/rocm7.2"],
        _PIP_REQUIREMENTS,
    ]
    assert paths.venv_ok_path().read_text() == setup_venv._marker("rocm")
    assert setup_venv.venv_ok() is True


def test_main_no_marker_when_rocm_torch_install_fails(monkeypatch, capsys):
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")
    calls = []

    def run(cmd, *a, **k):
        if str(cmd[0]).endswith("pip"):
            calls.append(cmd)
            return _Completed(1)
        _fake_venv_python()
        return _Completed(0)
    monkeypatch.setattr(subprocess, "run", run)
    assert setup_venv.main() == 1
    assert len(calls) == 1          # requirements not attempted after it
    assert not paths.venv_ok_path().exists()


@pytest.mark.parametrize("rocminfo", [None, "no devices\n"])
def test_main_says_gpu_needs_rocm_when_dxg_without_rocm(
        monkeypatch, capsys, rocminfo):
    # The real _torch_build over faked probes, not the autouse stub. The line
    # must hold on NVIDIA and Intel WSL2 machines too, and with no rocminfo.
    seen = _fake_machine(monkeypatch, dxg=True, rocminfo=rocminfo)
    assert setup_venv.main() == 0
    assert seen["pip"] == [_PIP_REQUIREMENTS]
    out = capsys.readouterr().out
    assert "If this machine has an AMD GPU" in out
    assert "needs ROCm" in out and "README" in out
    assert "rocminfo" not in out
    assert paths.venv_ok_path().read_text() == setup_venv._req_hash()


# --- marker: the torch build is part of what makes a venv ok ---

def test_markers_differ_by_build():
    assert setup_venv._marker("stock") == setup_venv._req_hash()
    assert setup_venv._marker("rocm") != setup_venv._marker("stock")
    assert setup_venv.ROCM_TORCH in setup_venv._marker("rocm")


def test_venv_ok_accepts_either_build_without_probing(monkeypatch):
    # enable and the session hook call venv_ok() on every run: it must not
    # probe the GPU, nor report a working stock venv as stale just because
    # the machine has since gained ROCm.
    def boom(*a, **k):
        raise AssertionError("venv_ok must not probe")
    monkeypatch.setattr(setup_venv, "_torch_build", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    _fake_venv_python()
    for build in ("stock", "rocm"):
        paths.venv_ok_path().write_text(setup_venv._marker(build))
        assert setup_venv.venv_ok() is True


def test_venv_ok_false_when_rocm_pin_changed(monkeypatch):
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("rocm"))
    monkeypatch.setattr(setup_venv, "ROCM_TORCH", "torch==9.9.9+rocm9.9")
    assert setup_venv.venv_ok() is False


def test_setup_rebuilds_stock_venv_once_rocm_is_usable(monkeypatch, capsys):
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("stock"))
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")
    calls = _record_pip(monkeypatch)
    assert setup_venv.main() == 0
    assert len(calls) == 2 and "torch==2.11.0+rocm7.2" in calls[0]
    assert "Removing stale venv" in capsys.readouterr().out
    # no rebuild loop: the next run is a no-op
    calls.clear()
    assert setup_venv.main() == 0
    assert calls == []
    assert "already up to date" in capsys.readouterr().out


def test_failed_rebuild_to_rocm_leaves_no_valid_marker(monkeypatch, capsys):
    # venv.ok lives outside the venv dir. A stock marker surviving a failed
    # rebuild would vouch for a broken venv.
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("stock"))
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")
    monkeypatch.setattr(subprocess, "run", _fake_run(1))
    assert setup_venv.main() == 1
    assert not paths.venv_ok_path().exists()
    assert setup_venv.venv_ok() is False


def test_marker_removed_before_the_venv_is_rebuilt(monkeypatch, capsys):
    # Interrupted rebuild (python -m venv raising, Ctrl-C): no marker either.
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("stock"))
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")

    def run(cmd, *a, **k):
        assert not paths.venv_ok_path().exists()
        raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        setup_venv.main()
    assert setup_venv.venv_ok() is False


def test_marker_kept_when_daemon_blocks_the_rebuild(monkeypatch, capsys):
    # Nothing was removed, so the working stock venv must stay "ok".
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("stock"))
    monkeypatch.setattr(setup_venv, "_torch_build", lambda: "rocm")
    monkeypatch.setattr(setup_venv, "_stop_daemon", lambda: False)
    assert setup_venv.main() == 1
    assert setup_venv.venv_ok() is True


def test_rocm_venv_rebuilt_as_rocm_when_probe_says_stock(monkeypatch, capsys):
    # Requirements (or the ROCm pin) changed, and the probe fails at that
    # moment: the rebuild must not silently drop the user to CPU.
    _fake_venv_python()
    paths.venv_ok_path().write_text(
        "hash-of-older-requirements torch==2.10.0+rocm7.1")
    calls = _record_pip(monkeypatch)       # autouse probe says "stock"
    assert setup_venv.main() == 0
    assert len(calls) == 2 and setup_venv.ROCM_TORCH in calls[0]
    assert paths.venv_ok_path().read_text() == setup_venv._marker("rocm")


def test_setup_keeps_rocm_venv_when_probe_says_stock(monkeypatch, capsys):
    # A ROCm venv also runs on CPU. A failed rocminfo probe must not swap it
    # for a multi-GB stock download.
    _fake_venv_python()
    paths.venv_ok_path().write_text(setup_venv._marker("rocm"))

    def boom(*a, **k):
        raise AssertionError("must not rebuild a ROCm venv to stock")
    monkeypatch.setattr(subprocess, "run", boom)
    assert setup_venv.main() == 0
    assert "already up to date" in capsys.readouterr().out
    assert paths.venv_ok_path().read_text() == setup_venv._marker("rocm")


# --- requirements: the model stack must be pinned ---

def test_model_stack_is_pinned_exactly():
    # An unpinned transformers upgrade broke CodeRankEmbed on a fresh install
    # (AttributeError: get_extended_attention_mask). Exact pins only.
    lines = [l.strip() for l in setup_venv.REQUIREMENTS.read_text().splitlines()
             if l.strip() and not l.startswith("#")]
    for pkg in ("transformers", "sentence-transformers", "chromadb",
                "huggingface_hub"):
        match = [l for l in lines if l.split("==")[0] == pkg]
        assert match and "==" in match[0], f"{pkg} must be pinned with =="
