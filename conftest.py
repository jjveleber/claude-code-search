import sys
import os

# Ensure the project root is on sys.path so that `eval` resolves to eval/ (not tests/eval/)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import threading

import pytest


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
