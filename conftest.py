import sys
import os

# Ensure the project root is on sys.path so that `eval` resolves to eval/ (not tests/eval/)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import atexit
import shutil
import tempfile
import threading

import pytest

# Tests must never touch the real ~/.code-search. Each test that needs a home
# sets its own CODE_SEARCH_HOME; this throwaway one is what any code sees
# outside that (a late thread, a test that restored the environment early).
_FALLBACK_HOME = tempfile.mkdtemp(prefix="code-search-tests-")
os.environ["CODE_SEARCH_HOME"] = _FALLBACK_HOME
atexit.register(shutil.rmtree, _FALLBACK_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def _finish_usage_log_threads(monkeypatch):
    """An in-process Daemon writes each search record on its own thread, to
    the home that CODE_SEARCH_HOME names at that moment. Wait for those
    threads before monkeypatch restores the environment (this fixture is torn
    down first), or a late one would write into the next test's home, or
    into the real ~/.code-search."""
    yield
    for t in threading.enumerate():
        if t.name == "usage-log":
            t.join(30)
