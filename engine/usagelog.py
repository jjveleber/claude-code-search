"""Usage log: one JSONL file shared by the capture hooks and the daemon.
Stdlib only: imported by hooks without the venv."""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import paths

SCHEMA_VERSION = 2
ROTATE_BYTES = 10 * 1024 * 1024
KEEP = 9                       # rotated files kept next to the live one
NONBLOCK_WAIT_S = 0.2          # block=False gives up after this long
NONBLOCK_RETRY_S = 0.01

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# a query term that is a path outside the repo: absolute, home, or upward
_OUTSIDE_TERM_RE = re.compile(r"(?<!\S)(?:/|~|\.\.)\S*")


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ts() -> str:
    """UTC ISO 8601 with milliseconds, e.g. 2026-12-06T18:00:00.123Z."""
    return _iso(datetime.now(timezone.utc))


def capture_enabled() -> bool:
    """False only when config.json says {"capture": false}. A config file
    that exists but cannot be read as a JSON object also disables capture:
    when in doubt, store less."""
    try:
        text = paths.config_path().read_text()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        cfg = json.loads(text)
    except ValueError:
        return False
    if not isinstance(cfg, dict):
        return False
    return cfg.get("capture", True) is not False


def secure_dirs() -> None:
    """Create the home, logs/, state/ and state/sessions/ and make them 0700."""
    for d in (paths.home(), paths.logs_dir(), paths.state_dir(),
              paths.sessions_dir()):
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        except OSError:
            pass


def scrub_query(query: str) -> str:
    """A search query as it is stored: every whitespace-separated term that
    starts with "/", "~" or ".." is replaced by <abs>. The daemon applies it
    to `query` and the hooks to the search segment `pattern`, so the two
    still compare equal."""
    return _OUTSIDE_TERM_RE.sub("<abs>", query)


def git_out(root, *args, timeout=2):
    """Stdout of a short git call made for capture, or None on failure or
    timeout. Optional locks are off: without that, `git status` takes
    .git/index.lock to refresh the index, a `git add` running at the same
    moment fails, and a timeout kill can leave the lock file behind."""
    import subprocess    # not at module level: hooks import this per tool call
    try:
        r = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *args],
            capture_output=True, text=True, timeout=timeout,
            env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def build_info() -> dict:
    """Plugin version and short commit, for session_start and search events."""
    version = None
    try:
        manifest = json.loads(
            (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text())
        if isinstance(manifest.get("version"), str):
            version = manifest["version"]
    except (OSError, ValueError, AttributeError):
        pass
    commit = git_out(PLUGIN_ROOT, "rev-parse", "--short", "HEAD") or None
    return {"version": version, "commit": commit}


def _rotated(log: Path, n: int) -> Path:
    return log.with_name(f"{log.name}.{n}")


def _open_lock() -> int:
    lock = paths.usage_lock_path()
    try:
        return os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:
        lock.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(lock.parent, 0o700)
        return os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)


def _rotate(log: Path) -> None:
    try:
        if os.stat(log).st_size <= ROTATE_BYTES:
            return
    except FileNotFoundError:
        return
    try:
        os.unlink(_rotated(log, KEEP))
    except FileNotFoundError:
        pass
    for n in range(KEEP - 1, 0, -1):
        try:
            os.rename(_rotated(log, n), _rotated(log, n + 1))
            os.chmod(_rotated(log, n + 1), 0o600)
        except FileNotFoundError:
            pass
    os.rename(log, _rotated(log, 1))
    os.chmod(_rotated(log, 1), 0o600)


def append(event: dict, block: bool = True) -> bool:
    """Append one event as one line. Returns True when the line was written.
    Never raises. block=False (the daemon) gives up after NONBLOCK_WAIT_S
    when another writer holds the lock, and the event is dropped."""
    lock_fd = None
    try:
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                + "\n").encode("utf-8", "replace")
        lock_fd = _open_lock()
        if block:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + NONBLOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(NONBLOCK_RETRY_S)
        log = paths.usage_log_path()
        _rotate(log)
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)   # installs from before v2 have 0644 files
            size = os.fstat(fd).st_size
            written = 0
            try:
                written = os.write(fd, line)
            finally:
                if written != len(line):
                    # full disk, say: never leave part of a line behind, the
                    # next append would continue on it and spoil two records
                    os.ftruncate(fd, size)
            return written == len(line)
        finally:
            os.close(fd)
    except Exception:
        return False
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)   # closing the descriptor releases the lock
            except OSError:
                pass


class LogUnreadable(OSError):
    """A usage log file exists and cannot be opened."""


MAX_READ_DAYS = 36500   # more would take the cutoff date before year 1


def read_events(days=None):
    """Return (events, skipped): every schema v2 event, oldest first, and the
    number of lines that did not parse or are not v2. `days` keeps only the
    events of the last N days. Reading creates nothing: no directory, no
    lock file. Raises LogUnreadable for a log file that is there and cannot
    be opened, which is not the same as no log."""
    log = paths.usage_log_path()
    files = []
    lock_fd = None
    try:
        # Hold the lock only while opening: a rotation renames files, and the
        # open descriptors keep following the renamed files afterwards. No
        # lock file means no writer has run yet: nothing to wait for.
        try:
            lock_fd = os.open(paths.usage_lock_path(), os.O_RDONLY)
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
        except OSError:
            pass
        for p in [_rotated(log, n) for n in range(KEEP, 0, -1)] + [log]:
            try:
                files.append(open(p, "rb"))
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                for f in files:
                    f.close()
                raise LogUnreadable("usage log")
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    cutoff = None
    if days is not None:
        days = max(0, min(days, MAX_READ_DAYS))
        cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    events = []
    skipped = 0
    for f in files:
        with f:
            for raw in f:
                try:
                    ev = json.loads(raw)
                except (ValueError, RecursionError):
                    skipped += 1
                    continue
                if not isinstance(ev, dict) or ev.get("v") != SCHEMA_VERSION \
                        or not isinstance(ev.get("ts"), str):
                    skipped += 1
                    continue
                if cutoff is not None and ev["ts"] < cutoff:
                    continue
                events.append(ev)
    events.sort(key=lambda ev: ev["ts"])   # stable: async hooks can interleave
    return events, skipped
