# tests/engine/test_local_only.py
"""Local-only guarantee: once the model is cached, index and search open no
network socket. Unix sockets (the daemon's own) are the only ones allowed."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from engine import offline, paths
from tests.engine.test_daemon import _req
from tests.engine.test_repoident import make_repo, _git

ROOT = Path(__file__).resolve().parents[2]

# Loaded by every Python process that has its directory on PYTHONPATH, so the
# tripwire is in place before the daemon imports anything. It records the
# attempt as well as refusing it: Hugging Face swallows connection errors and
# falls back to its cache, so a refusal alone would go unnoticed.
_TRIPWIRE = '''
import os
import socket

_LOG = os.environ["CODE_SEARCH_NETBLOCK_LOG"]


def _note(line):
    with open(_LOG, "a") as f:
        f.write(f"{line} pid={os.getpid()}\\n")


def _refuse(what):
    _note(f"BLOCKED {what}")
    raise OSError(f"network blocked by test: {what}")


def _guard(name):
    real = getattr(socket.socket, name)

    def guarded(self, *args, **kwargs):
        if self.family != socket.AF_UNIX:
            _refuse(f"{name} family={self.family!r} args={args!r}")
        return real(self, *args, **kwargs)
    setattr(socket.socket, name, guarded)


for _name in ("connect", "connect_ex", "sendto"):
    _guard(_name)


def _no_dns(*args, **kwargs):
    _refuse(f"name lookup args={args!r}")


for _name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
    setattr(socket, _name, _no_dns)

_note("LOADED")
'''


@pytest.fixture
def tripwire(tmp_path):
    """(env, log): env makes every child Python refuse and record any
    non-Unix socket use. It carries no offline setting of its own, so the
    code under test has to go offline by itself."""
    block_dir = tmp_path / "netblock"
    block_dir.mkdir()
    (block_dir / "sitecustomize.py").write_text(_TRIPWIRE)
    log = tmp_path / "netblock.log"
    env = {k: v for k, v in os.environ.items()
           if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
                        "HF_HUB_DISABLE_TELEMETRY")}
    env["PYTHONPATH"] = f"{block_dir}{os.pathsep}{ROOT}"
    env["CODE_SEARCH_NETBLOCK_LOG"] = str(log)
    return env, log


def _blocked(log):
    return [l for l in log.read_text().splitlines() if l.startswith("BLOCKED")]


# -- the tripwire itself ------------------------------------------------
@pytest.mark.parametrize("attempt", [
    "socket.create_connection(('127.0.0.1', 9), timeout=1)",
    "socket.socket(socket.AF_INET).connect(('127.0.0.1', 9))",
    "socket.socket(socket.AF_INET6).connect_ex(('::1', 9))",
    "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('127.0.0.1', 9))",
    "socket.getaddrinfo('huggingface.co', 443)",
])
def test_tripwire_records_network_attempts(tripwire, attempt):
    env, log = tripwire
    r = subprocess.run([sys.executable, "-c", f"import socket; {attempt}"],
                       env=env, capture_output=True, text=True)
    assert r.returncode != 0
    assert len(_blocked(log)) == 1, r.stderr


def test_tripwire_allows_unix_sockets(tripwire, tmp_path):
    env, log = tripwire
    code = ("import socket, sys\n"
            "srv = socket.socket(socket.AF_UNIX)\n"
            "srv.bind(sys.argv[1]); srv.listen(1)\n"
            "socket.socket(socket.AF_UNIX).connect(sys.argv[1])\n")
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path / "s")],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert _blocked(log) == []


# -- offline detection (no model, no network) ---------------------------
def _fake_snapshot(hub: Path, files=offline._MODEL_FILES) -> None:
    snap = (hub / "models--nomic-ai--CodeRankEmbed" / "snapshots"
            / offline.MODEL_REVISIONS[offline.DEFAULT_MODEL])
    for f in files:
        (snap / f).parent.mkdir(parents=True, exist_ok=True)
        (snap / f).write_text("x")


@pytest.fixture
def hf_env(monkeypatch):
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
                "XDG_CACHE_HOME", "HF_HUB_OFFLINE",
                "HF_HUB_DISABLE_TELEMETRY"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_hub_cache_dir_follows_huggingface_precedence(hf_env, tmp_path):
    assert offline.hub_cache_dir() == Path.home() / ".cache/huggingface/hub"
    hf_env.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert offline.hub_cache_dir() == tmp_path / "xdg/huggingface/hub"
    hf_env.setenv("HF_HOME", str(tmp_path / "home"))
    assert offline.hub_cache_dir() == tmp_path / "home/hub"
    hf_env.setenv("HUGGINGFACE_HUB_CACHE", str(tmp_path / "old"))
    assert offline.hub_cache_dir() == tmp_path / "old"
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path / "new"))
    assert offline.hub_cache_dir() == tmp_path / "new"


def test_hub_cache_dir_matches_huggingface_hub():
    # Fresh interpreter: huggingface_hub fixes its constants at import.
    code = ("from engine import offline\n"
            "from huggingface_hub import constants\n"
            "assert str(offline.hub_cache_dir()) == constants.HF_HUB_CACHE, "
            "(offline.hub_cache_dir(), constants.HF_HUB_CACHE)\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_first_download_stays_online(hf_env, tmp_path):
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))
    assert not offline.is_cached()
    assert offline.apply() is False
    assert "HF_HUB_OFFLINE" not in os.environ
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_interrupted_download_stays_online(hf_env, tmp_path):
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_snapshot(tmp_path, [f for f in offline._MODEL_FILES
                              if f != "model.safetensors"])
    # a snapshot entry whose blob never finished is a dangling symlink
    snap = next((tmp_path / "models--nomic-ai--CodeRankEmbed"
                 / "snapshots").iterdir())
    (snap / "model.safetensors").symlink_to(tmp_path / "missing-blob")
    assert offline.apply() is False
    assert "HF_HUB_OFFLINE" not in os.environ


def test_cached_model_goes_offline(hf_env, tmp_path):
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_snapshot(tmp_path)
    assert offline.is_cached()
    assert offline.apply() is True
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_unpinned_model_is_never_cached(hf_env, tmp_path):
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))
    _fake_snapshot(tmp_path)
    assert not offline.is_cached("microsoft/graphcodebert-base")


def test_embedding_import_takes_huggingface_offline(tmp_path):
    # The variables only count if they are set before huggingface_hub is
    # imported. Checked in a fresh interpreter against a fake complete cache.
    _fake_snapshot(tmp_path)
    env = {k: v for k, v in os.environ.items()
           if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
                        "HF_HUB_DISABLE_TELEMETRY")}
    env["HF_HUB_CACHE"] = str(tmp_path)
    code = ("import engine.repo_index\n"
            "from huggingface_hub import constants\n"
            "assert constants.HF_HUB_OFFLINE is True\n"
            "assert constants.HF_HUB_DISABLE_TELEMETRY is True\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# -- chromadb telemetry -------------------------------------------------
def test_chroma_client_opens_with_telemetry_off(tmp_path, monkeypatch):
    from engine import repo_index
    seen = {}

    def fake_client(path, settings=None):
        seen["settings"] = settings
        return object()

    monkeypatch.setattr(repo_index.chromadb, "PersistentClient", fake_client)
    repo_index.RepoIndex(tmp_path, tmp_path / "idx")._chroma()
    assert seen["settings"].anonymized_telemetry is False


# -- the real thing -----------------------------------------------------
needs_model = pytest.mark.skipif(
    not offline.is_cached(),
    reason=(f"{offline.DEFAULT_MODEL} at revision "
            f"{offline.MODEL_REVISIONS[offline.DEFAULT_MODEL]} is not in the "
            f"Hugging Face cache ({offline.hub_cache_dir()}); load it once "
            f"with network access to enable this test"))


@pytest.mark.slow
@needs_model
def test_index_and_search_with_network_blocked(tripwire, tmp_path, monkeypatch):
    env, log = tripwire
    home = tmp_path / "csh"
    monkeypatch.setenv("CODE_SEARCH_HOME", str(home))
    env["CODE_SEARCH_HOME"] = str(home)

    repo = make_repo(tmp_path)
    (repo / "auth.py").write_text("def authenticate(u, p):\n    return True\n")
    _git("add", ".", cwd=repo)
    from engine import registry
    registry.enable(repo)

    daemon_log = tmp_path / "daemon.log"
    with open(daemon_log, "w") as out:
        proc = subprocess.Popen([sys.executable, "-m", "engine.daemon"],
                                env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 30
        while not paths.socket_path().exists():
            assert time.time() < deadline, "daemon socket never appeared"
            assert proc.poll() is None, daemon_log.read_text()
            time.sleep(0.2)
        r = _req({"cmd": "watch", "repo": str(repo),
                  "session_pid": os.getpid()})
        assert r["ok"], r
        res = _req({"cmd": "search", "repo": str(repo),
                    "query": "authentication", "n_results": 5}, timeout=300.0)
        assert res["ok"], (res, daemon_log.read_text())
        assert any("auth.py" in row[0] for row in res["results"])
    finally:
        try:
            _req({"cmd": "shutdown"}, timeout=10)
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    lines = log.read_text().splitlines()
    assert f"LOADED pid={proc.pid}" in lines, "tripwire was not in the daemon"
    assert _blocked(log) == [], daemon_log.read_text()


@pytest.mark.slow
@needs_model
def test_remote_model_code_runs_at_the_pinned_revision():
    from engine.embedding import HFCodeEmbeddingFunction
    fn = HFCodeEmbeddingFunction(offline.DEFAULT_MODEL)
    revision = offline.MODEL_REVISIONS[offline.DEFAULT_MODEL]
    remote = sorted(m for m in sys.modules
                    if m.startswith("transformers_modules.") and m.count("."))
    code_modules = [m for m in remote if m.rsplit(".", 1)[-1].endswith("nomic_bert")]
    assert code_modules, remote
    # every remote-code module comes from CodeRankEmbed at the pinned commit
    assert all(f".CodeRankEmbed.{revision}." in m for m in code_modules), remote
    assert f".CodeRankEmbed.{revision}." in type(
        fn._st_model[0].auto_model).__module__
