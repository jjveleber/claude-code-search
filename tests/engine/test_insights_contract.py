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
from datetime import datetime, timedelta, timezone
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
# Three days back, so the log is inside the default 30-day window whenever
# the suite runs. The canary log spans about 16 hours from here.
START = (datetime.now(timezone.utc) - timedelta(days=3)).replace(
    hour=10, minute=0, second=0, microsecond=0)
FIRST_DAY = START.strftime("%Y-%m-%d")
LAST_DAY = (START + timedelta(days=1)).strftime("%Y-%m-%d")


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
    log = Log(session=SESSION, repo=reg.repo_id, family=reg.family_id,
              start=START)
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
    """Every whitespace-separated token of the text report is a number, a
    date, or made of words the templates and vocabularies hold. A commit, a
    protocol id and a version may stand only on the `versions:` line. So a
    path, a dotted name, a hex id or a word with a digit in it fails."""
    for line in text.splitlines():
        versions = line.startswith("versions:")
        for raw in line.split():
            tok = raw.strip("(),:;.")
            if not tok or tok in ("--", "BM25") or tok in insights._VOCAB:
                continue
            if re.fullmatch(r"(n=)?\d[\d,]*%?|\d{4}-\d{2}-\d{2}", tok):
                continue
            if versions and re.fullmatch(
                    r"[0-9a-f]{7,12}|\d+(\.\d+){1,3}", tok):
                continue
            assert re.fullmatch(r"[A-Za-z-]+", tok) and all(
                part in insights.ALLOWED_WORDS
                for part in tok.split("-") if part), (tok, line)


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
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}|[0-9a-f]{7,12}"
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
    assert "code-search insights: %s to %s, 1 sessions, 52 searches, " \
           "58 episodes" % (FIRST_DAY, LAST_DAY) in out
    assert "Window: the last 30 days, rolling. Dates are UTC." in out
    assert "Provisional ranges: 3 of 3 measures inside" in out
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
    assert "  replay with BM25 on: 0 of 12 missed targets are returned " \
           "only with BM25." in out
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
                    "ts": FIRST_DAY + "T10:00:00.000Z"}),
    ]
    stamp = FIRST_DAY + "T10:00:%02d.000Z"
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
    assert err == "code-search insights: internal error, no report " \
                  "produced\n" + (insights.LOCAL_ONLY + "\n"
                                  if "--episodes" in argv else "")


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
    assert "Not enough data yet: 0 scored searches, 50 needed" in out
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
    write(canary_log(home))             # three days old
    old = Log(session="sess-old", repo=home.repo_id, family=home.family_id,
              start=START - timedelta(days=2000))
    old.prompt(0, "A")
    old.read(5, "a.py")
    write(old)
    rc, out, _ = run(capsys, "--json", "--days", "3650")
    assert json.loads(out)["window"] == {
        "first": old.start.strftime("%Y-%m-%d"), "last": LAST_DAY,
        "days": 3650}
    rc, out, _ = run(capsys, "--json")
    assert json.loads(out)["window"] == {"first": FIRST_DAY,
                                         "last": LAST_DAY, "days": 30}
    rc, out, _ = run(capsys, "--json", "--days", "1")
    report = json.loads(out)
    assert report["window"] == {"first": None, "last": None, "days": 1}
    assert report["capture_check"] == {"status": "no data"}


def test_allowed_words_come_only_from_templates_and_vocabularies():
    assert "zqcanary" not in insights.ALLOWED_WORDS
    for word in ("hit", "rate", "yaml", "identifier", "provisional",
                 "unclear", "replay", "BM"):
        assert word in insights.ALLOWED_WORDS
    for word in ("query", "path", "pattern", "id", "file.py", "a/b"):
        assert word not in insights.ALLOWED_WORDS


def test_the_vocabulary_check_itself_fails_on_content():
    """The checker must be able to fail: paths, hex ids, words with digits
    and dotted names are not report vocabulary."""
    assert_vocabulary("hit rate 58% (n=24), top-result 2026-12-01 --")
    assert_vocabulary("versions: schema 2, tool 2.0.0, commit 001d0eb")
    for bad in ("search/config/file", "config.search", "file.py",
                "deadbeefcafe", "001d0eb", "abc123def", "rate7", "2.0.0",
                "~/session", "search_config", "data=file"):
        with pytest.raises(AssertionError):
            assert_vocabulary("hit rate " + bad + " ok")


# ---- review round -----------------------------------------------------------------
def test_a_worktree_that_is_gone_is_replayed_on_its_family(
        home, fake_daemon, capsys):
    log = canary_log(home)
    for ev in log.events:
        ev["repo_id"] = "f" * 16           # a worktree that is gone
    write(log)
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    replays = [r for r in fake_daemon.requests if r["cmd"] == "replay"]
    assert replays and all(r["repo"] == home.main_path for r in replays)
    assert "Under-use: 11% of episodes (n=57)." in out
    assert "Includes %d events from repos that are no longer in the " \
           "registry." % len(log.events) in out
    assert_content_free(home, out, err)
    assert_vocabulary(out)


def test_a_family_that_is_gone_is_left_out_and_said_so(
        home, fake_daemon, capsys):
    log = canary_log(home)
    for ev in log.events:
        ev["repo_id"], ev["family_id"] = "f" * 16, "e" * 16
    write(log)
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert [r["cmd"] for r in fake_daemon.requests] == ["ping"]
    assert "Under-use: not evaluated" not in out
    assert "Under-use: 0% of episodes (n=51)." in out
    assert "  6 episodes left out: their repo is no longer enabled or has " \
           "no index." in out
    assert_content_free(home, out, err)
    assert_vocabulary(out)
    rc, out, err = run(capsys, "--json")
    report = json.loads(out)
    assert_json_is_closed(report)
    assert report["counts"]["unclear_reasons"]["repo_gone"] == 6
    assert report["counts"]["unregistered_events"] == len(log.events)


class Scripted:
    """Stands in for client.request: answers ping, then each replay from a
    script, on a fake clock."""

    def __init__(self, monkeypatch, answers):
        self.answers, self.asked, self.now, self.slept = answers, [], 0.0, []
        monkeypatch.setattr(client, "request", self.request)

    def request(self, payload, timeout=30.0):
        if payload["cmd"] == "ping":
            return {"ok": True}
        self.asked.append((payload, timeout))
        answer = self.answers[min(len(self.asked), len(self.answers)) - 1]
        if answer == "hang":
            self.now += timeout
            raise client.DaemonUnavailable("timed out")
        if answer == "refused":
            raise client.DaemonUnavailable("connection refused")
        return answer

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def replay(self, family_of=None):
        return REAL_DAEMON_REPLAY(family_of, sleep=self.sleep,
                                  clock=lambda: self.now)


REAL_DAEMON_REPLAY = insights._daemon_replay


WARM = {"ok": False, "status": "warming"}
FOUND = {"ok": True, "candidates": [{"path": "a.py", "returned": True}]}


def test_replay_waits_once_for_a_warming_daemon(home, monkeypatch):
    d = Scripted(monkeypatch, [WARM, WARM, WARM, FOUND])
    replay = d.replay()
    assert replay(home.repo_id, "q", False) == FOUND["candidates"]
    assert d.slept == [2.0, 2.0, 2.0]
    payload, timeout = d.asked[0]
    assert timeout == 30.0 and payload == {
        "cmd": "replay", "repo": home.main_path, "query": "q",
        "n_results": 5, "all_files": False, "use_bm25": False}


def test_replay_gives_up_on_a_daemon_that_stays_warm(home, monkeypatch):
    d = Scripted(monkeypatch, [WARM])
    replay = d.replay()
    assert replay(home.repo_id, "q", False) == insights.WARMING
    assert sum(d.slept) == 20.0           # the one bounded wait of the run
    asked = len(d.asked)
    assert replay(home.repo_id, "q2", False) == insights.WARMING
    assert sum(d.slept) == 20.0 and len(d.asked) == asked + 1


def test_replay_request_timeout_is_told_apart_from_a_dead_daemon(
        home, monkeypatch):
    d = Scripted(monkeypatch, ["hang"])
    assert d.replay()(home.repo_id, "q", False) == insights.TIMEOUT
    d = Scripted(monkeypatch, ["refused"])
    assert d.replay()(home.repo_id, "q", False) is None


def test_replay_of_a_repo_the_daemon_cannot_serve(home, monkeypatch):
    for answer in ({"ok": False, "error": "not enabled"},
                   {"ok": False, "status": "empty"}):
        d = Scripted(monkeypatch, [answer])
        assert d.replay()(home.repo_id, "q", False) == insights.REPO_GONE
    for answer in ({"ok": False, "status": "index_error"},
                   {"ok": False, "status": "bm25_unavailable"},
                   {"ok": False, "error": "zqcanary"}, "zqcanary"):
        d = Scripted(monkeypatch, [answer])
        assert d.replay()(home.repo_id, "q", False) is None
    d = Scripted(monkeypatch, [FOUND])
    replay = d.replay({"f" * 16: home.family_id})
    assert replay("f" * 16, "q", False) == FOUND["candidates"]
    assert d.asked[0][0]["repo"] == home.main_path
    assert replay("9" * 16, "q", False) == insights.REPO_GONE
    assert len(d.asked) == 1


def test_a_stuck_daemon_costs_one_timeout_not_one_per_query(
        home, capsys, monkeypatch):
    write(canary_log(home))
    d = Scripted(monkeypatch, ["hang"])
    monkeypatch.setattr(insights, "_daemon_replay",
                        lambda family_of=None: d.replay(family_of))
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert len(d.asked) == 1 and d.now == 30.0
    assert "replay: 0 of 1 queries replayed\nreplay: stopped after a " \
           "request timed out; the rest were not sent" in out
    assert "Under-use: not evaluated (replay unavailable)" in out
    assert_vocabulary(out)


def test_a_damaged_ranges_file_is_the_fixed_sentence(home, capsys,
                                                     monkeypatch, tmp_path):
    """Not "Working as expected: 3 of 3": a range that cannot judge must not
    judge."""
    write(canary_log(home))
    real = insights.load_ranges
    for bad in ({"measures": {}},
                {"provisional": True, "min_samples": 50, "measures": {
                    "hit_rate": {"min": "x", "max": 7},
                    "top_result_hit_rate": {"min": 0.1, "max": None},
                    "miss_rate": {"min": None, "max": 0.4}}}):
        path = tmp_path / "ranges.json"
        path.write_text(json.dumps(bad))
        monkeypatch.setattr(insights, "load_ranges", lambda: real(path))
        for argv in ([], ["--json"]):
            rc, out, err = run(capsys, *argv)
            assert (rc, out) == (1, "")
            assert err == "code-search insights: internal error, no " \
                          "report produced\n"


def test_an_unreadable_log_is_not_reported_as_no_usage(home, capsys):
    write(canary_log(home))
    log = paths.usage_log_path()
    kept = log.read_bytes()
    log.unlink()
    log.mkdir()                             # a directory where the log is
    for argv in ([], ["--json"], ["--episodes"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, out) == (1, "")
        assert err.splitlines()[0] == \
            "code-search insights: usage log not readable"
    log.rmdir()
    log.write_bytes(kept)
    if os.geteuid() != 0:                   # root reads through mode 000
        log.chmod(0)
        rc, out, err = run(capsys)
        log.chmod(0o600)
        assert (rc, out) == (1, "")
        assert err == "code-search insights: usage log not readable\n"
    # a log that is simply not there is "no usage", as before
    log.unlink()
    rc, out, err = run(capsys)
    assert rc == 0 and out.startswith("code-search insights: no usage")


def test_reading_creates_nothing_in_a_home_without_a_log(home, capsys):
    def tree():
        return sorted(str(p) for p in paths.home().rglob("*"))
    before = tree()
    assert not paths.usage_lock_path().exists()
    for argv in ([], ["--json"], ["--episodes"], ["--no-replay"]):
        rc, out, err = run(capsys, *argv)
        assert rc == 0 and err == ""
    assert tree() == before
    assert not paths.usage_lock_path().exists()


@pytest.mark.parametrize("bad", ["0", "-1", "3651", "1000000",
                                 "99999999999999999999", "x", "1.5"])
def test_days_out_of_range_is_a_usage_error(home, capsys, bad):
    write(canary_log(home))
    with pytest.raises(SystemExit) as e:
        cli.main(["insights", "--days", bad])
    assert e.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "internal error" not in captured.err
    assert_content_free(home, captured.out, captured.err)


def test_cli_does_not_import_insights_until_it_is_asked_for(monkeypatch,
                                                            capsys):
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(
        [sys.executable, "-c", "import sys, engine.cli; "
         "sys.exit('engine.insights' in sys.modules)"],
        cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert cli.INSIGHTS_ERROR == insights.INTERNAL_ERROR
    # an import failure is the fixed sentence too
    import engine
    monkeypatch.delattr(engine, "insights")
    monkeypatch.setitem(sys.modules, "engine.insights", None)
    assert cli.main(["insights"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == \
        "code-search insights: internal error, no report produced\n"


# ---- single-field mutation fuzz (review M13) ------------------------------------------
FUZZ = "zqcanaryfuzz"
MUTATIONS = [
    None, FUZZ, {FUZZ: FUZZ}, [FUZZ], [[FUZZ, {FUZZ: 1}]], -1, 10 ** 30,
    float("nan"), float("inf"), True, "", FUZZ * 4000, "\ud800" + FUZZ,
    "\x1b[2K\r" + FUZZ + "\n\x07", "9999-12-31T23:59:59.999Z",
    "0000-01-01T00:00:00.000Z", "<abs> " + FUZZ, 0.5,
]
DELETE = object()


def fuzz_base(reg):
    """One small task of every shape, a canary in every content field."""
    log = Log(session=SESSION, repo=reg.repo_id, family=reg.family_id,
              start=START)
    log.session_start(0)
    log.prompt(1, "zqcanaryprompt-1")
    log.search(10, "zqcanaryquery parseConfig", CHUNKS)
    log.read(12, TARGET, offset=20, limit=5, agent="zqcanaryagent")
    log.edit(20, TARGET, 12, 14)
    log.prompt(1000, "zqcanaryprompt-2")
    log.grep(1005, "zqcanarypattern", path="zqcanarydir")
    log.glob(1006, "zqcanarydir/**/*.zqext")
    log.bash(1007, [("grep", "rg", "zqcanaryseg", ["zqcanarydir"]),
                    ("read", "cat", None, [TARGET])])
    log.edit(1020, "zqcanarydir/other.py", 3, 4)
    log.session_end(1100)
    return log.events


def key_paths(node, prefix=()):
    """Every key of an event, nested ones too (first item of each list)."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield prefix + (k,)
            yield from key_paths(v, prefix + (k,))
    elif isinstance(node, list) and node:
        yield from key_paths(node[0], prefix + (0,))


def mutated(event, path, value):
    out = json.loads(json.dumps(event))
    node = out
    for k in path[:-1]:
        node = node[k]
    if value is DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


def strict_json(text):
    def no_constants(name):
        raise AssertionError("not JSON: %s" % name)
    return json.loads(text, parse_constant=no_constants)


def test_single_field_mutation_fuzz(home, capsys):
    """Every key of every event type, replaced in turn by each hostile
    value or deleted: the report is still produced, holds no canary, and
    --json is strict JSON."""
    base = fuzz_base(home)
    assert {e["type"] for e in base} == set(insights.EVENT_TYPES)
    paths.ensure_home()
    log_path = paths.usage_log_path()
    lines = [json.dumps(e) for e in base]
    seen, runs = set(), 0
    for i, event in enumerate(base):
        for path in key_paths(event):
            if (event["type"], path) in seen or path == ("v",):
                continue                 # a line that is not v2 is not read
            seen.add((event["type"], path))
            for value in MUTATIONS + [DELETE]:
                bad = json.dumps(mutated(event, path, value))
                log_path.write_text(
                    "\n".join(lines[:i] + [bad] + lines[i + 1:]) + "\n")
                for argv in (["--no-replay"], ["--json", "--no-replay"]):
                    rc, out, err = run(capsys, *argv)
                    where = (event["type"], path, repr(value)[:40], argv)
                    assert rc == 0 and err == "", where
                    assert "zq" not in out.lower(), where
                    assert home.repo_id not in out, where
                    if "--json" in argv:
                        assert_json_is_closed(strict_json(out))
                    else:
                        assert_vocabulary(out)
                        assert "Note: hit rate counts" in out
                runs += 1
    assert len(seen) > 100 and runs > 1500, (len(seen), runs)


def test_mutation_fuzz_with_a_hostile_replay(home):
    """The same mutations with a replay callable that answers canaries."""
    base = fuzz_base(home)
    answer = [{"rank": 1, "path": TARGET, "returned": True,
               "file_type": FUZZ, "lang": FUZZ}]
    ranges = insights.load_ranges()
    for i, event in enumerate(base):
        for path in key_paths(event):
            for value in (FUZZ, None, [FUZZ], DELETE):
                events = base[:i] + [mutated(event, path, value)] \
                    + base[i + 1:]
                rep = insights.build_report(events, ranges,
                                            lambda *a: answer)
                text = insights.render_text(rep) + insights.render_json(rep)
                assert "zq" not in text.lower(), (event["type"], path)

# ---- second review round: text the daemon does not take -----------------------
class _TargetRI:
    """Stands in for RepoIndex inside a real Daemon object."""

    def __init__(self):
        self.queries = []

    def count(self):
        return 7

    def search(self, query, n_results=5, all_files=False, use_bm25=False,
               trace=None, replay_bm25=False):
        self.queries.append(query)
        trace.update(candidates=[{
            "rank": 1, "path": "target.py" if query == "beta" else "no.py",
            "start_line": 1, "end_line": 9, "returned": True,
            "file_type": "prod", "lang": "python"}])
        return []


@pytest.fixture
def real_daemon(home, monkeypatch):
    """The daemon's own request handling, in this process: client.request
    goes straight to Daemon.handle."""
    from engine import daemon as daemon_mod
    d = daemon_mod.Daemon()
    d.model_ready.set()
    ri = d.indexes[home.repo_id] = _TargetRI()
    d.answers = []

    def request(payload, timeout=30.0):
        resp = d.handle(payload)
        if payload["cmd"] == "replay":
            d.answers.append((payload["query"], resp))
        return resp
    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "ensure_daemon", lambda: pytest.fail(
        "insights must never start the daemon"))
    yield d, ri
    d.queue.stop()


@pytest.mark.parametrize("text", ["", "x" * 4097], ids=["empty", "long"])
def test_the_daemon_refuses_the_text_and_that_is_a_skip(home, real_daemon,
                                                        text):
    d, ri = real_daemon
    replay = insights._daemon_replay()
    assert replay(home.repo_id, text, False) == insights.SKIPPED
    assert d.answers == [(text, {"ok": False, "error": "bad request"})]
    assert replay(home.repo_id, "beta", False)[0]["path"] == "target.py"
    assert ri.queries == ["beta"]


@pytest.mark.parametrize("text", ["", "x" * 4097], ids=["empty", "long"])
def test_empty_or_too_long_pattern_keeps_under_use_evaluated(
        home, real_daemon, capsys, text):
    """One thrash episode whose pattern the daemon would refuse must not
    turn the finding into "not evaluated (replay unavailable)"."""
    d, ri = real_daemon
    log = Log(session=SESSION, repo=home.repo_id, family=home.family_id,
              start=START)
    log.session_start(0)
    for i in range(22):
        at = 1000 * (i + 1)
        log.prompt(at, "P%d" % i)
        log.grep(at + 5, text if i < 2 else "alpha")
        log.glob(at + 6, "gamma" if i < 2 else "beta")
        log.grep(at + 7, "delta")
        log.edit(at + 20, "target.py")
    write(log)
    rc, out, err = run(capsys)
    assert rc == 0 and err == ""
    assert "not evaluated" not in out and "replay unavailable" not in out
    assert ("  2 episodes left out: one of their calls cannot be replayed "
            "as stored (a term was\n    removed at capture, or it is empty "
            "or too long).") in out
    assert "replay: 4 of 4 queries replayed, 1 excluded (not replayable " \
           "as stored)" in out
    assert_vocabulary(out)
    # nothing the daemon refuses was sent
    assert text not in [q for q, _ in d.answers]
    assert all(resp["ok"] for _, resp in d.answers)
    rc, out, err = run(capsys, "--json")
    rep = json.loads(out)
    assert rep["counts"]["unclear_reasons"]["replay_excluded"] == 2
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    under = [f for f in rep["findings"] if f["id"] == "under_use"][0]
    assert under["values"]["evaluated"] is True
    assert (under["values"]["n"], under["values"]["excluded"]) == (20, 2)
