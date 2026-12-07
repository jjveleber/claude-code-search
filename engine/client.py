"""Socket client for the daemon. Stdlib only — used by hooks."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from pathlib import Path

from engine import paths

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class DaemonUnavailable(Exception):
    pass


def request(payload: dict, timeout: float = 30.0) -> dict:
    sp = paths.socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sp))
            s.sendall(json.dumps(payload).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.split(b"\n")[0])
    except (OSError, ValueError) as e:
        # ValueError: an answer that is not JSON, or not UTF-8
        raise DaemonUnavailable(str(e))


def ensure_daemon() -> bool:
    try:
        if request({"cmd": "ping"}, timeout=3.0).get("ok"):
            return True
    except DaemonUnavailable:
        pass
    py = paths.venv_python()
    if not py.exists():
        return False
    paths.ensure_home()
    log = open(paths.logs_dir() / "daemon.log", "a")
    env = dict(os.environ, PYTHONPATH=str(PLUGIN_ROOT))
    try:
        # cwd: `-m` puts the working directory first on sys.path, and that
        # must not be the user's project (it may have its own `engine`)
        subprocess.Popen([str(py), "-m", "engine.daemon"], env=env,
                         cwd=str(PLUGIN_ROOT),
                         stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)
    finally:
        log.close()   # child keeps its own inherited fd; don't leak ours in
                      # the parent — even if Popen itself raises (bad exec)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if request({"cmd": "ping"}, timeout=2.0).get("ok"):
                return True
        except DaemonUnavailable:
            time.sleep(0.3)
    return False


def search(repo, query, n_results=5, all_files=False, use_bm25=False,
           session_id=None, warm_deadline=300.0, no_log=False):
    payload = {"cmd": "search", "repo": str(repo), "query": query,
               "n_results": n_results, "all_files": all_files,
               "use_bm25": use_bm25, "session_id": session_id,
               "no_log": no_log}
    spawns = 0
    deadline = time.time() + warm_deadline
    while True:
        try:
            resp = request(payload, timeout=60.0)
        except DaemonUnavailable:
            spawns += 1
            if spawns > 3 or not ensure_daemon():
                raise
            continue
        if resp.get("status") == "warming":
            if time.time() < deadline:
                time.sleep(2.0)
                continue
            return {"ok": False, "status": "timeout"}
        return resp


def watch(repo, session_pid):
    if not ensure_daemon():
        raise DaemonUnavailable("venv missing — run: code-search setup")
    return request({"cmd": "watch", "repo": str(repo),
                    "session_pid": session_pid}, timeout=30.0)


def unwatch(repo, session_pid):
    try:
        return request({"cmd": "unwatch", "repo": str(repo),
                        "session_pid": session_pid}, timeout=5.0)
    except DaemonUnavailable:
        return {"ok": False, "error": "daemon not running"}


def unwatch_all(repo, rids=None):
    """Drop the watches for `repo`'s whole family regardless of session pid —
    used by `disable`, which is never itself a registered session. `rids` are
    the family's worktree ids (from registry.disable) so the daemon stops and
    closes every one before signalling the CLI it may purge their index dirs.

    Timeout must exceed the daemon's queue-drain wait (120s): disable blocks
    until any in-flight index finishes, so purge can't race a live writer."""
    try:
        return request({"cmd": "unwatch_all", "repo": str(repo), "rids": rids},
                       timeout=130.0)
    except DaemonUnavailable:
        return {"ok": False, "error": "daemon not running"}


def status():
    if not ensure_daemon():
        raise DaemonUnavailable("venv missing — run: code-search setup")
    return request({"cmd": "status"}, timeout=10.0)
