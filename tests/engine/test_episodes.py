# tests/engine/test_episodes.py
"""`code-search insights --episodes` (spec 4.8): the one view that shows
queries and paths, and says on every run that it is for this machine only."""
import pytest

from engine import cli, insights, registry, usagelog
from tests.engine.test_insights import A, Log, episodes, finds, thrash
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
    """One episode of every label, oldest first."""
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
                 ["--episodes", "--limit", "0"], ["--episodes", "--repo"],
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
    assert cli.main(["insights", "--episodes"]) == 0
    out = capsys.readouterr().out
    assert out.count("\nepisode ") == 20
    assert "episode 1 of 25: unclear (unopened_no_edit)" in out
    assert '"query number 24"' in out and '"query number 4"' not in out


def test_episode_block_shows_what_the_log_holds(home, capsys):
    for ev in mixed(home).events:
        usagelog.append(ev)
    assert cli.main(["insights", "--episodes"]) == 0
    out = capsys.readouterr().out
    block = out.split("\n\n")[5]
    lines = block.splitlines()
    assert lines[0] == (
        "episode 5 of 5: retrieval_failure   2026-12-01 10:33 UTC   "
        "repo: %s   session sess-1" % home.main_path)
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
    assert captured.err == "insights --episodes has no --json\n"
