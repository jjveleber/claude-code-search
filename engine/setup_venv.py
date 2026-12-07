# engine/setup_venv.py
"""Bootstrap the central venv. Stdlib only; runs under any python3."""
import fcntl
import hashlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from engine import paths

REQUIREMENTS = Path(__file__).with_name("requirements.txt")


# tree-sitter-languages publishes no wheels past 3.12, so a newer default
# python3 (Homebrew, rolling distros) cannot install it. The pinned
# transformers and sentence-transformers need 3.10 or newer.
MIN_PY, MAX_PY = (3, 10), (3, 12)


def _supported(version) -> bool:
    return version is not None and MIN_PY <= tuple(version) <= MAX_PY


def _py_version(exe):
    """(major, minor) of an interpreter, or None if it cannot run."""
    try:
        out = subprocess.run(
            [str(exe), "-c",
             "import sys; print('%d %d' % sys.version_info[:2])"],
            capture_output=True, text=True, timeout=30).stdout.split()
        return int(out[0]), int(out[1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _pick_python():
    """Interpreter to build the venv with: the running one if supported,
    else the newest supported python3.X on PATH, else None."""
    if _supported(sys.version_info[:2]):
        return sys.executable
    for minor in range(MAX_PY[1], MIN_PY[1] - 1, -1):
        exe = shutil.which(f"python3.{minor}")
        if exe and _supported(_py_version(exe)):
            return exe
    return None


DAEMON_STOP_WAIT = 20.0


def _daemon_lock_free() -> bool:
    try:
        with open(paths.pid_path()) as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _stop_daemon() -> bool:
    """Stop a daemon running out of the venv about to be replaced. It would
    otherwise import from a half-deleted venv and keep serving the old
    packages after the rebuild. The next client call starts a fresh one."""
    from engine import client
    try:
        client.request({"cmd": "shutdown"}, timeout=5.0)
    except client.DaemonUnavailable:
        pass
    deadline = time.time() + DAEMON_STOP_WAIT
    while not _daemon_lock_free():
        if time.time() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _req_hash() -> str:
    return hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()


def venv_ok() -> bool:
    # The marker alone is not enough: if the venv dir is deleted (to reclaim
    # the multi-GB torch install) or its interpreter is broken by an OS python
    # upgrade, a stale venv.ok would make setup report "already up to date"
    # while the daemon can't start — an unrecoverable loop. Require both.
    if not paths.venv_python().exists():
        return False
    try:
        return paths.venv_ok_path().read_text().strip() == _req_hash()
    except OSError:
        return False


def main() -> int:
    paths.ensure_home()
    with open(paths.home() / "setup.lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        if venv_ok():
            print("venv already up to date")
            return 0
        vdir = paths.venv_dir()
        # Find the interpreter before removing anything: with none available
        # the user keeps whatever venv they have.
        py = _pick_python()
        if py is None:
            print("No supported Python found. code-search needs Python "
                  f"{MIN_PY[0]}.{MIN_PY[1]} to {MAX_PY[0]}.{MAX_PY[1]} "
                  "(for example python3.12) on PATH.", file=sys.stderr)
            return 1
        if vdir.is_symlink() or vdir.exists():
            # Not ok, so it is half-built, built by an interpreter pip cannot
            # use, or built for older requirements. Installing over it leaves
            # stale packages behind (an orphaned `kernels` from a newer
            # transformers broke model load), so always rebuild from scratch.
            if not _stop_daemon():
                print("The code-search daemon is still busy (indexing?) and "
                      "uses the venv that must be rebuilt. Re-run "
                      "'code-search setup' when it is idle.", file=sys.stderr)
                return 1
            print(f"Removing stale venv at {vdir} ...")
            if vdir.is_symlink():
                vdir.unlink()       # never follow a link into someone's venv
            else:
                shutil.rmtree(vdir)
        print(f"Creating venv at {vdir} with {py} ...")
        subprocess.run([py, "-m", "venv", str(vdir)], check=True)
        print("Installing dependencies (this downloads torch — several GB "
              "on first run) ...")
        r = subprocess.run([str(vdir / "bin" / "pip"), "install", "-r",
                            str(REQUIREMENTS)])
        if r.returncode != 0:
            print("pip install failed — venv left without venv.ok marker",
                  file=sys.stderr)
            return r.returncode
        paths.venv_ok_path().write_text(_req_hash())
        print("Setup complete.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
