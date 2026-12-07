import json
import os
import socket
import threading
import pytest
from engine import client, paths


@pytest.fixture(autouse=True)
def csh(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    paths.ensure_home()


def fake_daemon(responses):
    """Serve canned responses on the real socket path; returns stop()."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(paths.socket_path()))
    srv.listen(8)
    srv.settimeout(5)
    stop_flag = threading.Event()

    def run():
        i = 0
        while not stop_flag.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            with conn:
                conn.recv(65536)
                resp = responses[min(i, len(responses) - 1)]
                i += 1
                conn.sendall(json.dumps(resp).encode() + b"\n")
    t = threading.Thread(target=run, daemon=True)
    t.start()

    def stop():
        stop_flag.set()
        srv.close()
    return stop


def test_request_round_trip():
    stop = fake_daemon([{"ok": True, "pid": 1}])
    try:
        assert client.request({"cmd": "ping"})["ok"]
    finally:
        stop()


@pytest.mark.parametrize("raw", [
    b'{"ok": "\xff"}\n', b"\x80\x81\n", b"not json\n", b"\n", b""])
def test_request_with_an_unusable_answer_is_daemon_unavailable(raw):
    """Bytes that are not UTF-8 raise UnicodeDecodeError, a ValueError but
    not a JSONDecodeError: callers only handle DaemonUnavailable."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(paths.socket_path()))
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(raw)
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        with pytest.raises(client.DaemonUnavailable):
            client.request({"cmd": "reindex"}, timeout=5.0)
    finally:
        t.join(5)
        srv.close()


def test_request_raises_when_no_daemon():
    with pytest.raises(client.DaemonUnavailable):
        client.request({"cmd": "ping"})


def test_search_retries_through_warming(monkeypatch):
    monkeypatch.setattr(client, "ensure_daemon", lambda: True)
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    stop = fake_daemon([
        {"ok": False, "status": "warming"},
        {"ok": False, "status": "warming"},
        {"ok": True, "results": [["a.py", 1, 2, "x", "prod"]]},
    ])
    try:
        r = client.search("/repo", "query")
        assert r["ok"] and r["results"][0][0] == "a.py"
    finally:
        stop()


def test_search_returns_timeout_after_deadline(monkeypatch):
    monkeypatch.setattr(client, "ensure_daemon", lambda: True)
    monkeypatch.setattr(client, "request",
                        lambda payload, timeout=60.0: {"ok": False,
                                                        "status": "warming"})
    r = client.search("/repo", "query", warm_deadline=0.0)
    assert r == {"ok": False, "status": "timeout"}


def test_search_sends_session_id_null_by_default(monkeypatch):
    sent = []
    monkeypatch.setattr(client, "request",
                        lambda payload, timeout=60.0: sent.append(payload)
                        or {"ok": True, "results": []})
    client.search("/repo", "query")
    client.search("/repo", "query", session_id="abc")
    assert [p["session_id"] for p in sent] == [None, "abc"]


def test_ensure_daemon_false_without_venv():
    # venv_python() does not exist in the tmp CODE_SEARCH_HOME
    assert client.ensure_daemon() is False


def test_daemon_is_not_started_in_the_callers_directory(monkeypatch, tmp_path):
    """`python -m engine.daemon` puts the working directory first on sys.path.
    Started in the user's project, a project `engine` package would be run by
    the venv python in place of the plugin's."""
    py = paths.venv_python()
    py.parent.mkdir(parents=True)
    py.touch()
    seen = {}

    def fake_popen(argv, **kw):
        seen.update(kw, argv=argv)
        raise OSError("not started in this test")

    monkeypatch.setattr(client.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(client, "request",
                        lambda *a, **k: (_ for _ in ()).throw(
                            client.DaemonUnavailable("down")))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError):
        client.ensure_daemon()
    assert seen["argv"][1:] == ["-m", "engine.daemon"]
    assert seen["cwd"] == str(client.PLUGIN_ROOT)
