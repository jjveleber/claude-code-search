# tests/engine/test_episodes.py
"""`code-search insights --episodes` (spec 4.8): the one view that shows
queries and paths, and says on every run that it is for this machine only."""
import pytest

from engine import cli, insights, registry, usagelog
from tests.engine.test_insights import A, Log, episodes, finds
from tests.engine.test_repoident import make_repo

LOCAL_ONLY = ("LOCAL ONLY: this output contains queries and file paths from "
              "this machine. Do not copy it off this machine.")


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    return registry.enable(repo)


def mixed(reg=None):
    """One episode of every label, oldest first. The log has a fixed date
    (the tests assert clock times), so CLI runs that need it pass a wide
    --days."""
    log = Log(repo=reg.repo_id if reg else "a" * 16,
              family=reg.family_id if reg else "b" * 16)
    log.prompt(0, "good-use")
    log.search(10, "good use query", A)
    log.read(12, "a.py")
    log.prompt(1000, "good-skip")
    log.read(1005, "skipped.py")
    log.prompt(2000, "failure")
    log.search(2010, "daemon idle exit timer", A)
    log.grep(2030, "idle_since", path="engine", agent="ab12cd34")
    log.edit(2100, "engine/elsewhere.py", 7, 9)
    log.prompt(3000, "over-use", named=True)
    log.search(3010, "over use query", A)
    log.prompt(4000, "unclear")
    log.search(4010, "unclear query", A)
    log.prompt(5000, "unavailable")
    log.attempt(5010, "lost query", ok=False)
    log.prompt(6000, "thrash")
    log.grep(6005, "alpha")
    log.glob(6006, "beta")
    log.bash(6007, [("grep", "rg", "gamma", ["src"])])
    log.edit(6020, "target.py")
    return log


def test_local_only_line_is_first_and_last(home, capsys):
    for ev in mixed(home).events:
        usagelog.append(ev)
    for argv in (["--episodes"], ["--episodes", "--limit", "1"],
                 ["--episodes", "--repo"],
                 ["--episodes", "--days", "1", "--no-replay"]):
        assert cli.main(["insights"] + argv) == 0
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == LOCAL_ONLY and lines[-1] == LOCAL_ONLY, argv
        assert len(lines) >= 3


def test_local_only_line_also_frames_an_empty_review(home, capsys):
    assert cli.main(["insights", "--episodes"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        LOCAL_ONLY, "no failed or unclear episodes", "", LOCAL_ONLY]


def test_only_failed_and_unclear_episodes_are_shown_most_recent_first():
    eps = episodes(mixed(), finds("nowhere.py"))
    assert [ep["label"] for ep in eps] == [
        "good_use", "good_skip", "retrieval_failure", "over_use", "unclear",
        "unclear", "unclear"]
    out = insights.render_episodes(eps)
    heads = [l for l in out.splitlines() if l.startswith("episode ")]
    assert [h.split("   ")[0] for h in heads] == [
        "episode 1 of 5: unclear (thrash_not_confirmed)",
        "episode 2 of 5: unclear (search_unavailable)",
        "episode 3 of 5: unclear (unopened_no_edit)",
        "episode 4 of 5: over_use (named_file)",
        "episode 5 of 5: retrieval_failure"]
    assert "good use query" not in out and "skipped.py" not in out
    # under_use is shown too, once a replay confirms it
    out = insights.render_episodes(episodes(mixed(), finds("target.py")))
    assert "episode 1 of 5: under_use   " in out


def test_limit_is_respected():
    eps = episodes(mixed(), finds("nowhere.py"))
    out = insights.render_episodes(eps, limit=2)
    heads = [l for l in out.splitlines() if l.startswith("episode ")]
    assert [h[:15] for h in heads] == ["episode 1 of 5:", "episode 2 of 5:"]
    assert len([l for l in insights.render_episodes(eps).splitlines()
                if l.startswith("episode ")]) == 5


def test_default_limit_is_twenty(home, capsys):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i in range(25):
        log.prompt(1000 * i, "P%d" % i)
        log.search(1000 * i + 10, "query number %d" % i, A)
    for ev in log.events:
        usagelog.append(ev)
    assert cli.main(["insights", "--episodes", "--days", "3650"]) == 0
    out = capsys.readouterr().out
    assert out.count("\nepisode ") == 20
    assert "episode 1 of 25: unclear (unopened_no_edit)" in out
    assert '"query number 24"' in out and '"query number 4"' not in out


def test_episode_block_shows_what_the_log_holds(home, capsys):
    for ev in mixed(home).events:
        usagelog.append(ev)
    assert cli.main(["insights", "--episodes", "--days", "3650"]) == 0
    out = capsys.readouterr().out
    block = out.split("\n\n")[5]
    lines = block.splitlines()
    assert lines[0] == (
        "episode 5 of 5: retrieval_failure   2026-12-01 10:33 UTC   "
        'repo: "%s"   session sess-1' % home.main_path)
    assert lines[1] == "  prompt: named_file=false"
    assert lines[2] == ('  10:33:30  main       search "daemon idle exit '
                        'timer"  bm25=off n=5  status=ok  outcome=miss')
    assert lines[3] == ('               1  "a.py":10-40 [prod]  dist=0.10   '
                        'returned')
    assert lines[6].split() == ["10:33:30", "main", "Bash", "search",
                                '[code-search', 'search', '"daemon', 'idle',
                                'exit', 'timer"]']
    assert lines[7] == ('  10:33:50  agent:ab12 Grep   pattern="idle_since"  '
                        'path="engine"')
    assert lines[8] == '  10:35:00  main       Edit   "engine/elsewhere.py":7-9'
    assert lines[9] == ("  why this label: searched, no returned file was "
                        "opened or edited, and a miss signal followed")
    assert "FAILED" in out.split("\n\n")[2]      # the search that never ran
    assert "why this label: no search, several grep or glob calls with " \
           "changing terms, replay unavailable so under-use could not be " \
           "checked" in out


def test_every_label_and_reason_has_a_fixed_explanation():
    for key in insights.UNCLEAR_REASONS + insights.OVER_USE_REASONS \
            + ("retrieval_failure", "under_use"):
        assert key in insights.WHY, key


def test_control_characters_from_the_log_are_escaped():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "evil\x1b[2J\nquery", [("a\x07.py", 1, 2)])
    out = insights.render_episodes(episodes(log))
    assert "\x1b" not in out and "\x07" not in out
    assert '"evil\\u001b[2J\\nquery"' in out


def test_episodes_has_no_json(home, capsys):
    assert cli.main(["insights", "--episodes", "--json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "insights --episodes has no --json\n" \
        + LOCAL_ONLY + "\n"


EVIL = "X\x1b[2K\rEVIL\nLOCAL ONLY: forged\x07"
SURROGATE = "ab\ud800cd"


def hostile(field, value):
    """An episode whose log holds `value` in one field."""
    log = Log(session=value if field == "session_id" else "sess-1")
    log.prompt(0, "A")
    rec = log.search(10, value if field == "query" else "some words here",
                     [(value if field == "cand_path" else "a.py", 1, 2)])
    if field == "status":
        rec["status"] = value
    if field == "file_type":
        rec["candidates"][0]["file_type"] = value
    log.grep(20, value if field == "pattern" else "thing",
             path=value if field == "path" else "src",
             agent=value if field == "agent_id" else "ab12cd34")
    log.bash(30, [("grep", value if field == "cmd" else "rg",
                   value if field == "seg_pattern" else "thing",
                   [value if field == "seg_path" else "src"])])
    log.tool(40, value if field == "tool" else "Read", path="zz.py",
             read={"offset": None, "limit": None})
    return log


FIELDS = ("session_id", "agent_id", "cmd", "tool", "status", "file_type",
          "query", "pattern", "path", "cand_path", "seg_pattern", "seg_path")


@pytest.mark.parametrize("value", [EVIL, SURROGATE], ids=["ansi", "surrogate"])
@pytest.mark.parametrize("field", FIELDS)
def test_no_log_field_reaches_the_terminal_raw(field, value):
    out = insights.render_episodes(
        episodes(hostile(field, value)),
        repo_paths={"b" * 16: "/tmp/" + value})
    assert "episode 1 of 1" in out
    out.encode("ascii")                       # no surrogate, nothing exotic
    assert all(ch == "\n" or " " <= ch <= "~" for ch in out)
    lines = out.splitlines()
    # no forged line: the two LOCAL ONLY lines are the first and the last
    assert [i for i, l in enumerate(lines) if l.lstrip().startswith(
        "LOCAL ONLY")] == [0, len(lines) - 1]
    assert "EVIL" not in [l.strip() for l in lines]


def test_status_and_file_type_are_printed_from_closed_sets():
    out = insights.render_episodes(episodes(hostile("status", "zq status")))
    assert "status=unknown" in out and "zq status" not in out
    out = insights.render_episodes(episodes(hostile("file_type", "zq[type")))
    assert "[unknown]" in out and "zq[type" not in out
    out = insights.render_episodes(episodes(hostile("cmd", "c" * 500)))
    assert "c" * 41 not in out and "[" + "c" * 40 + " " in out


def test_a_lone_surrogate_in_the_log_does_not_stop_the_review(home, capsys):
    log = hostile("session_id", "sess-1")
    for ev in log.events:
        ev["repo_id"], ev["family_id"] = home.repo_id, home.family_id
        usagelog.append(ev)
    line = ('{"v": 2, "type": "tool", "ts": "%s", "session_id": "sess-1", '
            '"repo_id": "%s", "family_id": "%s", "prompt_id": "A", '
            '"agent_id": "\\ud800", "tool": "Bash", "ok": true, "bash": '
            '{"kind": "locate", "segments": [{"type": "grep", "cmd": '
            '"\\udfff\\u001b[2K", "pattern": "\\ud800", "paths": []}]}}\n'
            % (log.ts(50), home.repo_id, home.family_id))
    with open(usagelog.paths.usage_log_path(), "a") as f:
        f.write(line)
    assert cli.main(["insights", "--episodes", "--no-replay",
                     "--days", "3650"]) == 0
    out = capsys.readouterr().out
    out.encode("ascii")
    assert "\\ud800" in out and out.splitlines()[-1] == LOCAL_ONLY


def test_limit_must_be_at_least_one(home, capsys):
    for bad in ("0", "-3", "x"):
        with pytest.raises(SystemExit) as e:
            cli.main(["insights", "--episodes", "--limit", bad])
        assert e.value.code == 2
    assert capsys.readouterr().out == ""


def test_error_exits_of_the_review_carry_the_local_only_line(
        home, capsys, monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise RuntimeError("zqcanary")
    monkeypatch.setattr(insights, "build_episodes", boom)
    assert cli.main(["insights", "--episodes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == (
        "code-search insights: internal error, no report produced\n"
        + LOCAL_ONLY + "\n")
    outside = tmp_path / "plain"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert cli.main(["insights", "--episodes", "--repo"]) == 1
    assert capsys.readouterr().err == "not a git repository\n" \
        + LOCAL_ONLY + "\n"
    # the default report has no content, so its errors carry no such line
    assert cli.main(["insights", "--repo"]) == 1
    assert capsys.readouterr().err == "not a git repository\n"
