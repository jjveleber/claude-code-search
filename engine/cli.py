# engine/cli.py
"""Deterministic CLI — all state-changing logic lives here, not in slash
command prose. Stdlib only (search results come from the daemon)."""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from engine import (client, migrate, offline, paths, registry,
                    repoident, setup_venv)


def _ensure_setup() -> bool:
    if setup_venv.venv_ok():
        return True
    return setup_venv.main() == 0


def _root() -> Path | None:
    return repoident.repo_root(Path.cwd())


def _session_id_hint():
    """The Claude session this search runs in, for the usage log: the first
    non-empty of the two environment variables, else None."""
    return os.environ.get("CODE_SEARCH_SESSION_ID") \
        or os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def format_results(results) -> None:
    # exact output format copied from search_code.py format_results
    for i, (path, start, end, text, file_type) in enumerate(results, 1):
        label = f" [{file_type}]" if file_type else ""
        print(f"MATCH {i}: {path}{label} (lines {start}-{end})")
        print("-" * 40)
        print(text)
        if not text.endswith("\n"):
            print()
        print()


def cmd_search(args) -> int:
    root = _root()
    if root is None:
        print("not a git repository", file=sys.stderr)
        return 1
    r = registry.resolve(root)
    if not r.family_enabled:
        print(f"code-search is not enabled for this repo.\n"
              f"Run: code-search enable", file=sys.stderr)
        return 1
    try:
        resp = client.search(root, " ".join(args.query),
                             n_results=args.top, all_files=args.all,
                             use_bm25=args.bm25,
                             session_id=_session_id_hint())
    except client.DaemonUnavailable as e:
        print(f"search daemon unavailable: {e}\n"
              f"Run: code-search setup   (then retry)", file=sys.stderr)
        return 1
    if not resp.get("ok"):
        status = resp.get("status")
        if status == "warming":
            print("index still warming up — try again shortly", file=sys.stderr)
        elif status == "empty":
            print("index is empty — no indexable files in this repo", file=sys.stderr)
        elif status == "timeout":
            print("timed out waiting for the index to warm up — try again shortly",
                  file=sys.stderr)
        elif status == "index_error":
            print(f"index build failed: {resp.get('error', '')} — run "
                  f"'code-search reindex' to retry", file=sys.stderr)
        else:
            print(resp.get("error", "search failed"), file=sys.stderr)
        return 1
    if resp.get("warning"):
        # results are usable but the last index update failed — don't let that
        # pass silently (the reindex that failed already printed "queued").
        print(resp["warning"], file=sys.stderr)
    if not resp["results"]:
        print("No results found.")
        return 2
    format_results(resp["results"])
    return 0


def cmd_enable(args) -> int:
    root = _root()
    if root is None:
        print("not a git repository — run from inside the repo you want "
              "to enable", file=sys.stderr)
        return 1
    if not args.dry_run and not _ensure_setup():
        print("setup failed; not enabling", file=sys.stderr)
        return 1
    try:
        report = migrate.migrate(root, dry_run=args.dry_run)
    except Exception as e:
        print(f"migration of the old per-repo install failed: "
              f"{type(e).__name__}: {e}\n"
              f"  resolve it manually, then re-run 'code-search enable'",
              file=sys.stderr)
        return 1
    if report["evidence"]:
        print("Old per-repo install detected:")
        for k in ("trashed", "deleted", "skipped_tracked", "gitignore_cleaned", "killed"):
            if report[k]:
                print(f"  {k}: {report[k]}")
        if report["skipped_tracked"]:
            print("  NOTE: tracked files were left in place — remove them "
                  "with git rm when ready.")
        print(f"  backup: {paths.trash_dir()}")
    if args.dry_run:
        print("(dry run — nothing changed)")
        return 0
    r = registry.enable(root, bm25=args.bm25)
    try:
        client.watch(root, os.getpid())     # spawns daemon, queues first index
        print(f"enabled: {r.main_path} (repo_id {r.repo_id}); "
              f"first index queued")
    except client.DaemonUnavailable as e:
        print(f"enabled, but daemon failed to start: {e}", file=sys.stderr)
    return 0


def cmd_disable(args) -> int:
    root = _root()
    if root is None:
        print("not a git repository", file=sys.stderr)
        return 1
    ids = registry.disable(root)
    res = client.unwatch_all(root, ids)
    if not args.purge:
        print(f"disabled ({len(ids)} worktree index(es) kept)")
        return 0
    # Purge only once the daemon confirms the index queue drained (ok), or when
    # no daemon is running (nothing can be writing). If the daemon is still
    # indexing, withhold — an rmtree racing the worker leaves a torn index.
    if res.get("ok") or res.get("error") == "daemon not running":
        for rid in ids:
            shutil.rmtree(paths.index_dir(rid), ignore_errors=True)
        print(f"disabled ({len(ids)} worktree index(es) purged)")
        return 0
    print(f"disabled ({len(ids)} worktree index(es) kept); index still "
          f"building — retry 'code-search disable --purge' shortly to purge",
          file=sys.stderr)
    return 1


def cmd_status(args) -> int:
    reg = registry.load()
    for fam_id, fam in reg["repos"].items():
        print(f"{fam['main_path']}  (family {fam_id}, "
              f"bm25={fam.get('bm25', False)})")
        for rid, wt in fam["worktrees"].items():
            dead = "" if Path(wt["path"]).exists() else "  [DEAD PATH]"
            print(f"  {rid}  {wt['path']}{dead}")
    try:
        st = client.status()
        print(f"daemon: up {st['uptime_s']}s, "
              f"watching {len(st['watched'])} repo(s)")
    except client.DaemonUnavailable:
        print("daemon: not running")
    return 0


def cmd_reindex(args) -> int:
    root = _root()
    if root is None:
        print("not a git repository", file=sys.stderr)
        return 1
    try:
        client.watch(root, os.getpid())
        resp = client.request({"cmd": "reindex", "repo": str(root)})
    except client.DaemonUnavailable as e:
        print(str(e), file=sys.stderr)
        return 1
    print("reindex queued" if resp.get("ok") else resp.get("error"))
    return 0 if resp.get("ok") else 1


def cmd_gc(args) -> int:
    reaped = registry.gc()
    for rid in reaped:
        shutil.rmtree(paths.index_dir(rid), ignore_errors=True)
    cutoff = time.time() - 30 * 86400
    for entry in paths.trash_dir().glob("*"):
        if entry.stat().st_mtime < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
    print(f"gc: reaped {len(reaped)} index(es)")
    return 0


def cmd_setup(args) -> int:
    return setup_venv.main()


# ---- doctor ---------------------------------------------------------------
DOCTOR_MODEL_WAIT = 90.0       # model already cached: a plain load
DOCTOR_DOWNLOAD_WAIT = 300.0   # first run: the load includes the download
DOCTOR_SEARCH_WAIT = 60.0      # bound on waiting for the index to warm

_VENV_PROBE = """
import importlib.metadata as m, json, sys
out = {"python": sys.version.split()[0], "packages": {}}
for name in sys.argv[1:]:
    try:
        out["packages"][name] = m.version(name)
    except m.PackageNotFoundError:
        out["packages"][name] = None
print(json.dumps(out))
"""


def _check(name, status, summary, detail=None) -> dict:
    return {"name": name, "status": status, "summary": summary,
            "detail": detail or {}}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _doctor_registry() -> dict:
    """registry.load() answers a corrupt file with "nothing enabled", which
    would turn every repo check below into a quiet skip."""
    p = paths.registry_path()
    detail = {"path": str(p)}
    if not p.exists():
        return _check("registry", "pass", "no repo enabled yet", detail)
    try:
        fams = json.loads(p.read_text())["repos"]
        worktrees = [wt["path"] for fam in fams.values()
                     for wt in fam["worktrees"].values()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        detail["error"] = f"{type(e).__name__}: {e}"
        return _check("registry", "fail", "registry.json is unreadable, so no "
                      "repo counts as enabled: move it aside and run "
                      "'code-search enable' in each repo again", detail)
    dead = [w for w in worktrees if not Path(w).exists()]
    detail.update(repos=len(fams), worktrees=worktrees, dead_paths=dead)
    summary = f"{len(fams)} repo(s), {len(worktrees)} worktree(s)"
    if dead:
        summary += f", {len(dead)} dead path(s): run 'code-search gc'"
    return _check("registry", "pass", summary, detail)


def _required_packages() -> list[str]:
    names = ["torch"]
    for line in setup_venv.REQUIREMENTS.read_text().splitlines():
        m = re.match(r"[A-Za-z0-9_.-]+", line.strip())
        if m:
            names.append(m.group(0))
    return names


def _doctor_venv() -> dict:
    py = paths.venv_python()
    detail = {"venv": str(paths.venv_dir()), "python_path": str(py)}
    if not py.exists():
        return _check("venv", "fail", "missing: run 'code-search setup'",
                      detail)
    try:
        r = subprocess.run([str(py), "-c", _VENV_PROBE, *_required_packages()],
                           capture_output=True, text=True, timeout=60)
        detail.update(json.loads(r.stdout))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return _check("venv", "fail", "venv python does not run: run "
                      "'code-search setup'",
                      dict(detail, error=f"{type(e).__name__}: {e}"))
    missing = sorted(k for k, v in detail["packages"].items() if v is None)
    if missing:
        return _check("venv", "fail", f"missing packages: {', '.join(missing)}"
                      ": run 'code-search setup'", detail)
    if not setup_venv.venv_ok():
        return _check("venv", "fail", "built for other requirements: run "
                      "'code-search setup'", detail)
    return _check("venv", "pass", f"python {detail['python']}, "
                  f"torch {detail['packages']['torch']}", detail)


def _log_tail(path: Path, lines: int = 40) -> list[str]:
    """Last lines of a log as a person would see them on a terminal: the
    final frame of each progress bar, no colour codes, no blank lines."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            raw = f.read().decode(errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.split("\n"):
        line = line.rstrip("\r").rsplit("\r", 1)[-1]
        line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).rstrip()
        if line:
            out.append(line)
    return out[-lines:]


def _doctor_daemon():
    """(check, status response or None). Starts the daemon if it is down."""
    log = paths.logs_dir() / "daemon.log"
    detail = {"socket": str(paths.socket_path()),
              "pid_file": str(paths.pid_path()), "log": str(log)}
    try:
        client.request({"cmd": "ping"}, timeout=3.0)
    except client.DaemonUnavailable as e:
        detail["ping_error"] = str(e)
        if not setup_venv._daemon_lock_free():
            try:
                detail["pid"] = int(paths.pid_path().read_text().strip())
            except (OSError, ValueError):
                detail["pid"] = None
            return _check("daemon", "fail", f"a daemon process (pid "
                          f"{detail['pid']}) holds the pid lock but does not "
                          f"answer on its socket: kill it, then rerun",
                          detail), None
        if not paths.venv_python().exists():
            return _check("daemon", "fail", "not running, and cannot start "
                          "without the venv: run 'code-search setup'",
                          detail), None
        if not client.ensure_daemon():
            detail["log_tail"] = _log_tail(log)
            return _check("daemon", "fail", f"failed to start: see {log}",
                          detail), None
    try:
        st = client.request({"cmd": "status"}, timeout=10.0)
    except client.DaemonUnavailable as e:
        return _check("daemon", "fail", f"stopped answering: {e}",
                      detail), None
    detail["status"] = st
    if "cached" not in st.get("model", {}):
        return _check("daemon", "fail", "running older code: stop it "
                      "(kill the pid in the pid file), then rerun",
                      detail), None
    return _check("daemon", "pass", f"pid {st['pid']}, up {st['uptime_s']}s",
                  detail), st


def _doctor_device(model: dict):
    """(check, the daemon's model status). The device is the one the
    daemon's model actually loaded on. Triggers the load and waits
    (bounded) when the model is not in memory yet."""
    name = "compute device"
    wait = DOCTOR_MODEL_WAIT if model.get("cached") else DOCTOR_DOWNLOAD_WAIT
    deadline = time.time() + wait
    try:
        client.request({"cmd": "load_model"}, timeout=10.0)
        while True:
            model = client.request({"cmd": "status"}, timeout=10.0)["model"]
            if model["state"] in ("ready", "error") \
                    or time.time() >= deadline:
                break
            time.sleep(1.0)
    except (client.DaemonUnavailable, KeyError) as e:
        return _check(name, "fail", f"daemon stopped answering: {e}"), model
    if model["state"] == "ready":
        dev = model.get("device") or "unknown"
        label = f"{dev} ({model['name']})" if model.get("name") else dev
        return _check(name, "pass", label, model), model
    if model["state"] == "error":
        # the full (often multi-line) error stays in detail
        first = (model["error"].strip().splitlines() or [""])[0]
        return _check(name, "fail", f"model failed to load: {first}",
                      model), model
    return _check(name, "fail", f"model still loading after {int(wait)}s: "
                  f"rerun doctor shortly", model), model


def _doctor_model_cache(model=None) -> dict:
    """Is the pinned snapshot complete, by the same test the loader uses.
    `model` is the daemon's own answer (its environment decides which cache
    it reads); without a daemon the CLI's environment is the best guess."""
    name = offline.DEFAULT_MODEL
    if model is not None:
        detail = {k: model.get(k) for k in
                  ("model", "revision", "hub_cache", "cached", "offline")}
        detail["checked_by"] = "daemon"
    else:
        detail = {"model": name, "revision": offline.MODEL_REVISIONS[name],
                  "hub_cache": str(offline.hub_cache_dir()),
                  "cached": offline.is_cached(), "checked_by": "cli"}
    rev = str(detail["revision"])[:12]
    if not detail["cached"]:
        return _check("model cache", "fail", f"pinned snapshot {rev} of "
                      f"{name} is missing or incomplete in "
                      f"{detail['hub_cache']} (the first model load "
                      f"downloads it; needs network once)", detail)
    return _check("model cache", "pass", f"{name} at {rev}, complete in "
                  f"{detail['hub_cache']}", detail)


def _doctor_watcher(root) -> dict:
    """Can the daemon watch this repo, and was a session already watching
    it. Adds this process as a watcher; cmd_doctor removes it again."""
    def watched():
        return client.request({"cmd": "status"}, timeout=10.0)["watched"]
    try:
        before = watched()
        resp = client.request({"cmd": "watch", "repo": str(root),
                               "session_pid": os.getpid()}, timeout=30.0)
        after = watched()
    except (client.DaemonUnavailable, KeyError) as e:
        return _check("watcher", "fail", f"daemon stopped answering: {e}")
    rid = resp.get("repo_id")
    w = after.get(rid)
    if not resp.get("ok") or w is None:
        return _check("watcher", "fail", f"daemon could not start a watch: "
                      f"{resp.get('error', 'no watch in status')}",
                      {"watch_response": resp})
    live = [p for p in before.get(rid, {}).get("sessions", [])
            if _pid_alive(p)]
    detail = dict(w, live_sessions_before=live)
    obs = w.get("observer", {})
    if not obs.get("alive"):
        return _check("watcher", "fail", "file observer thread is not running",
                      detail)
    if live:
        return _check("watcher", "pass", f"{obs.get('kind')} on {w['path']}, "
                      f"{len(live)} live session(s) watching", detail)
    return _check("watcher", "pass", f"{obs.get('kind')} works on "
                  f"{w['path']}; no session was watching it before doctor "
                  f"(normal outside a Claude Code session)", detail)


def _doctor_search(root) -> dict:
    name = "test search"
    t0 = time.time()
    try:
        resp = client.search(root, "doctor self test", n_results=1,
                             session_id="doctor", no_log=True,
                             warm_deadline=DOCTOR_SEARCH_WAIT)
    except client.DaemonUnavailable as e:
        return _check(name, "fail", f"daemon stopped answering: {e}")
    secs = round(time.time() - t0, 2)
    if resp.get("ok"):
        return _check(name, "pass", f"{len(resp['results'])} result(s) in "
                      f"{secs}s", {"seconds": secs,
                                   "warning": resp.get("warning")})
    status = resp.get("status")
    if status == "empty":
        return _check(name, "pass", "index is empty (no indexable files)",
                      {"seconds": secs})
    if status == "timeout":
        # not a broken component: a first index can take minutes
        return _check(name, "skip", f"index still building after "
                      f"{int(DOCTOR_SEARCH_WAIT)}s: rerun doctor when it is "
                      f"done", {"seconds": secs})
    first = (str(resp.get("error") or "").strip().splitlines() or [""])[0]
    return _check(name, "fail", first or f"search failed ({status})",
                  {"response": resp})


def cmd_doctor(args) -> int:
    """Pass or fail per component. Everything stays on this machine: the
    report goes to stdout and nowhere else. Side effects: starts the daemon
    if it is down and loads the model (the first load ever downloads it)."""
    checks = []

    def emit(c):
        checks.append(c)
        if not args.json:
            # one line per check as it finishes: the waits below are long
            print(f"{c['status'].upper():<4}  {c['name']:<15} {c['summary']}",
                  flush=True)
        return c

    emit(_doctor_registry())
    emit(_doctor_venv())
    daemon_check, st = _doctor_daemon()
    emit(daemon_check)
    root = _root()
    enabled = root is not None and registry.resolve(root).family_enabled
    model = None
    if st is None:
        emit(_check("compute device", "skip", "needs the daemon"))
    else:
        device_check, model = _doctor_device(st["model"])
        emit(device_check)
    model_ok = checks[-1]["status"] == "pass"
    # after the device check: a first model load is what fills the cache
    emit(_doctor_model_cache(model))
    if st is None or not enabled:
        why = "needs the daemon" if st is None else \
            "not inside an enabled repo (run it in a repo after " \
            "'code-search enable')"
        emit(_check("watcher", "skip", why))
        emit(_check("test search", "skip", why))
    else:
        try:
            emit(_doctor_watcher(root))
            emit(_doctor_search(root) if model_ok else
                 _check("test search", "skip", "needs the model"))
        finally:
            client.unwatch(root, os.getpid())   # drop the watch added above
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    if args.json:
        daemon_log = paths.logs_dir() / "daemon.log"
        print(json.dumps({
            "ok": not failed, "failed": failed, "checks": checks,
            "system": {"platform": platform.platform(),
                       "machine": platform.machine(),
                       "cli_python": sys.version.split()[0],
                       "home": str(paths.home()),
                       "plugin_root": str(client.PLUGIN_ROOT),
                       "repo": str(root) if root else None,
                       "repo_enabled": enabled,
                       "daemon_log": str(daemon_log),
                       "daemon_log_tail": _log_tail(daemon_log)},
        }, indent=2))
    else:
        print("All checks passed." if not failed else
              f"{len(failed)} check(s) failed. Details: code-search doctor "
              f"--json")
    return 1 if failed else 0


def cmd_insights(args) -> int:
    """Usage report from the local log. Read-only and local: it never starts
    the daemon and sends nothing anywhere. Any failure prints one fixed
    sentence: a traceback or an exception text could quote the log."""
    try:
        # imported here: no other subcommand pays for it or depends on it
        from engine import insights
        return insights.run(args)
    except KeyboardInterrupt:
        # read-only command: no traceback (it would show the install path)
        print(INSIGHTS_INTERRUPTED, file=sys.stderr)
        return 130
    except Exception:
        print(INSIGHTS_ERROR, file=sys.stderr)
        return 1


TUNE_INTERNAL_ERROR = "code-search tune: internal error, no result produced"
# The same sentence as tune's own: `tune.run` handles an interrupt itself
# once it runs (it knows whether the registry was written), so one that
# arrives here came before anything was changed.
TUNE_INTERRUPTED = "code-search tune: interrupted. Nothing changed."
INSIGHTS_INTERRUPTED = "code-search insights: interrupted."


def cmd_tune(args) -> int:
    """Replay tuning for the repo of the current directory. Proposes only,
    unless --apply or --reset is given. Same error path as `insights`."""
    try:
        # imported here, inside the try: a module that fails to load must
        # end in the same fixed sentence, and other commands never load it
        from engine import tune
        return tune.run(args)
    except KeyboardInterrupt:
        print(TUNE_INTERRUPTED, file=sys.stderr)
        return 130
    except Exception:
        print(TUNE_INTERNAL_ERROR, file=sys.stderr)
        return 1


# The same sentence as insights.INTERNAL_ERROR, for when the import fails.
INSIGHTS_ERROR = "code-search insights: internal error, no report produced"


def _int_between(low, high):
    def parse(text):
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(
                "must be between %d and %d" % (low, high))
        return value
    return parse


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="code-search")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("search")
    sp.add_argument("query", nargs="+")
    sp.add_argument("--top", type=int, default=5)
    sp.add_argument("--bm25", action="store_true")
    sp.add_argument("--all", action="store_true")

    ep = sub.add_parser("enable")
    ep.add_argument("--bm25", action="store_true")
    ep.add_argument("--dry-run", action="store_true")

    dp = sub.add_parser("disable")
    dp.add_argument("--purge", action="store_true")

    sub.add_parser("status")
    sub.add_parser("reindex")
    sub.add_parser("gc")
    sub.add_parser("setup")
    drp = sub.add_parser("doctor")
    drp.add_argument("--json", action="store_true")
    ip = sub.add_parser("insights")
    ip.add_argument("--repo", action="store_true")
    ip.add_argument("--days", type=_int_between(1, 3650), default=30)
    ip.add_argument("--json", action="store_true")
    ip.add_argument("--no-replay", action="store_true")
    ip.add_argument("--episodes", action="store_true")
    ip.add_argument("--limit", type=_int_between(1, 1000000), default=20)
    tp = sub.add_parser("tune")
    tg = tp.add_mutually_exclusive_group()
    tg.add_argument("--apply", action="store_true")
    tg.add_argument("--reset", action="store_true")
    tp.add_argument("--days", type=int, default=90)

    args = p.parse_args(argv)
    return {"search": cmd_search, "enable": cmd_enable,
            "disable": cmd_disable, "status": cmd_status,
            "reindex": cmd_reindex, "gc": cmd_gc,
            "setup": cmd_setup, "doctor": cmd_doctor,
            "insights": cmd_insights, "tune": cmd_tune}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
