# tests/engine/test_insights_contract.py
"""The default output contract of `code-search insights` (spec 4.4): no
query text, no paths, no repo names, no ids, no command or pattern text, in
the text report and in --json, on stdout and on stderr, also when the log is
corrupt, and with or without replay. Everything runs through the real CLI
entry point on a log written with usagelog.append."""
import json
import os
import re
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from engine import cli, client, insights, paths, registry, usagelog
from tests.engine.test_insights import Log
from tests.engine.test_repoident import make_repo

CANARY = "zqcanary"
SESSION = "zqcanarysession-0001"
HEAD = "5e55ed5e55ed5e55ed5e55ed5e55ed5e55ed5e55"
TARGET = "zqcanarydir/ZqCanaryFile.zqext"
CHUNKS = [(TARGET, 10, 40), ("zqcanarydir/other.py", 1, 30),
          ("zqcanarydir/third.yaml", 5, 25)]


@pytest.fixture
def home(monkeypatch):
    """A short private home (the fake daemon's socket lives in it) with one
    enabled repo whose directory name is a canary."""
    base = Path(tempfile.mkdtemp(prefix="cs-"))
    monkeypatch.setenv("CODE_SEARCH_HOME", str(base / "csh"))
    (base / "zqcanaryrepo").mkdir()
    repo = make_repo(base / "zqcanaryrepo")
    reg = registry.enable(repo)
    monkeypatch.chdir(repo)
    yield reg
    shutil.rmtree(base, ignore_errors=True)


def canary_log(reg):
    """Every content field of the schema holds a canary, and there is enough
    of everything for every finding to be printed."""
    log = Log(session=SESSION, repo=reg.repo_id, family=reg.family_id)
    log.session_start(0)
    n = 0

    def task(named=False):
        nonlocal n
        n += 1
        at = 1000 * n
        log.prompt(at, "zqcanaryprompt-%d" % n, named=named)
        return at

    def search(at, query, **kw):
        rec = log.search(at, query, CHUNKS, **kw)
        rec["index"]["head"] = HEAD
        return rec

    for i in range(24):                   # identifier queries: half miss
        at = task()
        search(at + 10, "zqcanaryquery parseConfig")
        if i % 2:
            log.edit(at + 500, "zqcanarydir/conf%d.yaml" % i, 3, 4)
        else:
            log.read(at + 12, TARGET, offset=20, limit=5)
    for i in range(24):                   # natural-language queries: hits
        at = task()
        search(at + 10, "where is the zqcanaryquery handled")
        log.read(at + 12, CHUNKS[2][0] if i < 8 else TARGET,
                 agent="zqcanaryagent")
    for i in range(6):                    # thrash, then an edit: under-use
        at = task()
        log.grep(at + 5, "zqcanarypattern%d" % i, path="zqcanarydir")
        log.tool(at + 6, "Glob", glob={"pattern": "zqcanarydir/**/*.zqext"})
        log.bash(at + 7, [("grep", "rg", "zqcanaryseg", ["zqcanarydir"]),
                          ("read", "cat", None, [TARGET])])
        log.edit(at + 20, TARGET, 12, 14)
    at = task(named=True)                 # over-use, prompt named the file
    search(at + 10, "zqcanaryquery again")
    at = task()                           # search unavailable
    log.attempt(at + 10, "zqcanaryquery lost", ok=False)
    at = task()                           # unclear: results never opened
    search(at + 10, "zqcanaryquery unopened")
    at = task()                           # no_results, empty
    search(at + 10, "zqcanaryquery nothing")["candidates"] = []
    log.events[-2].update(status="no_results", result_count=0)
    log.record(at + 30, "zqcanaryquery unattributed", CHUNKS,
               session="zqcanaryothersession")
    log.session_end(at + 100)
    return log


def write(log):
    for ev in log.events:
        assert usagelog.append(ev)


def run(capsys, *argv):
    rc = cli.main(["insights", *argv])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def assert_content_free(reg, out, err):
    for text in (out.lower(), err.lower()):
        for needle in (CANARY, "zq", reg.repo_id, reg.family_id, SESSION,
                       HEAD, str(paths.home()).lower(), "parseconfig"):
            assert needle not in text, needle


def assert_vocabulary(text):
    stripped = re.sub(r"[0-9a-f]{7,40}", " ", text)
    stripped = re.sub(r"[0-9]", "", stripped)
    words = {w for w in re.split(r"[^A-Za-z]+", stripped) if w}
    assert words <= insights.ALLOWED_WORDS, sorted(
        words - insights.ALLOWED_WORDS)


def assert_json_is_closed(node):
    """Numbers, booleans, null, or strings the contract allows."""
    if isinstance(node, dict):
        for k, v in node.items():
            assert_json_is_closed(k)
            assert_json_is_closed(v)
    elif isinstance(node, list):
        for v in node:
            assert_json_is_closed(v)
    elif isinstance(node, str):
        assert node != "other", "a report string fell out of the vocabulary"
        assert node in insights._VOCAB or node in insights._KEYS \
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}|[0-9a-f]{7,40}"
                            r"|\d+(\.\d+){0,3}", node), node
    else:
        assert node is None or isinstance(node, (bool, int, float)), node


class FakeDaemon:
    """Answers ping and replay on the home's socket, like the daemon would,
    with canary paths in the candidates."""

    def __init__(self, hit=TARGET):
        self.requests = []
        self.hit = hit
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        paths.ensure_home()
        self.srv.bind(str(paths.socket_path()))
        self.srv.listen(16)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf)
                self.requests.append(req)
                if req["cmd"] == "ping":
                    resp = {"ok": True, "pid": os.getpid()}
                elif req["cmd"] == "replay":
                    resp = {"ok": True, "candidates": [
                        {"rank": 1, "path": self.hit, "start_line": 1,
                         "end_line": 9, "returned": True,
                         "file_type": "prod", "lang": "zqcanarylang"},
                        {"rank": 2, "path": req["query"], "start_line": 1,
                         "end_line": 9, "returned": True,
                         "file_type": "zqcanarytype", "lang": "python"}]}
                else:
                    resp = {"ok": False, "error": "zqcanary unexpected"}
                conn.sendall(json.dumps(resp).encode() + b"\n")

    def close(self):
        self.srv.close()
        os.unlink(paths.socket_path())


@pytest.fixture
def fake_daemon(home):
    d = FakeDaemon()
    yield d
    d.close()


# ---- the canary test -----------------------------------------------------------
def test_canary_text_and_json_without_replay(home, capsys, monkeypatch):
    monkeypatch.setattr(client, "ensure_daemon", lambda: pytest.fail(
        "insights must never start the daemon"))
    write(canary_log(home))
    raw = paths.usage_log_path().read_text()
    for needle in ("zqcanaryquery", TARGET, "zqcanarypattern", "zqcanaryseg",
                   home.repo_id, home.family_id, SESSION, "zqcanaryprompt",
                   HEAD, "zqcanaryagent"):
        assert needle in raw, needle       # the canaries really are in the log

    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert_content_free(home, out, err)
    assert_vocabulary(out)
    # the report is the full one: health, findings, capture check
    assert "code-search insights: 2026-12-01 to 2026-12-02, 1 sessions, " \
           "52 searches, 58 episodes" in out
    assert "Working as expected: 3 of 3 measures in range" in out
    assert "Identifier queries: 50% miss rate (n=24)" in out
    assert "Misses concentrate in: prod (100%), yaml (100%)" in out
    assert "Top result ignored, rank 3 or lower opened instead" in out
    assert "Under-use: not evaluated (replay unavailable)" in out
    assert "Likely over-use: " in out
    assert "Calls to first edit: median " in out
    assert "replay: unavailable (daemon not running)" in out
    assert "1 episodes with search unavailable, 0 unreadable lines" in out

    rc, out, err = run(capsys, "--json")
    assert rc == 0 and err == ""
    assert_content_free(home, out, err)
    report = json.loads(out)
    assert_json_is_closed(report)
    assert set(report) == {"window", "counts", "health", "findings",
                           "capture_check", "replay", "versions"}
    assert report["counts"]["searches"] == 52
    assert report["counts"]["searches_attributed"] == 51
    assert report["counts"]["labels"]["unclear"] == 8
    assert {f["id"] for f in report["findings"]} == {
        "miss_by_style", "miss_concentration", "top_ignored", "under_use",
        "over_use", "outcome", "requeried"}
    assert report["versions"]["build_commits"] == ["001d0eb"]
    assert report["versions"]["protocols"] == ["0123abcd"]
    assert not paths.socket_path().exists() and not paths.pid_path().exists()

    rc, out, err = run(capsys, "--no-replay")
    assert rc == 0 and "replay: off (--no-replay)" in out
    assert_content_free(home, out, err)
    assert_vocabulary(out)


def test_canary_text_and_json_when_replay_returned_results(
        home, fake_daemon, capsys):
    write(canary_log(home))
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert_content_free(home, out, err)
    assert_vocabulary(out)
    replays = [r for r in fake_daemon.requests if r["cmd"] == "replay"]
    assert replays, "replay was never asked"
    assert all(r["repo"] == home.main_path and r["n_results"] == 5
               and r["all_files"] is False for r in replays)
    # thrash patterns are replayed with default settings, misses with BM25
    assert {r["use_bm25"] for r in replays} == {False, True}
    assert "Under-use: 11% of episodes (n=57)." in out
    assert "  replay with BM25 on: 0 of 12 missed targets returned" in out
    assert "replay: %d of %d queries replayed" % (len(replays),
                                                  len(replays)) in out

    rc, out, err = run(capsys, "--json")
    assert rc == 0 and err == ""
    assert_content_free(home, out, err)
    report = json.loads(out)
    assert_json_is_closed(report)
    assert report["replay"]["available"] is True
    assert report["counts"]["labels"]["under_use"] == 6

    before = len(fake_daemon.requests)
    rc, out, err = run(capsys, "--no-replay")
    assert rc == 0 and len(fake_daemon.requests) == before
    assert "Under-use: not evaluated (replay unavailable)" in out


def test_replay_is_unavailable_for_a_repo_that_left_the_registry(
        home, fake_daemon, capsys):
    log = canary_log(home)
    for ev in log.events:
        ev["repo_id"] = "f" * 16           # a worktree that is gone
    write(log)
    rc, out, err = run(capsys)
    assert rc == 0
    assert [r["cmd"] for r in fake_daemon.requests] == ["ping"]
    assert "Under-use: not evaluated (replay unavailable)" in out
    assert_content_free(home, out, err)


# ---- the corrupted-log canary test ------------------------------------------------
def corrupt(reg):
    good = [json.dumps(ev) for ev in canary_log(reg).events]
    lines = list(good)
    bad = [
        good[3][:len(good[3]) // 2],                       # cut mid-JSON
        good[5][:-1],
        '{"v": 2, "type": "search", "ts": "zqcanaryts", "query": ',
        '"zqcanaryquery as a bare string"',
        '["zqcanaryquery", "in", "a", "list"]',
        "17",
        "null",
        "\x00\x01 zqcanarybinary \udcff\udcfe",          # not UTF-8 on disk
        json.dumps({"v": 2, "type": "search", "ts": 5, "query": "zqcanary"}),
        json.dumps({"v": 2, "type": "zqcanarytype",
                    "ts": "2026-12-01T10:00:00.000Z"}),
    ]
    stamp = "2026-12-01T10:00:%02d.000Z"
    wrong_types = [
        {"type": "search", "session_id": ["zqcanary"], "status": "ok",
         "query": {"zqcanary": 1}, "settings": "zqcanarysettings",
         "candidates": "zqcanarycandidates", "build": "zqcanarybuild",
         "index": ["zqcanary"]},
        {"type": "search", "session_id": SESSION, "status": "ok",
         "query": "zqcanaryquery", "settings": {"n_results": "zqcanary"},
         "build": {"version": "zqcanaryversion", "commit": "zqcanarycommit"},
         "candidates": [{"rank": "zqcanary", "path": 9}, "zqcanary",
                        {"rank": 1, "path": TARGET, "returned": True,
                         "start_line": "zqcanary", "end_line": [1]}]},
        {"type": "tool", "session_id": SESSION, "tool": "Bash",
         "bash": "zqcanarybash", "prompt_id": {"zq": 1}},
        {"type": "tool", "session_id": SESSION, "tool": "Bash",
         "bash": {"kind": "search", "segments": [
             "zqcanary", {"type": "search", "pattern": ["zqcanary"]},
             {"type": 3}]}, "duration_ms": "zqcanary"},
        {"type": "tool", "session_id": SESSION, "tool": "Read",
         "path": ["zqcanary"], "read": "zqcanary", "ok": "zqcanary"},
        {"type": "tool", "session_id": SESSION, "tool": "Edit", "ok": True,
         "path": TARGET, "edit": {"start_line": "zqcanary",
                                  "end_line": {"zq": 1}, "created": "yes"}},
        {"type": "tool", "session_id": SESSION, "tool": "zqcanarytool",
         "ok": True, "agent_id": 7, "grep": [1], "glob": "zqcanary"},
        {"type": "tool", "session_id": SESSION, "tool": {"zq": 1}},
        {"type": "prompt", "session_id": SESSION, "prompt_id": ["zqcanary"],
         "synthetic": "zqcanary", "named_file": "zqcanary"},
        {"type": "session_start", "session_id": SESSION,
         "protocol_version": "zqcanaryprotocol",
         "build": {"version": ["zqcanary"], "commit": "zqcanary"}},
        {"type": "session_start", "session_id": SESSION,
         "protocol_version": {"zq": 1}, "build": ["zqcanary"]},
        {"type": "session_end", "session_id": {"zqcanary": 1}},
    ]
    for i, ev in enumerate(wrong_types):
        bad.append(json.dumps(dict(ev, v=2, ts=stamp % i,
                                   repo_id=reg.repo_id,
                                   family_id=reg.family_id)))
    # spread the bad lines through the good ones
    for i, line in enumerate(bad):
        lines.insert((i * 37) % len(lines), line)
    return lines, len(bad)


@pytest.mark.parametrize("argv", [[], ["--json"], ["--no-replay"],
                                  ["--days", "3650"], ["--repo"]])
def test_corrupted_log_canary(home, capsys, argv):
    lines, n_bad = corrupt(home)
    paths.ensure_home()
    paths.usage_log_path().write_bytes(
        "\n".join(lines).encode("utf-8", "surrogateescape") + b"\n")
    rc, out, err = run(capsys, *argv)
    assert rc in (0, 1)
    assert_content_free(home, out, err)
    # these corruptions are all survivable: the report is still produced
    assert rc == 0 and err == ""
    if "--json" in argv:
        report = json.loads(out)
        assert_json_is_closed(report)
        # 9 lines usagelog cannot read, plus 3 events with nothing usable
        assert report["counts"]["skipped_lines"] == 12
        assert report["versions"]["build_version"] == "2.0.0"
        assert report["versions"]["build_commits"] == ["001d0eb"]
        assert report["versions"]["protocols"] == ["0123abcd"]
    else:
        assert_vocabulary(out)
        # (--repo drops the one that has no family id before it is counted)
        assert ("11" if "--repo" in argv else "12") + " unreadable lines" \
            in out


def test_corrupted_log_with_replay_results(home, fake_daemon, capsys):
    lines, _ = corrupt(home)
    paths.usage_log_path().write_bytes(
        "\n".join(lines).encode("utf-8", "surrogateescape") + b"\n")
    for argv in ([], ["--json"]):
        rc, out, err = run(capsys, *argv)
        assert rc == 0 and err == ""
        assert_content_free(home, out, err)
    assert any(r["cmd"] == "replay" for r in fake_daemon.requests)


def test_hostile_replay_answers_stay_out_of_the_report(home, capsys):
    """Whatever the daemon answers, nothing of it reaches the report."""
    write(canary_log(home))
    for answer in ("zqcanary", ["zqcanary", 7, None],
                   [{"path": ["zqcanary"], "returned": "zqcanary"}],
                   {"zqcanary": 1}, 7):
        rep = insights.build_report(
            usagelog.read_events()[0], insights.load_ranges(),
            lambda *a, answer=answer: answer)
        for text in (insights.render_text(rep), insights.render_json(rep)):
            assert_content_free(home, text, "")


# ---- the error path ----------------------------------------------------------------
@pytest.mark.parametrize("argv", [[], ["--json"], ["--episodes"]])
def test_any_exception_prints_one_fixed_sentence(home, capsys, monkeypatch,
                                                 argv):
    write(canary_log(home))

    def boom(*args, **kwargs):
        raise RuntimeError("zqcanaryquery %s" % TARGET)
    monkeypatch.setattr(insights, "build_report", boom)
    monkeypatch.setattr(insights, "build_episodes", boom)
    rc, out, err = run(capsys, *argv)
    assert rc == 1 and out == ""
    assert err == "code-search insights: internal error, no report produced\n"


def test_unreadable_ranges_file_is_the_fixed_sentence(home, capsys,
                                                      monkeypatch):
    write(canary_log(home))
    monkeypatch.setattr(insights, "load_ranges",
                        lambda: json.loads("{zqcanary"))
    rc, out, err = run(capsys)
    assert (rc, out) == (1, "")
    assert err == "code-search insights: internal error, no report produced\n"


# ---- scope and options ----------------------------------------------------------------
def test_empty_log_reports_no_data(home, capsys):
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert out.startswith("code-search insights: no usage recorded yet\n")
    assert "Not enough data yet: 0 searches logged, 50 needed" in out
    assert "Capture check: no usage recorded yet" in out
    assert_vocabulary(out)
    rc, out, err = run(capsys, "--json")
    assert json.loads(out)["capture_check"] == {"status": "no data"}


def test_repo_flag_limits_the_report_to_the_family_of_the_cwd(home, capsys):
    mine = Log(repo=home.repo_id, family=home.family_id)
    mine.prompt(0, "A")
    mine.read(5, "a.py")
    other = Log(session="sess-2", repo="c" * 16, family="d" * 16)
    other.prompt(0, "A")
    other.read(5, "a.py")
    other.read(6, "a.py")
    write(mine)
    write(other)
    rc, out, _ = run(capsys, "--json")
    assert json.loads(out)["counts"]["tool_events"] == 3
    rc, out, _ = run(capsys, "--json", "--repo")
    report = json.loads(out)
    assert report["counts"]["tool_events"] == 1
    assert report["counts"]["sessions"] == 1


def test_days_flag_filters_what_is_read(home, capsys):
    write(canary_log(home))             # dated 2026-12-01
    old = Log(session="sess-old", repo=home.repo_id, family=home.family_id)
    old.start = old.start.replace(year=2020)
    old.prompt(0, "A")
    old.read(5, "a.py")
    write(old)
    rc, out, _ = run(capsys, "--json", "--days", "3650")
    assert json.loads(out)["window"] == {"first": "2020-12-01",
                                         "last": "2026-12-02",
                                         "days": 3650}
    rc, out, _ = run(capsys, "--json", "--days", "0")
    report = json.loads(out)
    assert report["window"] == {"first": None, "last": None, "days": 0}
    assert report["capture_check"] == {"status": "no data"}


def test_allowed_words_come_only_from_templates_and_vocabularies():
    assert "zqcanary" not in insights.ALLOWED_WORDS
    for word in ("hit", "rate", "yaml", "identifier", "provisional",
                 "unclear", "replay", "BM"):
        assert word in insights.ALLOWED_WORDS
    for word in ("query", "path", "repo", "pattern", "id"):
        assert word not in insights.ALLOWED_WORDS
