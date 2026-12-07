# engine/setup_venv.py
"""Bootstrap the central venv. Stdlib only; runs under any python3."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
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


# WSL2 exposes the host GPU (of any vendor) through /dev/dxg. When it is an
# AMD GPU, only the ROCm build of torch can use it, and a working system
# ROCm (rocminfo listing a GPU) is how setup tells. Everywhere else the
# stock build is right: MPS on macOS, CUDA or CPU on Linux. The pin is the build verified with the pinned transformers
# and sentence-transformers; raise it only after a real index and search.
ROCM_TORCH = "torch==2.11.0+rocm7.2"
ROCM_INDEX = "https://download.pytorch.org/whl/rocm7.2"


def _rocm_usable() -> bool:
    """True if the system ROCm install sees a GPU. setup never installs
    ROCm itself (that needs sudo); see "GPU acceleration" in the README."""
    try:
        r = subprocess.run(
            ["rocminfo"], capture_output=True, text=True, errors="replace",
            timeout=30,
            env={**os.environ, "HSA_ENABLE_DXG_DETECTION": "1"})
    except (OSError, subprocess.SubprocessError):
        return False
    # A GPU agent's device line, for example "  Name:    gfx1100".
    return r.returncode == 0 and bool(
        re.search(r"^\s*Name:\s+gfx\d", r.stdout, re.MULTILINE))


def _torch_build() -> str:
    """Torch build this machine should get: "rocm" or "stock"."""
    if os.path.exists("/dev/dxg") and _rocm_usable():
        return "rocm"
    return "stock"


def _marker(build: str) -> str:
    # A stock venv keeps the bare requirements hash, so venvs built before
    # the torch build was recorded stay valid.
    if build == "rocm":
        return f"{_req_hash()} {ROCM_TORCH}"
    return _req_hash()


def _read_marker():
    try:
        return paths.venv_ok_path().read_text().strip()
    except OSError:
        return None


def venv_ok() -> bool:
    # The marker alone is not enough: if the venv dir is deleted (to reclaim
    # the multi-GB torch install) or its interpreter is broken by an OS python
    # upgrade, a stale venv.ok would make setup report "already up to date"
    # while the daemon can't start — an unrecoverable loop. Require both.
    if not paths.venv_python().exists():
        return False
    # Either torch build is a working venv. This runs on every enable and
    # session start, so it must not probe the GPU, and a machine that gains
    # ROCm must not get a surprise multi-GB rebuild here: only an explicit
    # 'code-search setup' (main) switches builds.
    return _read_marker() in (_marker("stock"), _marker("rocm"))


def main() -> int:
    paths.ensure_home()
    with open(paths.home() / "setup.lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        build = _torch_build()
        # A stock venv on a machine that can now use ROCm is rebuilt. A ROCm
        # venv is never swapped back: it also runs on CPU, so a failed probe
        # must not cost a multi-GB download, nor silently drop the user to
        # CPU when a rebuild for new requirements meets a failed probe.
        if "rocm" in (_read_marker() or ""):
            build = "rocm"
        if venv_ok() and _read_marker() == _marker(build):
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
        stale = vdir.is_symlink() or vdir.exists()
        if stale:
            # Not ok, so it is half-built, built by an interpreter pip cannot
            # use, or built for older requirements. Installing over it leaves
            # stale packages behind (an orphaned `kernels` from a newer
            # transformers broke model load), so always rebuild from scratch.
            if not _stop_daemon():
                print("The code-search daemon is still busy (indexing?) and "
                      "uses the venv that must be rebuilt. Re-run "
                      "'code-search setup' when it is idle.", file=sys.stderr)
                return 1
        # The marker lives outside the venv. A stock marker is still valid
        # during a rebuild to ROCm: left in place it would vouch for a
        # half-built venv, or for a broken one if the rebuild fails.
        paths.venv_ok_path().unlink(missing_ok=True)
        if stale:
            print(f"Removing stale venv at {vdir} ...")
            if vdir.is_symlink():
                vdir.unlink()       # never follow a link into someone's venv
            else:
                shutil.rmtree(vdir)
        print(f"Creating venv at {vdir} with {py} ...")
        subprocess.run([py, "-m", "venv", str(vdir)], check=True)
        print("Installing dependencies (this downloads torch — several GB "
              "on first run) ...")
        pip = str(vdir / "bin" / "pip")
        rc = 0
        if build == "rocm":
            # Before the requirements, so pip keeps this torch instead of
            # resolving sentence-transformers' torch to the stock build.
            print(f"Installing the ROCm torch build ({ROCM_TORCH}) ...")
            rc = subprocess.run([pip, "install", ROCM_TORCH,
                                 "--index-url", ROCM_INDEX]).returncode
        elif os.path.exists("/dev/dxg"):
            print("Installing the default torch build. If this machine has "
                  "an AMD GPU, GPU acceleration needs ROCm: see \"GPU "
                  "acceleration\" in the README.")
        if rc == 0:
            rc = subprocess.run([pip, "install", "-r",
                                 str(REQUIREMENTS)]).returncode
        if rc != 0:
            print("pip install failed — venv left without venv.ok marker",
                  file=sys.stderr)
            return rc
        paths.venv_ok_path().write_text(_marker(build))
        print("Setup complete.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
