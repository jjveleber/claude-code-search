# tests/engine/test_tune.py
"""`code-search tune` (spec section 5): the benchmark built from the log,
scoring by replay, the evidence rule, what --apply and --reset write, and
the output contract. Logs are written with usagelog.append into a private
home; replay is a fake callable, or a fake daemon on the home's socket."""
import json
import os
import re
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from engine import cli, client, insights, paths, registry, tune, usagelog
from tests.engine.test_insights import Log, episodes
from tests.engine.test_repoident import make_repo

CANARY = "zqcanary"
DIR = "zqcanarydir"
OTHER = [(DIR + "/other.py", 1, 30)]


def target(k):
    return "%s/target%d.py" % (DIR, k)


def query(k):
    return "zqcanaryquery findThing%d" % k


@pytest.fixture
def home(monkeypatch):
    """A short private home (a fake daemon's socket may live in it) with one
    enabled repo that holds 80 target files."""
    base = Path(tempfile.mkdtemp(prefix="cs-"))
    monkeypatch.setenv("CODE_SEARCH_HOME", str(base / "csh"))
    (base / "zqcanaryrepo").mkdir()
    repo = make_repo(base / "zqcanaryrepo")
    (repo / DIR).mkdir()
    for k in range(80):
        (repo / target(k)).write_text("x = %d\n" % k)
    reg = registry.enable(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(client, "ensure_daemon", lambda: pytest.fail(
        "tune must never start the daemon"))
    yield reg
    shutil.rmtree(base, ignore_errors=True)


def bench_log(reg, sessions=12, per_session=5):
    """`sessions` sessions with `per_session` episodes each: a search that
    returns one file, then the first edit in another file (the target)."""
    logs = []
    k = 0
    for s in range(sessions):
        log = Log(session="zqcanarysession-%04d" % s, repo=reg.repo_id,
                  family=reg.family_id)
        log.session_start(0)
        for i in range(per_session):
            at = 1000 * (i + 1)
            log.prompt(at, "zqcanaryprompt-%d-%d" % (s, i))
            log.search(at + 10, query(k), OTHER)
            log.edit(at + 300, target(k), 3, 4)
            k += 1
        logs.append(log)
    return logs


def write(logs):
    for log in logs if isinstance(logs, list) else [logs]:
        for ev in log.events:
            assert usagelog.append(ev)


def cands(path, rank):
    """Five returned candidates with `path` at `rank` (None: not there)."""
    return [{"rank": r, "path": path if r == rank else DIR + "/other.py",
             "start_line": 1, "end_line": 9, "returned": True,
             "file_type": "prod", "lang": "python"} for r in range(1, 6)]


class FakeReplay:
    """Answers like the daemon's replay. `rank(k, use_bm25, weight)` gives
    the rank of query k's target, None for a miss, or a status string."""

    def __init__(self, rank):
        self.rank = rank
        self.calls = []

    def __call__(self, q, all_files, use_bm25, weight):
        self.calls.append((q, all_files, use_bm25, weight))
        k = int(re.search(r"(\d+)$", q).group(1))
        rank = self.rank(k, use_bm25, weight)
        if isinstance(rank, str) or rank is False:
            return rank or None
        return cands(target(k), rank)


def use(monkeypatch, fake):
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: fake)
    return fake


def helps(k, use_bm25, weight):       # BM25 clearly helps, at any weight
    return 1 if use_bm25 else 3


def run(capsys, *argv):
    rc = cli.main(["tune", *argv])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def tree():
    home = paths.home()
    return sorted((str(p.relative_to(home)), p.read_bytes())
                  for p in home.rglob("*") if p.is_file())


def family(reg):
    return json.loads(paths.registry_path().read_text())["repos"][
        reg.family_id]


def assert_content_free(reg, out, err):
    for text in (out.lower(), err.lower()):
        for needle in (CANARY, "zq", reg.repo_id, reg.family_id,
                       str(paths.home()).lower(), "findthing", "target"):
            assert needle not in text.replace(
                "target no longer exists", ""), needle


def assert_vocabulary(text):
    words = {w for w in re.split(r"[^A-Za-z]+", re.sub(r"[0-9]", "", text))
             if w}
    assert words <= tune.ALLOWED_WORDS, sorted(words - tune.ALLOWED_WORDS)


# ---- the benchmark (5.2) ----------------------------------------------------
def test_benchmark_targets(home):
    root = Path(home.main_path)
    log = Log(repo=home.repo_id, family=home.family_id)
    # A: a returned file is opened, then the first edit is elsewhere: the
    # first edit wins over the credited open
    log.prompt(0, "A")
    log.search(10, "alpha", [(target(1), 1, 30)])
    log.read(20, target(1))
    log.edit(30, target(2), 3, 4)
    # B: no edit: the credited opens are the targets
    log.prompt(1000, "B")
    log.search(1010, "beta", [(target(3), 1, 30), (target(4), 1, 30)])
    log.read(1020, target(3))
    log.read(1021, target(4))
    # C: a search after the first edit: credited paths, not the edit
    log.prompt(2000, "C")
    log.grep(2002, "something")       # (locates first: not merged into B)
    log.edit(2005, target(5), 1, 2)
    log.search(2010, "gamma", [(target(6), 1, 30)])
    log.read(2020, target(6))
    # D: nothing opened, nothing edited: no target, left out
    log.prompt(3000, "D")
    log.search(3010, "delta", [(target(7), 1, 30)])
    # E: the edited file is gone from the working tree: dropped
    log.prompt(4000, "E")
    log.search(4010, "epsilon", OTHER)
    log.edit(4030, DIR + "/gone.py", 1, 2)
    # F: the stored query holds <abs>: excluded
    log.prompt(5000, "F")
    log.search(5010, "zeta <abs>", OTHER)
    log.edit(5030, target(8), 1, 2)
    # G: zero results is not a benchmark item
    log.prompt(6000, "G")
    log.search(6010, "eta")
    log.edit(6030, target(9), 1, 2)
    # H: the same query and target as A, differently spaced: de-duplicated
    log.prompt(7000, "H")
    log.search(7010, "  ALPHA ", OTHER)
    log.edit(7030, target(2), 3, 4)
    # I: the same query with another target is its own item
    log.prompt(8000, "I")
    log.search(8010, "alpha", OTHER)
    log.edit(8030, target(10), 3, 4)
    eps = episodes(log)
    items, dropped, excluded = tune.build_benchmark(
        eps, home.family_id, root)
    assert (dropped, excluded) == (1, 1)
    assert [(it["query"], sorted(it["targets"])) for it in items] == [
        ("alpha", [target(2)]), ("beta", [target(3), target(4)]),
        ("gamma", [target(6)]), ("alpha", [target(10)])]
    assert [it["episode"] for it in items] == [0, 1, 2, 8]
    assert {it["session_id"] for it in items} == {"sess-1"}
    assert all(it["all_files"] is False for it in items)
    # another family's episodes are not in this benchmark
    assert tune.build_benchmark(eps, "f" * 16, root) == ([], 0, 0)


def test_benchmark_all_files_is_part_of_the_item(home):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i, all_files in enumerate((False, True, True)):
        log.prompt(1000 * i, "P%d" % i)
        rec = log.search(1000 * i + 10, "alpha", OTHER)
        rec["settings"]["all_files"] = all_files
        log.edit(1000 * i + 30, target(1), 1, 2)
    items, _, _ = tune.build_benchmark(episodes(log), home.family_id,
                                       home.main_path)
    assert [it["all_files"] for it in items] == [False, True]


def test_benchmark_never_looks_outside_the_repo(home):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i, path in enumerate(("/etc/hosts", "../zqcanaryrepo/main/a.py")):
        log.prompt(1000 * i, "P%d" % i)
        log.search(1000 * i + 10, "alpha %d" % i, OTHER)
        log.edit(1000 * i + 30, path, 1, 2)
    assert tune.build_benchmark(episodes(log), home.family_id,
                                home.main_path) == ([], 2, 0)


# ---- scoring (5.3) --------------------------------------------------------------
def items_for(n, episode=lambda i: i):
    return [{"query": "q%d" % i, "all_files": False,
             "targets": frozenset({"t.py"}), "episode": episode(i),
             "session_id": "s%d" % (i % 12)} for i in range(n)]


def by_rank(rank):
    """A replay for items_for: rank(i, use_bm25, weight)."""
    def replay(q, all_files, use_bm25, weight):
        r = rank(int(q[1:]), use_bm25, weight)
        return r if isinstance(r, str) else cands("t.py", r)
    return replay


def test_score_against_a_fake_replay():
    items = items_for(4)
    seen = []

    def replay(q, all_files, use_bm25, weight):
        seen.append((q, all_files, use_bm25, weight))
        i = int(q[1:])
        if i == 3:                    # in the list, but not returned
            return [{"rank": 6, "path": "t.py", "returned": False}]
        if i == 2:                    # twice: the first one counts
            return [{"rank": 2, "path": "t.py", "returned": True},
                    {"rank": 4, "path": "t.py", "returned": True}]
        return cands("t.py", 1 if i == 0 else None)
    rrs = tune.score((True, 2.0), items, replay)
    assert rrs == [1.0, 0.0, 0.5, 0.0]
    assert seen[0] == ("q0", False, True, 2.0) and len(seen) == 4
    row = tune._row((True, 2.0), rrs)
    assert (row["mrr"], row["hit"], row["top1"]) == (0.375, 0.5, 0.25)
    # an unavailable or failed replay is not a score
    assert tune.score((True, 1.0), items,
                      lambda *a: "bm25_unavailable") == "bm25_unavailable"
    assert tune.score((False, 1.0), items, lambda *a: None) is None
    # whatever comes back, nothing raises
    for junk in (["zq", 7, None], [{"rank": "1", "path": "t.py",
                                    "returned": True}],
                 [{"rank": True, "path": "t.py", "returned": True}],
                 [{"rank": 0, "path": "t.py", "returned": True}]):
        assert tune.score((False, 1.0), items, lambda *a: junk) == [0.0] * 4


# ---- choosing a winner (5.4) ---------------------------------------------------
def test_large_consistent_gain_wins():
    items = items_for(60)
    result = tune.evaluate(items, (False, 1.0), by_rank(
        lambda i, bm25, w: (1 if w == 1.0 else 2) if bm25 else 3))
    assert [(r["bm25"], r["weight"]) for r in result["rows"]] == [
        (False, 1.0), (True, 0.5), (True, 1.0), (True, 2.0)]
    assert [r["current"] for r in result["rows"]] == [True, False, False,
                                                      False]
    win = result["winner"]
    assert (win["bm25"], win["weight"]) == (True, 1.0)
    assert win["gain"] == pytest.approx(1 - 1 / 3)
    assert win["ci"][0] > 0 and win["ci"][0] <= win["ci"][1]
    assert result["bm25_unavailable"] is False


def test_gain_under_the_threshold_does_not_win():
    items = items_for(100)
    # two of a hundred move from rank 2 to rank 1: +0.01 MRR
    result = tune.evaluate(items, (False, 1.0), by_rank(
        lambda i, bm25, w: 1 if bm25 and i < 2 else 2))
    assert result["winner"] is None
    row = result["rows"][2]
    assert row["gain"] == pytest.approx(0.01) and row["passes"] is False
    # five of a hundred: +0.025, still under 0.03; six: +0.03 is enough
    # for the threshold (the interval then decides)
    for n, ok in ((5, False), (6, True)):
        result = tune.evaluate(items, (False, 1.0), by_rank(
            lambda i, bm25, w: 1 if bm25 and i < n else 2))
        row = result["rows"][2]
        assert (row["gain"] >= tune.MIN_MRR_GAIN - 1e-9) is ok


def test_interval_crossing_zero_does_not_win():
    items = items_for(60)

    def rank(i, bm25, w):
        if i < 30:
            return 1 if bm25 else 2    # better with BM25
        if i < 50:
            return 2 if bm25 else 1    # worse with BM25
        return 2
    result = tune.evaluate(items, (False, 1.0), by_rank(rank))
    row = result["rows"][2]
    assert row["gain"] == pytest.approx(5 / 60) and row["gain"] >= 0.03
    assert row["hit"] == result["rows"][0]["hit"] == 1.0
    assert row["ci"][0] < 0 < row["ci"][1]
    assert result["winner"] is None


def test_lower_hit_rate_does_not_win():
    items = items_for(60)

    def rank(i, bm25, w):
        if i < 30:
            return 1 if bm25 else 5
        if i < 35:
            return None if bm25 else 5   # BM25 loses these
        return 5
    result = tune.evaluate(items, (False, 1.0), by_rank(rank))
    row = result["rows"][2]
    assert row["gain"] > 0.3 and row["ci"][0] > 0
    assert row["hit"] < result["rows"][0]["hit"]
    assert result["winner"] is None


def test_bootstrap_resamples_episodes_not_items():
    def rank(i, bm25, w):
        if i < 10:
            return 1 if bm25 else None   # ten items gain a full point
        return 2
    # the ten gains spread over ten episodes: a winner
    spread = tune.evaluate(items_for(60), (False, 1.0), by_rank(rank))
    assert spread["winner"] is not None
    # the same ten gains inside one episode: a resample often leaves that
    # episode out, the interval reaches 0, no winner
    one = items_for(60, episode=lambda i: 0 if i < 10 else i)
    packed = tune.evaluate(one, (False, 1.0), by_rank(rank))
    assert packed["winner"] is None
    a, b = packed["rows"][0], packed["rows"][2]
    assert a["mrr"] == spread["rows"][0]["mrr"]
    assert b["gain"] == pytest.approx(spread["rows"][2]["gain"])
    assert b["ci"][0] == 0.0 and spread["rows"][2]["ci"][0] > 0
    # the resampling is seeded: the same input gives the same interval
    assert tune.bootstrap_ci(one, a["rrs"], b["rrs"]) == b["ci"]


def test_tie_breaks():
    items = items_for(60)
    # every BM25 weight gains the same: weight 1.0
    result = tune.evaluate(items, (False, 1.0), by_rank(
        lambda i, bm25, w: 1 if bm25 else 3))
    assert (result["winner"]["bm25"], result["winner"]["weight"]) \
        == (True, 1.0)
    # BM25 off gains as much as the other weights: BM25 off
    result = tune.evaluate(items, (True, 2.0), by_rank(
        lambda i, bm25, w: 3 if bm25 and w == 2.0 else 1))
    assert [r["current"] for r in result["rows"]] == [False, False, False,
                                                      True]
    assert result["winner"]["bm25"] is False
    # the largest gain wins before any tie-break
    result = tune.evaluate(items, (False, 1.0), by_rank(
        lambda i, bm25, w: {0.5: 2, 1.0: 2, 2.0: 1}[w] if bm25 else 3))
    assert (result["winner"]["bm25"], result["winner"]["weight"]) \
        == (True, 2.0)


def test_incumbent_weight_outside_the_grid_is_replayed_too():
    result = tune.evaluate(items_for(60), (True, 1.5), by_rank(
        lambda i, bm25, w: 2))
    assert [(r["bm25"], r["weight"], r["current"])
            for r in result["rows"]][-1] == (True, 1.5, True)
    assert result["winner"] is None


def test_bm25_unavailable_keeps_the_incumbent():
    result = tune.evaluate(items_for(60), (False, 1.0), by_rank(
        lambda i, bm25, w: "bm25_unavailable" if bm25 else 3))
    assert result["bm25_unavailable"] is True and result["winner"] is None
    assert [(r["bm25"], r["current"]) for r in result["rows"]] \
        == [(False, True)]
    # a failed replay is no result at all
    assert tune.evaluate(items_for(60), (False, 1.0),
                         lambda *a: None) is None


# ---- the command: minimum data ------------------------------------------------
def test_below_minimum_data_prints_the_message_and_apply_writes_nothing(
        home, capsys, monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    write(bench_log(home, sessions=12, per_session=4))     # 48 queries
    before = tree()
    for argv in ([], ["--apply"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, err) == (0, "")
        assert out == (
            "code-search tune: not enough data: 48 of 50 queries, 12 of 10 "
            "sessions (0 dropped: target no longer exists; 0 excluded: "
            "query holds <abs>)\nNothing changed.\n")
    assert fake.calls == [] and tree() == before
    assert "search" not in family(home)


def test_sessions_are_counted_by_distinct_session_id(home, capsys,
                                                     monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    write(bench_log(home, sessions=9, per_session=8))      # 72 queries
    rc, out, err = run(capsys, "--apply")
    assert rc == 0
    assert "not enough data: 72 of 50 queries, 9 of 10 sessions" in out
    assert fake.calls == [] and "search" not in family(home)


def test_empty_log_is_not_enough_data_and_nothing_is_created(home, capsys):
    def listing():
        return sorted(str(p) for p in paths.home().rglob("*"))
    before = listing()
    assert not list(paths.logs_dir().glob("*"))
    for argv in ([], ["--apply"], ["--reset"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, err) == (0, "")
        assert_vocabulary(out)
    rc, out, err = run(capsys)
    assert "not enough data: 0 of 50 queries, 0 of 10 sessions" in out
    # the read path made no file and no directory (not even a lock file)
    assert listing() == before


# ---- the command: proposal only -----------------------------------------------
PROPOSAL = """\
code-search tune: 60 queries from 12 sessions (0 dropped: target no longer exists; 0 excluded: query holds <abs>)
note: this benchmark is built from past results and favours the current settings
note: every setting was replayed against the index as it is today, not as it was when each search ran; files changed since then can move every row

  setting                        MRR    hit@5   top1
  bm25 off (current)             0.33   1.00    0.00
  bm25 on, weight 0.5            1.00   1.00    1.00
  bm25 on, weight 1.0            1.00   1.00    1.00   <- winner (+0.67 MRR, 95% CI +0.67 to +0.67)
  bm25 on, weight 2.0            1.00   1.00    1.00
  result count: not evaluated
  chunk merging, chunk size: not tunable by replay in this release

"""


def test_tune_proposes_and_changes_nothing(home, capsys, monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))
    idx = paths.index_dir(home.repo_id)
    idx.mkdir(parents=True)
    (idx / "marker").write_text("x")
    before = tree()
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert out == PROPOSAL \
        + "Nothing changed. To adopt: code-search tune --apply\n"
    # without --apply: registry bytes, index dir and usage log are untouched
    assert tree() == before
    assert sorted(p.name for p in idx.iterdir()) == ["marker"]
    assert "search" not in family(home) and family(home)["bm25"] is False
    # every configuration was replayed, the current one included
    assert len(fake.calls) == 4 * 60
    assert {(b, w) for _q, _a, b, w in fake.calls} == {
        (False, 1.0), (True, 0.5), (True, 1.0), (True, 2.0)}
    assert all(a is False for _q, a, _b, _w in fake.calls)
    assert_content_free(home, out, err)
    assert_vocabulary(out)


def test_no_proposal_when_no_setting_helps(home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(lambda k, bm25, w: 2))
    write(bench_log(home))
    before = tree()
    for argv, last in (([], "Nothing changed.\n"),
                       (["--apply"], "no change: current settings stay\n")):
        rc, out, err = run(capsys, *argv)
        assert (rc, err) == (0, "")
        assert "winner" not in out and "To adopt" not in out
        assert "  bm25 off (current)             0.50   1.00    0.00\n" in out
        assert "  result count: not evaluated\n" in out
        assert out.endswith(
            "not enough evidence: no setting beats the current one by "
            "+0.03 MRR with a 95% interval above 0 and no lower hit@5\n"
            + last)
        assert_vocabulary(out)
    assert tree() == before


def test_bm25_unavailable_is_printed_and_nothing_is_applied(
        home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(
        lambda k, bm25, w: "bm25_unavailable" if bm25 else 3))
    write(bench_log(home))
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert "  bm25 off (current)             0.33   1.00    0.00\n" in out
    assert "bm25 on, weight" not in out
    assert "  bm25 on: not evaluated (bm25 replay unavailable: the index " \
           "is too large to replay without a stored corpus)\n" in out
    assert out.endswith("no change: current settings stay\n")
    assert tree() == before
    assert_vocabulary(out)


def test_queries_holding_abs_are_excluded_and_never_replayed(
        home, capsys, monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    logs = bench_log(home, sessions=14, per_session=5)     # 70 queries
    n = 0
    for log in logs[:3]:
        for ev in log.events:
            if ev["type"] == "search":
                ev["query"] = "<abs> " + ev["query"]
                n += 1
            elif ev["type"] == "tool" and ev["tool"] == "Bash":
                seg = ev["bash"]["segments"][0]
                seg["pattern"] = "<abs> " + seg["pattern"]
    # and two whose target is gone
    for k in (68, 69):
        (Path(home.main_path) / target(k)).unlink()
    write(logs)
    rc, out, err = run(capsys)
    assert rc == 0
    assert n == 15
    assert out.startswith(
        "code-search tune: 53 queries from 11 sessions (2 dropped: target "
        "no longer exists; 15 excluded: query holds <abs>)\n")
    assert fake.calls and not any("<abs>" in q for q, *_ in fake.calls)
    assert len({q for q, *_ in fake.calls}) == 53


def test_days_limits_the_log_that_is_read(home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))               # dated 2026-12-01
    rc, out, _ = run(capsys, "--days", "1")
    assert rc == 0 and "not enough data: 0 of 50 queries" in out
    rc, out, _ = run(capsys, "--days", "3650")
    assert rc == 0 and "60 queries from 12 sessions" in out
    before = tree()
    for days in ("0", "-3", "3651", "99999999999999999999"):
        for flag in ([], ["--apply"], ["--reset"]):
            assert run(capsys, "--days", days, *flag) == (
                2, "", "code-search tune: --days must be between 1 and "
                       "3650\n")
    assert tree() == before


# ---- --apply and --reset --------------------------------------------------------
def other_family(home):
    """A second enabled family whose entry must never change."""
    repo = make_repo(Path(home.main_path).parent, name="zqcanaryother")
    reg = registry.enable(repo, bm25=True)
    return reg, json.dumps(family(reg), sort_keys=True)


def test_apply_writes_the_keys_of_the_spec_and_prints_previous_values(
        home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))
    other, other_before = other_family(home)
    log_before = paths.usage_log_path().read_bytes()
    reindexed = []
    monkeypatch.setattr(client, "request", lambda payload, timeout=30.0:
                        reindexed.append(payload) or {"ok": True})
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert out == PROPOSAL + (
        "applied: bm25 off -> on, weight 1.0 -> 1.0; previous values saved "
        "in the registry\n"
        "reindex queued: the BM25 corpus is built from the index, nothing "
        "is embedded again\n"
        "To undo: code-search tune --reset\n")
    fam = family(home)
    assert set(fam) == {"main_path", "enabled_at", "bm25", "worktrees",
                        "search"}
    assert fam["bm25"] is True
    assert set(fam["search"]) == {"bm25_weight", "tuned"}
    assert fam["search"]["bm25_weight"] == 1.0
    tuned = fam["search"]["tuned"]
    assert set(tuned) == {"at", "queries", "mrr_before", "mrr_after",
                          "previous"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", tuned["at"])
    assert tuned["queries"] == 60
    assert tuned["mrr_before"] == pytest.approx(1 / 3, abs=1e-4)
    assert tuned["mrr_after"] == 1.0
    assert tuned["previous"] == {"bm25": False, "bm25_weight": 1.0}
    # BM25 was turned on: one reindex request, so the corpus gets built
    assert reindexed == [{"cmd": "reindex", "repo": home.main_path}]
    # nothing else moved: the other family, the usage log
    assert json.dumps(family(other), sort_keys=True) == other_before
    assert paths.usage_log_path().read_bytes() == log_before
    r = registry.resolve(Path(home.main_path))
    assert (r.bm25, r.bm25_weight) == (True, 1.0)
    assert_content_free(home, out, err)
    assert_vocabulary(out)


def test_apply_twice_then_reset_leads_back_to_the_values_before_tuning(
        home, capsys, monkeypatch):
    write(bench_log(home))
    monkeypatch.setattr(tune, "_queue_reindex", lambda root: None)
    use(monkeypatch, FakeReplay(helps))
    assert run(capsys, "--apply")[0] == 0
    first = family(home)
    # the same evidence again: the applied setting is now the current one,
    # nothing beats it, nothing is written
    rc, out, _ = run(capsys, "--apply")
    assert rc == 0
    assert "  bm25 on, weight 1.0 (current)" in out
    assert out.endswith("no change: current settings stay\n")
    assert family(home) == first
    # other evidence: weight 2.0 now wins over the applied weight 1.0
    use(monkeypatch, FakeReplay(
        lambda k, bm25, w: 1 if bm25 and w == 2.0 else 3))
    rc, out, _ = run(capsys, "--apply")
    assert rc == 0
    assert "applied: bm25 on -> on, weight 1.0 -> 2.0; the values from " \
           "before tuning stay saved in the registry\n" in out
    fam = family(home)
    assert (fam["bm25"], fam["search"]["bm25_weight"]) == (True, 2.0)
    assert fam["search"]["tuned"]["previous"] == {"bm25": False,
                                                  "bm25_weight": 1.0}
    assert_vocabulary(out)
    # reset: back to what the repo had before the first apply
    other, other_before = other_family(home)
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out == ("reset: bm25 on -> off, weight 2.0 -> 1.0; tuned "
                   "settings removed from the registry\n")
    fam = family(home)
    assert set(fam) == {"main_path", "enabled_at", "bm25", "worktrees"}
    assert fam["bm25"] is False
    r = registry.resolve(Path(home.main_path))
    assert (r.bm25, r.bm25_weight) == (False, 1.0)
    assert json.dumps(family(other), sort_keys=True) == other_before
    assert_vocabulary(out)
    # a second reset has nothing to do and writes nothing
    before = tree()
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out == ("code-search tune: nothing to reset, no tuned settings "
                   "for this repo\n")
    assert tree() == before


def test_reset_keeps_bm25_of_a_repo_enabled_with_bm25(home, capsys,
                                                      monkeypatch):
    registry.enable(Path(home.main_path), bm25=True)
    write(bench_log(home))
    queued = []
    monkeypatch.setattr(tune, "_queue_reindex", queued.append)
    # BM25 off clearly wins here
    use(monkeypatch, FakeReplay(lambda k, bm25, w: 3 if bm25 else 1))
    rc, out, _ = run(capsys, "--apply")
    assert rc == 0
    assert "  bm25 on, weight 1.0 (current)" in out
    assert "  bm25 off                       1.00   1.00    1.00   <- winner" \
        in out
    assert "applied: bm25 on -> off, weight 1.0 -> 1.0; previous" in out
    assert family(home)["bm25"] is False and queued == []
    rc, out, _ = run(capsys, "--reset")
    assert out.startswith("reset: bm25 off -> on, weight 1.0 -> 1.0; ")
    assert family(home)["bm25"] is True and "search" not in family(home)
    assert len(queued) == 1               # the corpus has to catch up


def test_reset_needs_no_log_and_no_daemon(home, capsys, monkeypatch):
    monkeypatch.setattr(usagelog, "read_events", lambda *a: pytest.fail(
        "reset must not read the log"))
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: pytest.fail(
        "reset must not replay"))
    registry.set_search_settings(Path(home.main_path), True, 2.0, {
        "at": "2026-12-01T10:00:00Z", "queries": 60, "mrr_before": 0.3,
        "mrr_after": 0.6, "previous": {"bm25": False, "bm25_weight": 1.0}})
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out.startswith("reset: bm25 on -> off, weight 2.0 -> 1.0; ")
    assert not paths.socket_path().exists()


@pytest.mark.parametrize("search", [
    "zqcanary", [], {}, {"tuned": "zqcanary"}, {"tuned": {}},
    {"bm25_weight": 2.0, "tuned": {"previous": "zqcanary"}},
    {"bm25_weight": 2.0, "tuned": {"previous": {"bm25": "zqcanary",
                                                "bm25_weight": 1.0}}},
    {"bm25_weight": 2.0, "tuned": {"previous": {"bm25": False,
                                                "bm25_weight": "zq"}}},
    {"bm25_weight": 2.0, "tuned": {"previous": {"bm25": False,
                                                "bm25_weight": -1}}},
    {"bm25_weight": 2.0, "tuned": {"previous": {"bm25": 1,
                                                "bm25_weight": 1.0}}}])
def test_damaged_tuning_record_is_never_put_back_into_use(
        home, capsys, monkeypatch, search):
    """A saved value of the wrong type is not restored by --reset and not
    carried on by --apply, and the output says the record was unreadable."""
    monkeypatch.setattr(tune, "_queue_reindex", lambda root: None)
    reg = registry.load()
    reg["repos"][home.family_id].update(bm25=True, search=search)
    registry.save(reg)
    damaged = paths.registry_path().read_bytes()
    weight = registry.resolve(Path(home.main_path)).bm25_weight
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out == ("reset: the saved values were unreadable; bm25 stays on, "
                   "weight %s -> 1.0; tuned settings removed from the "
                   "registry\n" % ("2.0" if weight == 2.0 else "1.0"))
    fam = family(home)
    assert fam["bm25"] is True and "search" not in fam
    assert_content_free(home, out, err)
    assert_vocabulary(out)
    # --apply over the damaged record: `previous` is what was in effect
    paths.registry_path().write_bytes(damaged)
    write(bench_log(home))
    use(monkeypatch, FakeReplay(lambda k, bm25, w: 3 if bm25 else 1))
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert "applied: bm25 on -> off, weight %s -> 1.0; previous values " \
           "saved in the registry\n" % _w(weight) in out
    assert family(home)["search"]["tuned"]["previous"] == {
        "bm25": True, "bm25_weight": weight}
    assert_content_free(home, out, err)


def _w(weight):
    return "2.0" if weight == 2.0 else "1.0"


@pytest.mark.parametrize("bm25", ["zqcanary", 1, None, ["x"]])
def test_a_bm25_flag_that_is_not_a_boolean_counts_as_off(home, capsys,
                                                         monkeypatch, bm25):
    reg = registry.load()
    reg["repos"][home.family_id]["bm25"] = bm25
    registry.save(reg)
    write(bench_log(home))
    use(monkeypatch, FakeReplay(lambda k, b, w: 2))
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert "  bm25 off (current) " in out
    assert_content_free(home, out, err)


def test_apply_and_reset_cannot_be_combined(home, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["tune", "--apply", "--reset"])
    assert e.value.code == 2
    assert "search" not in family(home)


# ---- daemon ----------------------------------------------------------------------
class FakeDaemon:
    """Answers ping, replay and reindex on the home's socket. Replay puts
    the target at rank 1 with BM25 and rank 3 without, after `warming`
    answers that say "warming" first."""

    def __init__(self, warming=0, status=None):
        self.requests = []
        self.warming = warming
        self.status = status
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        paths.ensure_home()
        self.srv.bind(str(paths.socket_path()))
        self.srv.listen(16)
        threading.Thread(target=self._serve, daemon=True).start()

    def _answer(self, req):
        if req["cmd"] in ("ping", "reindex"):
            return {"ok": True}
        if req["cmd"] != "replay":
            return {"ok": False, "error": "zqcanary unexpected"}
        if self.warming:
            self.warming -= 1
            return {"ok": False, "status": "warming"}
        if self.status:
            return {"ok": False, "status": self.status,
                    "error": "zqcanary error text"}
        k = int(re.search(r"(\d+)$", req["query"]).group(1))
        return {"ok": True,
                "candidates": cands(target(k), 1 if req["use_bm25"] else 3)}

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
                conn.sendall(json.dumps(self._answer(req)).encode() + b"\n")

    def close(self):
        self.srv.close()
        os.unlink(paths.socket_path())


def test_tune_through_the_daemon_socket(home, capsys, monkeypatch):
    monkeypatch.setattr(tune.time, "sleep", lambda s: None)
    write(bench_log(home))
    d = FakeDaemon(warming=2)             # the model is still loading
    try:
        rc, out, err = run(capsys)
        assert (rc, err) == (0, "")
        assert out == PROPOSAL \
            + "Nothing changed. To adopt: code-search tune --apply\n"
        replays = [r for r in d.requests if r["cmd"] == "replay"]
        assert len(replays) == 4 * 60 + 2
        assert all(r["repo"] == home.main_path and r["n_results"] == 5
                   and r["all_files"] is False for r in replays)
        assert {(r["use_bm25"], r["bm25_weight"]) for r in replays} == {
            (False, 1.0), (True, 0.5), (True, 1.0), (True, 2.0)}
        assert {r["cmd"] for r in d.requests} == {"ping", "replay"}
        # --apply asks the same daemon for the reindex
        rc, out, err = run(capsys, "--apply")
        assert rc == 0 and "reindex queued: " in out
        assert d.requests[-1] == {"cmd": "reindex", "repo": home.main_path}
        assert_content_free(home, out, err)
    finally:
        d.close()


@pytest.mark.parametrize("status", ["empty", "index_error", "zqcanary"])
def test_replay_that_fails_changes_nothing(home, capsys, status):
    write(bench_log(home))
    d = FakeDaemon(status=status)
    try:
        before = tree()
        rc, out, err = run(capsys, "--apply")
        assert (rc, out) == (1, "")
        assert err == ("code-search tune: replay failed, the index of this "
                       "directory is not ready. Run a search in this repo, "
                       "then try again.\n")
        assert tree() == before
    finally:
        d.close()


def test_replay_stops_at_the_first_request_that_gets_no_answer(
        home, capsys, monkeypatch):
    write(bench_log(home))
    sent = []

    def request(payload, timeout=30.0):
        sent.append((payload["cmd"], timeout))
        if payload["cmd"] == "ping":
            return {"ok": True}
        raise client.DaemonUnavailable("zqcanary timed out")
    monkeypatch.setattr(client, "request", request)
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, out) == (1, "")
    assert err == ("code-search tune: replay stopped, the search daemon did "
                   "not answer in time. Nothing changed.\n")
    # one ping, one replay with the 120 s request timeout, then no more
    assert [c for c, _t in sent] == ["ping", "replay"]
    assert 119 < sent[1][1] <= 120
    assert tree() == before


class Clock:
    """Stands in for the time module: every replay request takes 100 s."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


def test_replay_has_one_deadline_for_the_whole_run(home, capsys,
                                                   monkeypatch):
    write(bench_log(home))
    clock = Clock()
    monkeypatch.setattr(tune, "time", clock)
    timeouts = []

    def request(payload, timeout=30.0):
        if payload["cmd"] == "replay":
            timeouts.append(timeout)
            clock.now += 110
            return {"ok": True, "candidates": []}
        return {"ok": True}
    monkeypatch.setattr(client, "request", request)
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, out) == (1, "")
    assert err == ("code-search tune: replay stopped, it did not finish "
                   "within 600 seconds. Nothing changed. Try a smaller "
                   "--days.\n")
    # six requests fit; the last one may only use the time that is left
    assert timeouts == [120.0, 120.0, 120.0, 120.0, 120.0, 50.0]
    assert tree() == before
    assert_vocabulary(err)


def test_warming_is_waited_for_only_so_long(home, capsys, monkeypatch):
    write(bench_log(home))
    clock = Clock()
    monkeypatch.setattr(tune, "time", clock)
    n = []

    def request(payload, timeout=30.0):
        n.append(payload["cmd"])
        return {"ok": True} if payload["cmd"] == "ping" \
            else {"ok": False, "status": "warming"}
    monkeypatch.setattr(client, "request", request)
    rc, out, err = run(capsys)
    assert (rc, out) == (1, "")
    assert err.startswith("code-search tune: replay failed, the index of "
                          "this directory is not ready.")
    assert n.count("replay") == 151       # 300 s of warm-up, 2 s apart


@pytest.mark.parametrize("answer", [
    "zqcanary", ["zqcanary"], None, 7, {"ok": True},
    {"ok": True, "candidates": "zqcanary"},
    {"ok": True, "candidates": {"zqcanary": 1}}])
def test_unusable_daemon_answers(home, capsys, monkeypatch, answer):
    write(bench_log(home))
    sent = []

    def request(payload, timeout=30.0):
        sent.append(payload["cmd"])
        return {"ok": True} if payload["cmd"] == "ping" else answer
    monkeypatch.setattr(client, "request", request)
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, out) == (1, "")
    assert err == ("code-search tune: replay failed, the search daemon gave "
                   "no usable answer. Nothing changed.\n")
    assert sent == ["ping", "replay"] and tree() == before


def test_bm25_unavailable_from_the_daemon(home, capsys):
    write(bench_log(home))

    class Capped(FakeDaemon):
        def _answer(self, req):
            if req["cmd"] == "replay" and req["use_bm25"]:
                return {"ok": False, "status": "bm25_unavailable"}
            return super()._answer(req)
    d = Capped()
    try:
        rc, out, err = run(capsys, "--apply")
        assert (rc, err) == (0, "")
        assert "bm25 on: not evaluated (bm25 replay unavailable" in out
        assert out.endswith("no change: current settings stay\n")
        assert "search" not in family(home)
    finally:
        d.close()


def test_daemon_down_is_said_and_no_daemon_is_started(home, capsys):
    # (the fixture fails the test if anything calls client.ensure_daemon)
    write(bench_log(home))
    before = tree()
    for argv in ([], ["--apply"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, out) == (1, "")
        assert err == ("code-search tune: the search daemon is not running, "
                       "so nothing was replayed. Run a search in this repo, "
                       "then try again.\n")
    assert tree() == before
    assert not paths.socket_path().exists() and not paths.pid_path().exists()
    assert_vocabulary(err)


def test_apply_when_the_daemon_went_away_says_how_the_corpus_gets_built(
        home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert "the BM25 corpus is built at the next index run (code-search " \
           "reindex)\n" in out
    assert family(home)["bm25"] is True
    assert_vocabulary(out)


# ---- output contract ---------------------------------------------------------------
@pytest.mark.parametrize("answer", [
    "zqcanary", ["zqcanary", 7, None], {"zqcanary": 1}, 7,
    [{"path": ["zqcanary"], "returned": "zqcanary", "rank": "zqcanary"}],
    [{"path": "zqcanarydir/other.py", "returned": True, "rank": 1}]])
def test_hostile_replay_answers_stay_out_of_the_output(home, capsys,
                                                       monkeypatch, answer):
    monkeypatch.setattr(tune, "_daemon_replay",
                        lambda root: lambda *a: answer)
    write(bench_log(home))
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert rc in (0, 1)
    assert_content_free(home, out, err)
    assert_vocabulary(out + err)
    assert tree() == before


def test_canaries_are_in_the_log_but_never_in_the_output(home, capsys,
                                                         monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    monkeypatch.setattr(tune, "_queue_reindex", lambda root: None)
    write(bench_log(home))
    raw = paths.usage_log_path().read_text()
    for needle in ("zqcanaryquery", target(3), home.repo_id, home.family_id,
                   "zqcanarysession", "zqcanaryprompt"):
        assert needle in raw, needle
    for argv in ([], ["--apply"], ["--apply"], ["--reset"], ["--reset"],
                 ["--days", "1"]):
        rc, out, err = run(capsys, *argv)
        assert rc == 0, argv
        assert_content_free(home, out, err)
        assert_vocabulary(out + err)


def test_corrupt_log_lines_do_not_reach_the_output(home, capsys,
                                                   monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))
    with open(paths.usage_log_path(), "ab") as f:
        f.write(b'{"v": 2, "type": "search", "query": "zqcanary\n')
        f.write(b"\x00\x01 zqcanarybinary \xff\xfe\n")
        f.write(json.dumps({
            "v": 2, "type": "search", "ts": "2026-12-01T10:00:00.000Z",
            "repo_id": home.repo_id, "family_id": home.family_id,
            "status": "ok", "query": {"zqcanary": 1},
            "settings": "zqcanary", "candidates": "zqcanary"}).encode()
            + b"\n")
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert "60 queries from 12 sessions" in out
    assert_content_free(home, out, err)


@pytest.mark.parametrize("argv", [[], ["--apply"], ["--reset"]])
def test_any_exception_prints_one_fixed_sentence(home, capsys, monkeypatch,
                                                 argv):
    write(bench_log(home))

    def boom(*args, **kwargs):
        raise RuntimeError("zqcanaryquery %s" % target(1))
    monkeypatch.setattr(tune, "build_benchmark", boom)
    monkeypatch.setattr(tune, "_reset", boom)
    before = tree()
    rc, out, err = run(capsys, *argv)
    assert (rc, out) == (1, "")
    assert err == "code-search tune: internal error, no result produced\n"
    assert tree() == before


def test_a_module_that_fails_to_load_is_the_fixed_sentence(home, capsys,
                                                           monkeypatch):
    import subprocess
    import sys
    assert cli.TUNE_INTERNAL_ERROR == tune.INTERNAL_ERROR
    import engine
    monkeypatch.setitem(sys.modules, "engine.tune", None)
    monkeypatch.delattr(engine, "tune")
    rc, out, err = run(capsys)
    assert (rc, out) == (1, "")
    assert err == "code-search tune: internal error, no result produced\n"
    # and no other command loads it
    r = subprocess.run(
        [sys.executable, "-c", "import sys, engine.cli; "
         "sys.exit('engine.tune' in sys.modules)"],
        cwd=Path(cli.__file__).resolve().parents[1])
    assert r.returncode == 0


# ---- single-field mutation fuzz ----------------------------------------------------
DELETED = object()
HOSTILE = ("zqcanaryvalue", "<abs> zqcanary", "", 7, -1, None, True,
           ["zqcanary"], {"zqcanary": 1}, 10 ** 30, float("nan"),
           "\x1b[31mzqcanary\nzqcanary\x1b[0m", "9999-12-31T23:59:59.000Z",
           "0001-01-01T00:00:00.000Z", DELETED)


def _field_paths(node, prefix=()):
    """Every key path of a JSON object; a list is entered through its first
    element."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.append(prefix + (k,))
            out.extend(_field_paths(v, prefix + (k,)))
    elif isinstance(node, list) and node:
        out.extend(_field_paths(node[0], prefix + (0,)))
    return out


def _mutated(ev, path, value):
    ev = json.loads(json.dumps(ev))
    node = ev
    for k in path[:-1]:
        if isinstance(node, list):
            if not node:
                return ev
            node = node[0]
        else:
            node = node.get(k)
        if not isinstance(node, (dict, list)):
            return ev
    if isinstance(node, dict):
        if value is DELETED:
            node.pop(path[-1], None)
        else:
            node[path[-1]] = value
    return ev


def _fuzz_cases():
    reg = registry.Resolved("f" * 16, "r" * 16, True, True, "/x", False,
                            "r" * 16)
    events = [ev for log in bench_log(reg, 1, 1) for ev in log.events]
    cases = []
    for i, ev in enumerate(events):
        for path in _field_paths(ev):
            cases.append((i, path))
    return cases


@pytest.mark.parametrize("which, path", _fuzz_cases(),
                         ids=lambda v: ".".join(map(str, v))
                         if isinstance(v, tuple) else str(v))
def test_one_mutated_field_never_reaches_the_output(home, capsys,
                                                    monkeypatch, which, path):
    """Every field of every event type, set to each hostile value in every
    event of that kind: `tune` still prints a result made of fixed words and
    numbers only, on stdout and stderr, and changes nothing."""
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: (
        lambda q, a, b, w: cands("zqcanarydir/fuzz.py", 1 if b else 3)))
    logs = bench_log(home)
    per_log = len(logs[0].events)
    paths.ensure_home()
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    registry_before = paths.registry_path().read_bytes()
    for value in HOSTILE:
        lines = []
        for log in logs:
            assert len(log.events) == per_log
            for i, ev in enumerate(log.events):
                # the same event of every task, in every session
                if (i - 1) % 4 == (which - 1) % 4 and (i == 0) == (which == 0):
                    ev = _mutated(ev, path, value)
                lines.append(json.dumps(ev))
        paths.usage_log_path().write_text("\n".join(lines) + "\n")
        rc, out, err = run(capsys)
        assert (rc, err) == (0, ""), (value, out, err)
        assert out.startswith("code-search tune: ")
        assert_content_free(home, out, err)
        assert_vocabulary(out)
        assert paths.registry_path().read_bytes() == registry_before


def test_outside_a_repo_and_in_a_repo_that_is_not_enabled(home, capsys,
                                                          monkeypatch):
    base = Path(home.main_path).parent
    monkeypatch.chdir(base)
    assert run(capsys) == (1, "", "not a git repository\n")
    monkeypatch.chdir(make_repo(base, name="plain"))
    for argv in ([], ["--apply"], ["--reset"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, out) == (1, "")
        assert err == ("code-search is not enabled for this repo.\n"
                       "Run: code-search enable\n")


def test_allowed_words_come_only_from_the_templates():
    assert "zqcanary" not in tune.ALLOWED_WORDS
    for word in ("bm", "weight", "winner", "MRR", "hit", "abs", "reset"):
        assert word in tune.ALLOWED_WORDS
    for word in ("path", "file", "repository_name", "id"):
        assert word not in tune.ALLOWED_WORDS
    assert (tune.MIN_QUERIES, tune.MIN_SESSIONS, tune.MIN_MRR_GAIN,
            tune.BOOTSTRAP_N) == (50, 10, 0.03, 1000)
    assert insights.ABS_MARK == "<abs>"
