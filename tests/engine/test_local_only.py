# tests/engine/test_local_only.py
"""Local-only guarantee: once the model is cached, index and search open no
network socket. Unix sockets (the daemon's own) are the only ones allowed."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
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


# bind and listen too: nothing may serve on a network port either
for _name in ("connect", "connect_ex", "sendto", "sendmsg", "bind", "listen"):
    _guard(_name)


def _no_dns(*args, **kwargs):
    _refuse(f"name lookup args={args!r}")


for _name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex",
              "gethostbyaddr", "getnameinfo"):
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
    "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendmsg([b'x'], [], 0, ('127.0.0.1', 9))",
    "socket.socket(socket.AF_INET).bind(('127.0.0.1', 0))",
    "socket.socket(socket.AF_INET6).bind(('::1', 0))",
    "socket.socket(socket.AF_INET).listen(1)",
    "socket.getaddrinfo('huggingface.co', 443)",
    "socket.gethostbyname('huggingface.co')",
    "socket.gethostbyaddr('127.0.0.1')",
    "socket.getnameinfo(('127.0.0.1', 443), 0)",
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


def test_hub_cache_dir_treats_empty_variables_as_unset(hf_env):
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
                "XDG_CACHE_HOME"):
        hf_env.setenv(var, "")
    assert offline.hub_cache_dir() == Path.home() / ".cache/huggingface/hub"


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


# -- how the model is loaded (no model, no network) ----------------------
@pytest.fixture
def fake_loaders(monkeypatch):
    import huggingface_hub
    import sentence_transformers
    calls = {}

    def fake_snapshot_download(repo, **kwargs):
        calls["snapshot"] = (repo, kwargs)
        return "/the/snapshot"

    def fake_st(name, **kwargs):
        calls["st"] = (name, kwargs)
        return object()

    monkeypatch.setattr(huggingface_hub, "snapshot_download",
                        fake_snapshot_download)
    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", fake_st)
    return calls


@pytest.mark.parametrize("decided_offline", [True, False])
def test_load_uses_pinned_snapshot_and_the_one_offline_decision(
        fake_loaders, monkeypatch, hf_env, tmp_path, decided_offline):
    from engine import embedding
    # The cache state now says the opposite of what was decided at import (a
    # download finished, or files vanished, in between). The decision made
    # at import is the one that counts.
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))
    if not decided_offline:
        _fake_snapshot(tmp_path)
    monkeypatch.setattr(embedding, "_OFFLINE", decided_offline)
    embedding._load(offline.DEFAULT_MODEL, "cpu")
    repo, kwargs = fake_loaders["snapshot"]
    assert repo == offline.DEFAULT_MODEL
    assert kwargs == {
        "revision": offline.MODEL_REVISIONS[offline.DEFAULT_MODEL],
        "cache_dir": tmp_path, "local_files_only": decided_offline,
        "token": False}
    # the model is loaded from that directory, never by repo name
    assert fake_loaders["st"] == ("/the/snapshot", {
        "trust_remote_code": True, "local_files_only": True, "device": "cpu"})


def test_unpinned_model_never_runs_remote_code(fake_loaders):
    from engine import embedding
    embedding._load("microsoft/graphcodebert-base", None)
    assert "snapshot" not in fake_loaders
    name, kwargs = fake_loaders["st"]
    assert name == "microsoft/graphcodebert-base"
    assert not kwargs.get("trust_remote_code")


def _child_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
                        "HF_HUB_DISABLE_TELEMETRY", "HF_HOME",
                        "HUGGINGFACE_HUB_CACHE", "SENTENCE_TRANSFORMERS_HOME")}
    env.update(extra)
    return env


def test_damaged_cache_error_says_how_to_reset(tmp_path):
    # Every file present but none of them valid: "cached", offline, and the
    # load fails. The error has to name the directory to delete.
    _fake_snapshot(tmp_path)
    code = ("from engine.embedding import HFCodeEmbeddingFunction\n"
            "try:\n"
            "    HFCodeEmbeddingFunction('nomic-ai/CodeRankEmbed', device='cpu')\n"
            "except RuntimeError as e:\n"
            "    print('MSG', e)\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                       env=_child_env(HF_HUB_CACHE=str(tmp_path)),
                       capture_output=True, text=True)
    msg = [l for l in r.stdout.splitlines() if l.startswith("MSG ")]
    assert msg, (r.stdout, r.stderr)
    assert str(tmp_path / "models--nomic-ai--CodeRankEmbed") in msg[0]
    assert "delete" in msg[0] and "network" in msg[0]


# -- the real thing -----------------------------------------------------
@pytest.fixture
def real_model():
    """Skip without the cached model, unless CODE_SEARCH_REQUIRE_MODEL=1
    (CI sets it after pre-caching): then a missing model is a failure, so
    the guarantee cannot go unchecked behind a skip."""
    if offline.is_cached():
        return
    why = (f"{offline.DEFAULT_MODEL} at revision "
           f"{offline.MODEL_REVISIONS[offline.DEFAULT_MODEL]} is not in the "
           f"Hugging Face cache ({offline.hub_cache_dir()}); load it once "
           f"with network access to enable this test")
    if os.environ.get("CODE_SEARCH_REQUIRE_MODEL") == "1":
        pytest.fail(f"CODE_SEARCH_REQUIRE_MODEL=1 but {why}")
    pytest.skip(why)


def test_real_model_fixture_fails_instead_of_skipping_when_required(
        hf_env, tmp_path, request):
    hf_env.setenv("HF_HUB_CACHE", str(tmp_path))   # empty cache
    hf_env.setenv("CODE_SEARCH_REQUIRE_MODEL", "1")
    with pytest.raises(pytest.fail.Exception, match="REQUIRE_MODEL"):
        request.getfixturevalue("real_model")


@pytest.mark.slow
def test_index_and_search_with_network_blocked(real_model, tripwire, tmp_path,
                                               monkeypatch):
    env, log = tripwire
    # A short home of its own: the daemon socket lives in it and AF_UNIX
    # paths are capped near 100 bytes, which a deep --basetemp can exceed.
    home = Path(tempfile.mkdtemp(prefix="cs-"))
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
        shutil.rmtree(home, ignore_errors=True)

    lines = log.read_text().splitlines()
    assert f"LOADED pid={proc.pid}" in lines, "tripwire was not in the daemon"
    assert _blocked(log) == [], daemon_log.read_text()


# Loads the model in a fresh interpreter and reports what the load touched.
_LOAD_REPORT = '''
import json, os, sys
import engine.embedding as embedding      # first: takes the process offline

import huggingface_hub, huggingface_hub.file_download
import safetensors.torch
import transformers.utils.hub

hub_calls, weights = [], []
real_download = huggingface_hub.file_download.hf_hub_download
real_load = safetensors.torch.load_file


def spy_download(*args, **kwargs):
    hub_calls.append({"args": [str(a) for a in args],
                      "revision": kwargs.get("revision")})
    return real_download(*args, **kwargs)


def spy_load(filename, *args, **kwargs):
    weights.append(str(filename))
    return real_load(filename, *args, **kwargs)


huggingface_hub.hf_hub_download = spy_download
huggingface_hub.file_download.hf_hub_download = spy_download
transformers.utils.hub.hf_hub_download = spy_download
safetensors.torch.load_file = spy_load

fn = embedding.HFCodeEmbeddingFunction("nomic-ai/CodeRankEmbed", device="cpu")
vector = fn(["user authentication"])[0]
remote = {name: mod.__file__ for name, mod in sorted(sys.modules.items())
          if name.startswith("transformers_modules.")
          and getattr(mod, "__file__", None)
          and not mod.__file__.endswith("__init__.py")}
print("REPORT " + json.dumps({
    "offline": embedding._OFFLINE, "dim": len(vector), "weights": weights,
    "hub_calls": hub_calls, "remote": remote}))
'''


@pytest.mark.slow
def test_weights_and_code_load_from_the_pinned_snapshot(real_model, tripwire,
                                                        tmp_path):
    # A cache holding the pinned snapshot and nothing else: no refs/main (as
    # left by `hf download --revision`, snapshot_download(revision=...), or a
    # CI cache step), and SENTENCE_TRANSFORMERS_HOME pointing somewhere
    # empty. Loading by repo name fails on both. It also fetches the weights
    # with no revision at all, which is what the spies are for.
    revision = offline.MODEL_REVISIONS[offline.DEFAULT_MODEL]
    real_snapshot = offline.model_cache_dir() / "snapshots" / revision
    hub = tmp_path / "hub"
    pinned = hub / "models--nomic-ai--CodeRankEmbed" / "snapshots" / revision
    pinned.parent.mkdir(parents=True)
    pinned.symlink_to(real_snapshot, target_is_directory=True)
    empty = tmp_path / "st-home"
    empty.mkdir()

    env, log = tripwire
    env = dict(_child_env(HF_HUB_CACHE=str(hub),
                          SENTENCE_TRANSFORMERS_HOME=str(empty),
                          HF_MODULES_CACHE=str(tmp_path / "modules")),
               PYTHONPATH=env["PYTHONPATH"],
               CODE_SEARCH_NETBLOCK_LOG=env["CODE_SEARCH_NETBLOCK_LOG"])
    r = subprocess.run([sys.executable, "-c", _LOAD_REPORT], cwd=tmp_path,
                       env=env, capture_output=True, text=True)
    lines = [l for l in r.stdout.splitlines() if l.startswith("REPORT ")]
    assert r.returncode == 0 and lines, (r.stdout[-2000:], r.stderr[-4000:])
    report = json.loads(lines[0][len("REPORT "):])

    assert report["offline"] is True and report["dim"] == 768
    assert _blocked(log) == []
    assert list(empty.iterdir()) == []

    # weights: one file, read from the pinned snapshot directory
    assert report["weights"] == [str(pinned / "model.safetensors")]
    # nothing was resolved through the Hub by repo name, pinned or not
    assert report["hub_calls"] == []

    # code: every remote module is a byte-for-byte copy of a file in the
    # pinned snapshot
    assert {Path(f).name for f in report["remote"].values()} == {
        "configuration_hf_nomic_bert.py", "modeling_hf_nomic_bert.py"}
    for name, file in report["remote"].items():
        assert Path(file).read_bytes() == (
            real_snapshot / Path(file).name).read_bytes(), name


# -- the usage report (no model, no daemon) -----------------------------
@pytest.mark.parametrize("argv", [["insights"], ["insights", "--json"],
                                  ["insights", "--episodes"],
                                  ["insights", "--no-replay", "--repo"]])
def test_insights_with_network_blocked(tripwire, tmp_path, monkeypatch,
                                       argv):
    """`insights` reads the local log and prints: it opens no network
    socket, starts no daemon and writes nothing."""
    from engine import registry, usagelog
    from tests.engine.test_insights import A, Log
    env, log = tripwire
    home = tmp_path / "csh"
    env["CODE_SEARCH_HOME"] = str(home)
    repo = make_repo(tmp_path)
    monkeypatch.setenv("CODE_SEARCH_HOME", str(home))
    reg = registry.enable(repo)
    events = Log(repo=reg.repo_id, family=reg.family_id)
    events.session_start(0)
    events.prompt(1, "A")
    events.search(10, "where is the thing", A)
    events.grep(20, "thing")
    for ev in events.events:
        assert usagelog.append(ev)
    # A reader must not need the writers' lock file, nor make one.
    (home / "logs" / "usage.lock").unlink()

    def tree():
        return sorted((str(p.relative_to(home)), p.stat().st_size)
                      for p in home.rglob("*"))
    before = tree()
    # The real launcher sets PYTHONPATH itself, so the tripwire comes in
    # through the `python3` it finds on PATH: a wrapper that adds the
    # tripwire directory and runs the interpreter of this test run.
    block_dir = env["PYTHONPATH"].split(os.pathsep)[0]
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python3").write_text(
        '#!/bin/sh\nPYTHONPATH="%s:$PYTHONPATH" exec "%s" "$@"\n'
        % (block_dir, sys.executable))
    (shim / "python3").chmod(0o755)
    env["PATH"] = str(shim) + os.pathsep + env["PATH"]
    # the fixture log has a fixed date: a wide window keeps it in view
    r = subprocess.run([str(ROOT / "bin" / "code-search"), *argv,
                        "--days", "3650"], cwd=repo,
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert r.stderr == ""
    assert "1 searches" in r.stdout or '"searches": 1' in r.stdout \
        or "episode 1 of 1" in r.stdout, r.stdout
    assert "LOADED" in log.read_text(), "tripwire was not in the CLI process"
    assert _blocked(log) == []
    # no daemon was started, and nothing was written under the home
    assert not (home / "daemon.sock").exists()
    assert not (home / "daemon.pid").exists()
    assert tree() == before


@pytest.mark.parametrize("argv, sessions, rc", [
    (["tune"], 2, 0), (["tune", "--apply"], 2, 0), (["tune", "--reset"], 2, 0),
    (["tune"], 12, 1), (["tune", "--apply"], 12, 1)])
def test_tune_with_network_blocked(tripwire, tmp_path, monkeypatch, argv,
                                   sessions, rc):
    """`tune` reads the local log. Short of data it says so; with enough
    data and no daemon it says that. Either way it opens no network socket,
    starts no daemon and writes nothing."""
    from engine import registry, usagelog
    from tests.engine.test_insights import A, Log
    env, log = tripwire
    home = tmp_path / "csh"
    env["CODE_SEARCH_HOME"] = str(home)
    repo = make_repo(tmp_path)
    monkeypatch.setenv("CODE_SEARCH_HOME", str(home))
    reg = registry.enable(repo)
    for s in range(sessions):
        events = Log(session="sess-%d" % s, repo=reg.repo_id,
                     family=reg.family_id)
        events.session_start(0)
        for i in range(5):
            events.prompt(1000 * i + 1, "P%d" % i)
            events.search(1000 * i + 10, "where is thing %d %d" % (s, i), A)
            events.edit(1000 * i + 300, "a.py", 1, 1)
        for ev in events.events:
            assert usagelog.append(ev)

    def tree():
        return sorted((str(p.relative_to(home)), p.read_bytes())
                      for p in home.rglob("*") if p.is_file())
    before = tree()
    r = subprocess.run([sys.executable, "-m", "engine.cli", *argv], cwd=repo,
                       env=env, capture_output=True, text=True)
    assert r.returncode == rc, (r.stdout, r.stderr)
    if argv[-1] == "--reset":
        assert "nothing to reset" in r.stdout
    elif rc == 0:
        assert "not enough data: 10 of 50 queries, 2 of 10 sessions" \
            in r.stdout and r.stderr == ""
    else:
        assert r.stdout == "" and r.stderr.startswith(
            "code-search tune: the search daemon is not running")
    assert "LOADED" in log.read_text(), "tripwire was not in the CLI process"
    assert _blocked(log) == []
    # no daemon was started, and nothing was written under the home
    assert not (home / "daemon.sock").exists()
    assert not (home / "daemon.pid").exists()
    assert tree() == before
