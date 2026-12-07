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
from tests.engine.test_repoident import _git, make_repo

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


def bench_log(reg, sessions=20, per_session=3, hits=False, setting=None):
    """`sessions` sessions with `per_session` episodes each: a search that
    returns one file, then the first edit in another file (the target).
    `hits`: the search returns the target itself. `setting`: the (bm25,
    weight) each search is logged under, default BM25 off."""
    logs = []
    k = 0
    for s in range(sessions):
        log = Log(session="zqcanarysession-%04d" % s, repo=reg.repo_id,
                  family=reg.family_id)
        log.session_start(0)
        for i in range(per_session):
            at = 1000 * (i + 1)
            log.prompt(at, "zqcanaryprompt-%d-%d" % (s, i))
            rec = log.search(at + 10, query(k),
                             [(target(k), 1, 30)] if hits else OTHER)
            if setting is not None:
                rec["settings"].update(use_bm25=setting[0],
                                       bm25_active=setting[0],
                                       bm25_weight=setting[1])
            log.edit(at + 300, target(k), 3, 4)
            k += 1
        logs.append(log)
    return logs


def rewrite(logs):
    """Replace the usage log: what was searched since a change of settings."""
    paths.usage_log_path().unlink()
    write(logs)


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
                       str(paths.home()).lower(), "findthing"):
            assert needle not in text, needle
        assert not re.search(r"target\d", text)   # the fixture's file names


def assert_vocabulary(text):
    words = {w for w in re.split(r"[^A-Za-z]+", re.sub(r"[0-9]", "", text))
             if w}
    assert words <= tune.ALLOWED_WORDS, sorted(words - tune.ALLOWED_WORDS)


# ---- the benchmark (5.2) ----------------------------------------------------
OFF = (False, 1.0)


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
    items, counts = tune.build_benchmark(eps, home.family_id, root, OFF)
    assert counts == {"dropped": 1, "excluded": 1, "other": 0, "capped": 0}
    assert [(it["query"], sorted(it["targets"])) for it in items] == [
        ("alpha", [target(2)]), ("beta", [target(3), target(4)]),
        ("gamma", [target(6)]), ("alpha", [target(10)])]
    assert [it["episode"] for it in items] == [0, 1, 2, 8]
    assert {it["session_id"] for it in items} == {"sess-1"}
    assert all(it["all_files"] is False for it in items)
    # another family's episodes are not in this benchmark
    assert tune.build_benchmark(eps, "f" * 16, root, OFF) == ([], dict(
        counts, dropped=0, excluded=0))


def test_benchmark_all_files_is_part_of_the_item(home):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i, all_files in enumerate((False, True, True)):
        log.prompt(1000 * i, "P%d" % i)
        rec = log.search(1000 * i + 10, "alpha", OTHER)
        rec["settings"]["all_files"] = all_files
        log.edit(1000 * i + 30, target(1), 1, 2)
    items, _ = tune.build_benchmark(episodes(log), home.family_id,
                                    home.main_path, OFF)
    assert [it["all_files"] for it in items] == [False, True]


def test_benchmark_never_looks_outside_the_repo(home):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i, path in enumerate(("/etc/hosts", "../zqcanaryrepo/main/a.py")):
        log.prompt(1000 * i, "P%d" % i)
        log.search(1000 * i + 10, "alpha %d" % i, OTHER)
        log.edit(1000 * i + 30, path, 1, 2)
    items, counts = tune.build_benchmark(episodes(log), home.family_id,
                                         home.main_path, OFF)
    assert (items, counts["dropped"]) == ([], 2)


def _logged(log, at, name, chunks, setting=None, then=None):
    """One episode: a search logged under `setting`, then an edit."""
    log.prompt(at, "P%d" % at)
    rec = log.search(at + 10, name, chunks)
    if setting is not None:
        rec["settings"].update(setting)
    log.edit(at + 30, then, 1, 2)
    return rec


ON = {"use_bm25": True, "bm25_active": True, "bm25_weight": 1.0}


def test_only_searches_made_under_the_current_settings_are_kept(home):
    """A target the logged search returned favours the setting that was
    live then; a target it did not return is in the log only because that
    setting missed. Either way the item says nothing fair about another
    setting, so both are left out unless that setting is the current one."""
    log = Log(repo=home.repo_id, family=home.family_id)
    hit = lambda k: [(target(k), 1, 30)]
    _logged(log, 0, "hit off", hit(1), None, target(1))
    _logged(log, 1000, "hit on", hit(2), ON, target(2))
    _logged(log, 2000, "hit on heavy", hit(3), dict(ON, bm25_weight=2.0),
            target(3))
    # asked for with --bm25 in a repo without a corpus: a semantic search
    _logged(log, 3000, "hit flag only", hit(4),
            dict(ON, bm25_active=False), target(4))
    _logged(log, 4000, "miss on", OTHER, ON, target(5))
    _logged(log, 5000, "miss off", OTHER, None, target(6))
    # a record that does not say what ran counts as BM25 off (spec 5.2)
    rec = _logged(log, 6000, "hit unsaid", hit(7), None, target(7))
    del rec["settings"]["bm25_active"], rec["settings"]["use_bm25"]
    _logged(log, 6500, "miss odd", OTHER,
            {"use_bm25": True, "bm25_active": "zq"}, target(10))
    # BM25 was fused with a weight that cannot be read: no setting matches
    _logged(log, 7000, "hit bad weight", hit(8),
            dict(ON, bm25_weight=10 ** 400), target(8))
    # credited by an open instead of the first edit: the same rule
    log.prompt(8000, "open")
    log.search(8010, "open on", hit(9))["settings"].update(ON)
    log.read(8020, target(9))
    eps = episodes(log)

    def kept(incumbent):
        items, counts = tune.build_benchmark(eps, home.family_id,
                                             home.main_path, incumbent)
        assert all(it["from_results"] is it["query"].startswith(("hit",
                                                                 "open"))
                   for it in items)
        return [it["query"] for it in items], counts["other"]
    assert kept((False, 1.0)) == (
        ["hit off", "hit flag only", "miss off", "hit unsaid", "miss odd"],
        5)
    assert kept((True, 1.0)) == (["hit on", "miss on", "open on"], 7)
    assert kept((True, 2.0)) == (["hit on heavy"], 9)
    assert kept((True, 0.5)) == ([], 10)
    # with BM25 off the stored weight plays no part
    assert kept((False, 2.0)) == kept((False, 1.0))


def test_queries_the_daemon_would_refuse_and_created_targets_are_excluded(
        home):
    log = Log(repo=home.repo_id, family=home.family_id)
    _logged(log, 0, "fine", OTHER, None, target(1))
    _logged(log, 1000, "q" * 4096, OTHER, None, target(2))    # the limit
    _logged(log, 2000, "q" * 4097, OTHER, None, target(3))
    _logged(log, 3000, "   ", OTHER, None, target(4))
    _logged(log, 4000, "", OTHER, None, target(5))
    # the first edit created the target: no search could have returned it
    log.prompt(5000, "new")
    log.search(5010, "made new", OTHER)
    log.edit(5030, target(6), created=True, tool="Write")
    items, counts = tune.build_benchmark(episodes(log), home.family_id,
                                         home.main_path, OFF)
    assert [len(it["query"]) for it in items] == [4, 4096]
    assert counts == {"dropped": 0, "excluded": 4, "other": 0, "capped": 0}


def test_only_the_newest_items_are_kept(home, monkeypatch):
    monkeypatch.setattr(tune, "MAX_ITEMS", 4)
    log = Log(repo=home.repo_id, family=home.family_id)
    for i in range(7):
        _logged(log, 1000 * i, "alpha %d" % i, OTHER, None, target(i))
    items, counts = tune.build_benchmark(episodes(log), home.family_id,
                                         home.main_path, OFF)
    assert [it["query"] for it in items] == ["alpha %d" % i
                                             for i in (3, 4, 5, 6)]
    assert counts["capped"] == 3


# ---- scoring (5.3) --------------------------------------------------------------
def items_for(n, session=lambda i: i):
    """n items, each in a session of its own unless `session` says more."""
    return [{"query": "q%d" % i, "all_files": False,
             "targets": frozenset({"t.py"}), "episode": i,
             "session_id": "s%d" % session(i),
             "cluster": "s%d" % session(i), "t": float(i),
             "from_results": False} for i in range(n)]


def by_rank(rank):
    """A replay for items_for: rank(i, use_bm25, weight)."""
    def replay(q, all_files, use_bm25, weight):
        r = rank(int(q[1:]), use_bm25, weight)
        return r if isinstance(r, str) else cands("t.py", r)
    return replay


def test_score_of_one_item():
    (item,) = items_for(1)
    # in the list, but not returned
    assert tune.score(item, [{"rank": 6, "path": "t.py",
                              "returned": False}]) == 0.0
    # twice: the first one counts
    assert tune.score(item, [{"rank": 2, "path": "t.py", "returned": True},
                             {"rank": 4, "path": "t.py",
                              "returned": True}]) == 0.5
    assert tune.score(item, cands("t.py", 1)) == 1.0
    assert tune.score(item, cands("t.py", None)) == 0.0
    row = tune._row((True, 2.0), [1.0, 0.0, 0.5, 0.0])
    assert (row["mrr"], row["hit"], row["top1"]) == (0.375, 0.5, 0.25)
    # whatever comes back, nothing raises
    for junk in (["zq", 7, None], [{"rank": "1", "path": "t.py",
                                    "returned": True}],
                 [{"rank": True, "path": "t.py", "returned": True}],
                 [{"rank": 0, "path": "t.py", "returned": True}]):
        assert tune.score(item, junk) == 0.0


def test_every_setting_of_one_query_is_replayed_before_the_next_query():
    """Items outside, settings inside: a reindex in the middle of a run
    cannot put two settings of the same query on different index states."""
    seen = []

    def replay(q, all_files, use_bm25, weight):
        seen.append((q, all_files, use_bm25, weight))
        return cands("t.py", 1)
    assert tune.evaluate(items_for(3), (False, 1.0), replay) is not None
    assert seen[:4] == [("q0", False, False, 1.0), ("q0", False, True, 0.5),
                        ("q0", False, True, 1.0), ("q0", False, True, 2.0)]
    assert [q for q, *_ in seen] == ["q0"] * 4 + ["q1"] * 4 + ["q2"] * 4


def test_a_refused_query_is_skipped_for_every_setting():
    def replay(q, all_files, use_bm25, weight):
        if q == "q7" and use_bm25 and weight == 1.0:
            return tune.SKIPPED
        return cands("t.py", 1 if use_bm25 else 3)
    result = tune.evaluate(items_for(60), (False, 1.0), replay)
    assert result["skipped"] == 1 and len(result["items"]) == 59
    assert "q7" not in [it["query"] for it in result["items"]]
    assert {len(r["rrs"]) for r in result["rows"]} == {59}
    # every query refused: no rows, nothing proposed, nothing raises
    result = tune.evaluate(items_for(60), (False, 1.0),
                           lambda *a: tune.SKIPPED)
    assert (result["rows"], result["winner"], result["skipped"],
            result["items"]) == ([], None, 60, [])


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
    assert row["gain"] > 0.3
    assert tune.bootstrap_ci(items, result["rows"][0]["rrs"], row["rrs"],
                             tune.ALPHA / 3)[0] > 0
    assert row["hit"] < result["rows"][0]["hit"]
    assert row["passes"] is False and result["winner"] is None


def test_bootstrap_resamples_sessions_not_items():
    def rank(i, bm25, w):
        if i < 10:
            return 1 if bm25 else None   # ten items gain a full point
        return 2
    # the ten gains spread over ten sessions: a winner
    spread = tune.evaluate(items_for(60), (False, 1.0), by_rank(rank))
    assert spread["winner"] is not None
    # the same ten gains inside one session (of several episodes): a
    # resample often leaves that session out, the interval reaches 0
    one = items_for(60, session=lambda i: 0 if i < 10 else i)
    assert len({it["episode"] for it in one}) == 60
    packed = tune.evaluate(one, (False, 1.0), by_rank(rank))
    assert packed["winner"] is None
    a, b = packed["rows"][0], packed["rows"][2]
    assert a["mrr"] == spread["rows"][0]["mrr"]
    assert b["gain"] == pytest.approx(spread["rows"][2]["gain"])
    level = tune.ALPHA / 3
    ci = tune.bootstrap_ci(one, a["rrs"], b["rrs"], level)
    assert ci[0] <= 0.0 and spread["rows"][2]["ci"][0] > 0
    # the resampling is seeded: the same input gives the same interval
    assert tune.bootstrap_ci(one, a["rrs"], b["rrs"], level) == ci
    assert spread["rows"][2]["ci"] == tune.bootstrap_ci(
        items_for(60), a["rrs"], b["rrs"], level)


def test_a_search_without_a_session_is_a_cluster_of_its_own(home):
    log = Log(repo=home.repo_id, family=home.family_id)
    for i in range(3):
        log.prompt(1000 * i, "P%d" % i)
        log.search(1000 * i + 10, "alpha %d" % i, OTHER)
        log.edit(1000 * i + 30, target(i), 1, 2)
    eps = episodes(log)
    for ep in eps:
        ep["session_id"] = None
    items, _ = tune.build_benchmark(eps, home.family_id, home.main_path, OFF)
    assert len(items) == 3 and len({it["cluster"] for it in items}) == 3
    # ... and it is no session for the minimum of spec 5.4
    assert tune.n_sessions(items) == 0


def test_the_interval_is_adjusted_for_the_number_of_settings():
    """Three challengers share the 2.5% level: a gain that clears the plain
    2.5th percentile but not the corrected one is no winner."""
    items = items_for(60)

    def rank(i, bm25, w):
        if i < 16:
            return 1 if bm25 else 2    # better with BM25
        if i < 22:
            return 2 if bm25 else 1    # worse with BM25
        return 2
    result = tune.evaluate(items, (False, 1.0), by_rank(rank))
    cur, row = result["rows"][0], result["rows"][2]
    assert result["challengers"] == 3
    plain = tune.bootstrap_ci(items, cur["rrs"], row["rrs"], tune.ALPHA)
    assert plain[0] > 0                      # the uncorrected test passes
    assert row["ci"] == tune.bootstrap_ci(items, cur["rrs"], row["rrs"],
                                          tune.ALPHA / 3)
    assert row["ci"][0] <= 0 < plain[0] and row["ci"][1] >= plain[1]
    assert row["passes"] is False and result["winner"] is None
    # a current weight outside the grid makes four challengers
    assert tune.evaluate(items, (True, 1.5), by_rank(rank))[
        "challengers"] == 4
    # with few sessions the percentiles are too narrow: the interval is
    # widened, less so as sessions are added (Student's t against normal)
    assert tune._widening(20, tune.ALPHA / 3) == pytest.approx(1.125, abs=1e-3)
    assert tune._widening(100, tune.ALPHA / 3) == pytest.approx(1.022,
                                                                abs=1e-3)
    assert tune._widening(1, 0.01) == 1.0


def test_the_gain_must_hold_without_the_largest_session(monkeypatch):
    # session 0 holds 20 of 60 items and all of the net gain
    items = items_for(60, session=lambda i: 0 if i < 20 else i)

    def rank(i, bm25, w):
        if i < 20:
            return 1 if bm25 else 2
        if i < 40:
            return (1 if bm25 else 2) if i % 2 else (2 if bm25 else 1)
        return 2
    cur = [1.0 / rank(i, False, 1.0) for i in range(60)]
    new = [1.0 / rank(i, True, 1.0) for i in range(60)]
    assert tune._gain_without_largest(items, cur, new) == 0.0
    # even with an interval that would pass, such a gain is no winner
    monkeypatch.setattr(tune, "bootstrap_ci", lambda *a: (0.1, 0.2))
    result = tune.evaluate(items, (False, 1.0), by_rank(rank))
    assert result["rows"][2]["gain"] > 0.1
    assert result["winner"] is None
    # the same gains with the big session split up: the rule lets it pass
    spread = tune.evaluate(items_for(60), (False, 1.0), by_rank(rank))
    assert spread["winner"] is not None


def test_evidence_gap():
    assert tune.evidence_gap(items_for(49)) == "short"
    assert tune.evidence_gap(items_for(60, session=lambda i: i % 19)) \
        == "short"
    assert tune.evidence_gap(items_for(60, session=lambda i: i % 20)) is None
    # one session with 24 of 60 items (40%) is the most that is allowed
    assert tune.evidence_gap(
        items_for(60, session=lambda i: 0 if i < 24 else i)) is None
    assert tune.evidence_gap(
        items_for(60, session=lambda i: 0 if i < 25 else i)) == "dominant"


def test_noise_rarely_proposes_a_winner():
    """All four settings drawn from one distribution, with a session effect
    of its own per setting (the hard case for a clustered test): over 300
    seeded benchmarks at the minimum size, at most 3% propose a winner."""
    import random
    runs, proposed = 300, 0
    for seed in range(runs):
        rng = random.Random(seed)
        items = items_for(60, session=lambda i: i % 20)
        table = {}
        for config in [(False, 1.0)] + [(True, w) for w in tune.WEIGHTS]:
            mood = [rng.uniform(-0.2, 0.2) for _ in range(20)]
            for i in range(60):
                p = 0.5 + mood[i % 20]
                table[i, config] = rng.choice((1, 2, 3)) \
                    if rng.random() < p else None
        result = tune.evaluate(
            items, (False, 1.0),
            lambda q, a, b, w: cands("t.py", table[int(q[1:]), (b, w)]))
        proposed += result["winner"] is not None
    assert proposed <= 0.03 * runs, proposed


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
    write(bench_log(home, sessions=24, per_session=2))     # 48 queries
    before = tree()
    for argv in ([], ["--apply"]):
        rc, out, err = run(capsys, *argv)
        assert (rc, err) == (0, "")
        assert out == (
            "code-search tune: not enough data: 48 of 50 queries, 24 of 20 "
            "sessions (0 dropped: target no longer exists; 0 excluded: "
            "query not replayable as stored, or target created by the "
            "edit)\n" + LEFT_OUT + "Nothing changed.\n")
    assert fake.calls == [] and tree() == before
    assert "search" not in family(home)


def test_sessions_are_counted_by_distinct_session_id(home, capsys,
                                                     monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    write(bench_log(home, sessions=19, per_session=4))     # 76 queries
    rc, out, err = run(capsys, "--apply")
    assert rc == 0
    assert "not enough data: 76 of 50 queries, 19 of 20 sessions" in out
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
    assert "not enough data: 0 of 50 queries, 0 of 20 sessions" in out
    # the read path made no file and no directory (not even a lock file)
    assert listing() == before


# ---- the command: proposal only -----------------------------------------------
LEFT_OUT = ("  0 searches left out: made under different settings\n"
            "  0 older queries left out: only the newest 300 are replayed\n")
PROPOSAL = """\
code-search tune: 60 queries from 20 sessions (0 dropped: target no longer exists; 0 excluded: query not replayable as stored, or target created by the edit)
  0 searches left out: made under different settings
  0 older queries left out: only the newest 300 are replayed
note: every query here ran under the current settings: 0 are scored on a target those settings returned, which favours them; 60 on a target edited after a search that did not return it, which counts against them
note: every setting was replayed against the index as it is today, not as it was when each search ran; files changed since then can move a row, and not every setting by the same amount

  setting                        MRR    hit@5   top1
  bm25 off (current)             0.33   1.00    0.00
  bm25 on, weight 0.5            1.00   1.00    1.00
  bm25 on, weight 1.0            1.00   1.00    1.00   <- winner (+0.67 MRR, interval +0.67 to +0.67, adjusted for 3 settings)
  bm25 on, weight 2.0            1.00   1.00    1.00
  result count: not evaluated
  chunk merging, chunk size: not tunable by replay in this release

note: the winner is the best of 3 settings compared with the current one; the interval is widened to allow for that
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
            "+0.03 MRR with an adjusted interval above 0, no lower hit@5, "
            "and a gain that holds without the largest session\n" + last)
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
    # nothing was compared, so no sentence about a setting not winning
    assert out.endswith("\n\nnothing compared: keyword replay was not "
                        "available\nno change: current settings stay\n")
    assert "not enough evidence" not in out
    assert tree() == before
    assert_vocabulary(out)


def test_queries_holding_abs_are_excluded_and_never_replayed(
        home, capsys, monkeypatch):
    fake = use(monkeypatch, FakeReplay(helps))
    logs = bench_log(home, sessions=25, per_session=3)     # 75 queries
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
    for k in (73, 74):
        (Path(home.main_path) / target(k)).unlink()
    write(logs)
    rc, out, err = run(capsys)
    assert rc == 0
    assert n == 9
    assert out.startswith(
        "code-search tune: 64 queries from 22 sessions (2 dropped: target "
        "no longer exists; 9 excluded: query not replayable as stored, or "
        "target created by the edit)\n")
    assert fake.calls and not any("<abs>" in q for q, *_ in fake.calls)
    assert len({q for q, *_ in fake.calls}) == 64


def test_days_limits_the_log_that_is_read(home, capsys, monkeypatch):
    use(monkeypatch, FakeReplay(helps))
    write(bench_log(home))               # dated 2026-12-01
    rc, out, _ = run(capsys, "--days", "1")
    assert rc == 0 and "not enough data: 0 of 50 queries" in out
    rc, out, _ = run(capsys, "--days", "3650")
    assert rc == 0 and "60 queries from 20 sessions" in out
    before = tree()
    for days in ("0", "-3", "3651", "99999999999999999999"):
        for flag in ([], ["--apply"], ["--reset"]):
            assert run(capsys, "--days", days, *flag) == (
                2, "", "code-search tune: --days must be between 1 and "
                       "3650\n")
    assert tree() == before


def test_searches_made_under_other_settings_are_counted_and_left_out(
        home, capsys, monkeypatch):
    """After an apply or a reset (or with --bm25 searches) the log holds
    results another setting produced: they are not evidence about the
    current one, and the bias note stays true."""
    fake = use(monkeypatch, FakeReplay(helps))
    write(bench_log(home, hits=True, setting=(True, 1.0)))
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert out == (
        "code-search tune: not enough data: 0 of 50 queries, 0 of 20 "
        "sessions (0 dropped: target no longer exists; 0 excluded: query "
        "not replayable as stored, or target created by the edit)\n"
        "  60 searches left out: made under different settings\n"
        "  0 older queries left out: only the newest 300 are replayed\n"
        "Nothing changed.\n")
    assert fake.calls == [] and tree() == before
    assert_vocabulary(out)
    # the same log read with those settings in force: all of it counts
    registry.set_search_settings(Path(home.main_path), True, 1.0, {})
    use(monkeypatch, FakeReplay(lambda k, bm25, w: 2))
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert "60 queries from 20 sessions" in out
    assert "\n  0 searches left out: made under different settings\n" in out
    assert "\nnote: every query here ran under the current settings: 60 " \
           "are scored on a target those settings returned, which favours " \
           "them; 0 on a target edited after a search that did not return " \
           "it, which counts against them\n" in out
    assert_content_free(home, out, err)
    assert_vocabulary(out)


def _selected_log(reg, seed, logged, sessions=26, per_session=3,
                  incumbent_sessions=0):
    """A log as a correlated world writes it. Query k has a difficulty; a
    setting finds its target when difficulty plus the setting's reach
    (off 0, then one step per weight) is high enough, so settings near
    each other agree. Each search is logged under `logged` with what that
    setting did: the target returned, or a miss; either way the target is
    edited next. The last `incumbent_sessions` sessions are logged under
    weight 1.0 instead. Returns (logs, found): found(k, bm25, weight)."""
    import random
    rng = random.Random(seed)
    reach = {(False, 1.0): 0.0, (True, 0.5): 0.15, (True, 1.0): 0.3,
             (True, 2.0): 0.45}
    n = sessions * per_session
    ease = [rng.random() for _ in range(n)]

    def found(k, bm25, weight):
        return ease[k] + reach[bm25, weight if bm25 else 1.0] > 0.75
    logs, k = [], 0
    for s in range(sessions):
        setting = (True, 1.0) if s >= sessions - incumbent_sessions \
            else logged
        log = Log(session="zqcanarysession-%04d" % s, repo=reg.repo_id,
                  family=reg.family_id)
        log.session_start(0)
        for i in range(per_session):
            rec = _logged(log, 1000 * (i + 1), query(k),
                          [(target(k), 1, 30)] if found(k, *setting)
                          else OTHER,
                          {"use_bm25": setting[0], "bm25_active": setting[0],
                           "bm25_weight": setting[1]}, target(k))
            rec["query"] = query(k)
            k += 1
        logs.append(log)
    return logs, found


@pytest.mark.parametrize("logged", [(False, 1.0), (True, 2.0), (True, 0.5)])
def test_a_log_made_under_another_setting_proposes_nothing(
        home, capsys, monkeypatch, logged):
    """The reviewer's simulation. Right after an apply the whole log was
    made under the old setting. Its misses are a selected sample: kept,
    they make the setting least like the old one look best (weight 2.0
    after a log under BM25 off, BM25 off after a log under weight 2.0).
    Nothing made under another setting is scored, in any of 12 worlds."""
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
    registry.set_search_settings(Path(home.main_path), True, 1.0, {})
    before = paths.registry_path().read_bytes()
    for seed in range(12):
        logs, found = _selected_log(home, seed, logged)
        if paths.usage_log_path().exists():
            paths.usage_log_path().unlink()
        write(logs)
        fake = use(monkeypatch, FakeReplay(
            lambda k, bm25, w: 1 if found(k, bm25, w) else None))
        rc, out, err = run(capsys, "--apply")
        assert (rc, err) == (0, "")
        assert out.startswith(
            "code-search tune: not enough data: 0 of 50 queries, 0 of 20 "
            "sessions (")
        assert "\n  78 searches left out: made under different " \
               "settings\n" in out
        assert out.endswith("Nothing changed.\n") and "winner" not in out
        assert fake.calls == []
        assert paths.registry_path().read_bytes() == before
        assert_vocabulary(out)


def test_a_mixed_log_scores_only_what_ran_under_the_current_settings(
        home, capsys, monkeypatch):
    """Six sessions under BM25 off (before an apply), twenty under the
    applied weight 1.0: only the queries of the twenty are replayed."""
    registry.set_search_settings(Path(home.main_path), True, 1.0, {})
    logs, found = _selected_log(home, 3, (False, 1.0),
                                incumbent_sessions=20)
    write(logs)
    fake = use(monkeypatch, FakeReplay(
        lambda k, bm25, w: 1 if found(k, bm25, w) else None))
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert out.startswith("code-search tune: 60 queries from 20 sessions (")
    assert "\n  18 searches left out: made under different settings\n" in out
    assert {int(re.search(r"(\d+)$", q).group(1)) for q, *_ in fake.calls} \
        == set(range(18, 78))
    # hits and misses of the current settings, counted as such
    hits = sum(found(k, True, 1.0) for k in range(18, 78))
    assert 0 < hits < 60
    assert ("\nnote: every query here ran under the current settings: %d "
            "are scored on a target those settings returned, which favours "
            "them; %d on a target edited after a search that did not "
            "return it, which counts against them\n" % (hits, 60 - hits)) \
        in out
    assert_vocabulary(out)


def test_one_session_must_not_dominate(home, capsys, monkeypatch):
    """The reviewer's case: one session with most of the queries, all of
    them gaining, among many small sessions that gain nothing."""
    fake = use(monkeypatch, FakeReplay(
        lambda k, bm25, w: 1 if bm25 and k < 30 else 3))
    big = bench_log(home, sessions=1, per_session=30)
    small = bench_log(home, sessions=20, per_session=2)
    for n, log in enumerate(small):       # other sessions, other queries
        for ev in log.events:
            ev["session_id"] = "zqcanarysmall-%04d" % n
            if ev["type"] == "search":
                ev["query"] += "9"
            elif ev["type"] == "tool" and ev["tool"] == "Bash":
                ev["bash"]["segments"][0]["pattern"] += "9"
    write(big + small)
    before = tree()
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert out == (
        "code-search tune: 70 queries from 21 sessions (0 dropped: target "
        "no longer exists; 0 excluded: query not replayable as stored, or "
        "target created by the edit)\n" + LEFT_OUT
        + "not enough evidence: one session dominates\nNothing changed.\n")
    assert fake.calls == [] and tree() == before
    assert_vocabulary(out)


def test_a_query_the_daemon_refuses_is_skipped_not_a_failed_run(
        home, capsys):
    write(bench_log(home))

    class Refusing(FakeDaemon):
        def _answer(self, req):
            if req["cmd"] == "replay" and req["query"].endswith("Thing7"):
                return {"ok": False, "error": "bad request"}
            return super()._answer(req)
    d = Refusing()
    try:
        rc, out, err = run(capsys)
        assert (rc, err) == (0, "")
        assert out.startswith(
            "code-search tune: 59 queries from 20 sessions (0 dropped: "
            "target no longer exists; 0 excluded: query not replayable as "
            "stored, or target created by the edit)\n" + LEFT_OUT
            + "  1 queries skipped: the search daemon refused them\n")
        assert "<- winner (+0.67 MRR" in out
        assert_vocabulary(out)
    finally:
        d.close()


def test_a_long_stored_query_does_not_block_tune(home, capsys, monkeypatch):
    """The reviewer's case: one 5002-character query in the log."""
    fake = use(monkeypatch, FakeReplay(helps))
    logs = bench_log(home, sessions=21)
    for ev in logs[0].events[:4]:
        if ev["type"] == "search":
            ev["query"] = "q" * 5001 + "7"
        elif ev["type"] == "tool" and ev["tool"] == "Bash":
            ev["bash"]["segments"][0]["pattern"] = "q" * 5001 + "7"
    write(logs)
    rc, out, err = run(capsys)
    assert (rc, err) == (0, "")
    assert "62 queries from 21 sessions" in out and "; 1 excluded: " in out
    assert max(len(q) for q, *_ in fake.calls) < 100


def test_the_benchmark_is_capped_and_progress_goes_to_stderr(
        home, capsys, monkeypatch):
    monkeypatch.setattr(tune, "MAX_ITEMS", 54)
    clock = Clock()
    monkeypatch.setattr(tune, "time", clock)
    fake = FakeReplay(helps)

    def slow(*args):                      # every replay request takes 1 s
        clock.now += 1
        return fake(*args)
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: slow)
    write(bench_log(home))
    rc, out, err = run(capsys)
    assert rc == 0
    assert "code-search tune: 54 queries from 20 sessions" in out
    assert "\n  6 older queries left out: only the newest 54 are " \
           "replayed\n" in out
    # the oldest six are the ones left out (every session's first search
    # has the same time here: the first six of those)
    assert {int(re.search(r"(\d+)$", q).group(1)) for q, *_ in fake.calls} \
        == set(range(60)) - {0, 3, 6, 9, 12, 15}
    # four settings a query: 4 s each, so a line after every third query
    lines = err.splitlines()
    assert lines[:2] == ["code-search tune: replayed 3 of 54 queries",
                         "code-search tune: replayed 6 of 54 queries"]
    assert len(lines) == 17 and lines[-1].endswith(" 51 of 54 queries")
    assert_vocabulary(err)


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
        "reindex queued (worktrees: 1): the BM25 corpus is built from the "
        "index; changed files are indexed as usual\n"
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
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
    use(monkeypatch, FakeReplay(helps))
    assert run(capsys, "--apply")[0] == 0
    first = family(home)
    # the log from before the apply is no evidence about the new setting
    rc, out, _ = run(capsys, "--apply")
    assert "not enough data: 0 of 50 queries" in out
    assert "\n  60 searches left out: made under different settings\n" in out
    assert family(home) == first
    # searches made since, with the same evidence: the applied setting is
    # now the current one, nothing beats it, nothing is written
    rewrite(bench_log(home, setting=(True, 1.0)))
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
    write(bench_log(home, setting=(True, 1.0)))
    queued = []
    monkeypatch.setattr(tune, "_queue_reindex",
                        lambda family_id, bm25: queued.append(bm25))
    # BM25 off clearly wins here
    use(monkeypatch, FakeReplay(lambda k, bm25, w: 3 if bm25 else 1))
    rc, out, _ = run(capsys, "--apply")
    assert rc == 0
    assert "  bm25 on, weight 1.0 (current)" in out
    assert "  bm25 off                       1.00   1.00    1.00   <- winner" \
        in out
    assert "applied: bm25 on -> off, weight 1.0 -> 1.0; previous" in out
    # BM25 was turned off: a reindex removes the stored corpus
    assert family(home)["bm25"] is False and queued == [False]
    rc, out, _ = run(capsys, "--reset")
    assert out.startswith("reset: bm25 off -> on, weight 1.0 -> 1.0; ")
    assert family(home)["bm25"] is True and "search" not in family(home)
    assert queued == [False, True]        # and now it is built again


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
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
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
    write(bench_log(home, setting=(True, weight)))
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


@pytest.mark.parametrize("search", [
    {"bm25_weight": 10 ** 400},
    {"bm25_weight": 2.0, "tuned": {"previous": {
        "bm25": False, "bm25_weight": 10 ** 400}}},
    {"bm25_weight": 101}, {"bm25_weight": 1e308}, {"bm25_weight": 5e-324},
    {"bm25_weight": 0.0099}])
def test_reset_repairs_a_registry_with_a_hostile_weight(home, capsys,
                                                        monkeypatch, search):
    """An integer too large for a float once made `registry.resolve` raise
    for the whole family, and `tune --reset` could not remove it."""
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
    reg = registry.load()
    reg["repos"][home.family_id].update(bm25=True, search=search)
    registry.save(reg)
    r = registry.resolve(Path(home.main_path))
    assert (r.bm25, r.bm25_weight) == (True, 1.0 if "tuned" not in search
                                       else 2.0)
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out.startswith("reset: the saved values were unreadable; bm25 "
                          "stays on, weight ")
    assert "search" not in family(home)
    # (a tiny weight was once printed as 4.94066e-324: "e" is no word here)
    assert_vocabulary(out)
    assert not re.search(r"\de", out)


def test_previous_is_what_the_registry_holds_at_the_moment_of_the_write(
        home, capsys, monkeypatch):
    """`enable --bm25` while the replay runs: the saved `previous` is the
    entry as loaded under the lock, so a later --reset does not turn the
    BM25 the user asked for off again."""
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
    write(bench_log(home))
    fake = FakeReplay(lambda k, bm25, w: 1 if bm25 and w == 2.0 else 3)

    def replay(*args):
        if not fake.calls:
            registry.enable(Path(home.main_path), bm25=True)
        return fake(*args)
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: replay)
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert "applied: bm25 on -> on, weight 1.0 -> 2.0; previous values " \
           "saved in the registry\n" in out
    assert family(home)["search"]["tuned"]["previous"] == {
        "bm25": True, "bm25_weight": 1.0}
    rc, out, err = run(capsys, "--reset")
    assert out.startswith("reset: bm25 on -> on, weight 2.0 -> 1.0; ")
    assert family(home)["bm25"] is True


def _worktree(home, name="zqcanarywt"):
    wt = Path(home.main_path).parent / name
    _git("worktree", "add", str(wt), "-b", name, cwd=home.main_path)
    rid = registry.register_worktree(wt).repo_id
    return registry.load()["repos"][home.family_id]["worktrees"][rid]["path"]


def test_apply_and_reset_queue_a_reindex_in_every_worktree_both_ways(
        home, capsys, monkeypatch):
    """BM25 on: each worktree needs its corpus built. BM25 off: each one's
    stored corpus has to go, or it would be reused stale later."""
    wt = _worktree(home)
    gone = _worktree(home, "zqcanarygone")
    shutil.rmtree(gone)                   # registered, but no longer there
    write(bench_log(home))
    sent = []
    monkeypatch.setattr(client, "request", lambda payload, timeout=30.0:
                        sent.append(payload) or {"ok": True})
    use(monkeypatch, FakeReplay(helps))
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert "\nreindex queued (worktrees: 2): the BM25 corpus is built from " \
           "the index; changed files are indexed as usual\n" in out
    assert "embedded" not in out
    assert sent == [{"cmd": "reindex", "repo": home.main_path},
                    {"cmd": "reindex", "repo": wt}]
    assert_content_free(home, out, err)
    # a change of weight alone needs no index run
    del sent[:]
    rewrite(bench_log(home, setting=(True, 1.0)))
    use(monkeypatch, FakeReplay(
        lambda k, bm25, w: 1 if bm25 and w == 2.0 else 3))
    rc, out, err = run(capsys, "--apply")
    assert "weight 1.0 -> 2.0" in out and "reindex" not in out
    assert sent == []
    # reset turns BM25 off again: both worktrees, the other sentence
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out == (
        "reset: bm25 on -> off, weight 2.0 -> 1.0; tuned settings removed "
        "from the registry\n"
        "reindex queued (worktrees: 2): the stored BM25 corpus is removed; "
        "changed files are indexed as usual\n")
    assert [p["repo"] for p in sent] == [home.main_path, wt]
    assert_vocabulary(out)


@pytest.mark.parametrize("failure", [
    client.DaemonUnavailable("zqcanary"), RuntimeError("zqcanary"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "zqcanary")])
def test_nothing_after_the_registry_write_is_an_internal_error(
        home, capsys, monkeypatch, failure):
    """The reviewer's case: "applied" on stdout, then "internal error, no
    result produced" and exit 1, with the registry changed."""
    wt = _worktree(home)
    write(bench_log(home))
    use(monkeypatch, FakeReplay(helps))
    sent = []

    def request(payload, timeout=30.0):
        sent.append(payload["repo"])
        if len(sent) == 1:
            return {"ok": False, "error": "zqcanary"}
        raise failure
    monkeypatch.setattr(client, "request", request)
    rc, out, err = run(capsys, "--apply")
    assert (rc, err) == (0, "")
    assert out.endswith(
        "applied: bm25 off -> on, weight 1.0 -> 1.0; previous values saved "
        "in the registry\n"
        "reindex not queued (worktrees: 2): it runs at the next session "
        "start there, or run code-search reindex\n"
        "To undo: code-search tune --reset\n")
    assert family(home)["bm25"] is True and sent == [home.main_path, wt]
    assert_content_free(home, out, err)
    assert_vocabulary(out)
    rc, out, err = run(capsys, "--reset")
    assert (rc, err) == (0, "")
    assert out.endswith("reindex not queued (worktrees: 2): it runs at the "
                        "next session start there, or run code-search "
                        "reindex\n")


# ---- Ctrl-C -------------------------------------------------------------------
def test_ctrl_c_before_the_write_changes_nothing_and_prints_no_traceback(
        home, capsys, monkeypatch):
    write(bench_log(home))

    def replay(*args):
        raise KeyboardInterrupt
    monkeypatch.setattr(tune, "_daemon_replay", lambda root: replay)
    before = tree()
    for argv in ([], ["--apply"]):
        assert run(capsys, *argv) == (
            130, "", "code-search tune: interrupted. Nothing changed.\n")
    assert tree() == before
    assert cli.TUNE_INTERRUPTED == tune._T["interrupted"]
    # while the module is still loading: the same sentence, from the CLI
    monkeypatch.setattr(tune, "run", replay)
    assert run(capsys) == (
        130, "", "code-search tune: interrupted. Nothing changed.\n")
    assert_vocabulary(cli.TUNE_INTERRUPTED)


@pytest.mark.parametrize("argv, line", [
    (["--apply"], "applied: bm25 off -> on, weight 1.0 -> 1.0; previous "
                  "values saved in the registry\n"),
    (["--reset"], "reset: bm25 on -> off, weight 2.0 -> 1.0; tuned settings "
                  "removed from the registry\n")])
def test_ctrl_c_after_the_write_says_what_was_written(home, capsys,
                                                      monkeypatch, argv, line):
    write(bench_log(home))
    use(monkeypatch, FakeReplay(helps))
    if argv == ["--reset"]:
        registry.set_search_settings(Path(home.main_path), True, 2.0, {})

    def request(payload, timeout=30.0):   # Ctrl-C during the reindex request
        raise KeyboardInterrupt
    monkeypatch.setattr(client, "request", request)
    rc, out, err = run(capsys, *argv)
    assert rc == 130
    assert out.endswith(line) and out.count(line) == 1
    assert err == ("code-search tune: interrupted. The change above was "
                   "already written to the registry.\n")
    assert ("search" in family(home)) is (argv == ["--apply"])
    assert_vocabulary(out + err)


def test_ctrl_c_cannot_land_inside_the_registry_write(home, monkeypatch):
    """SIGINT is ignored for the milliseconds of the write, so an interrupt
    is always clearly before it or after it."""
    import signal
    seen = []
    state = {"line": None, "printed": False}
    assert tune._write(state, lambda: seen.append(
        signal.getsignal(signal.SIGINT)) or {"x": 1}, lambda r: "done") \
        == {"x": 1}
    assert seen == [signal.SIG_IGN] and state["line"] == "done"
    assert signal.getsignal(signal.SIGINT) is not signal.SIG_IGN
    # a write that fails, or writes nothing, leaves no sentence behind
    state = {"line": None, "printed": False}
    assert tune._write(state, lambda: None, lambda r: "done") is None
    with pytest.raises(RuntimeError):
        tune._write(state, lambda: (_ for _ in ()).throw(RuntimeError()),
                    lambda r: "done")
    assert state["line"] is None
    assert signal.getsignal(signal.SIGINT) is not signal.SIG_IGN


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
        assert rc == 0 and "reindex queued (worktrees: 1): " in out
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
    # (the first query took 440 s: one progress line on stderr)
    assert err == ("code-search tune: replayed 1 of 60 queries\n"
                   "code-search tune: replay stopped, it did not finish "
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
    assert out.endswith(
        "applied: bm25 off -> on, weight 1.0 -> 1.0; previous values saved "
        "in the registry\n"
        "reindex not queued (worktrees: 1): it runs at the next session "
        "start there, or run code-search reindex\n"
        "To undo: code-search tune --reset\n")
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
    monkeypatch.setattr(tune, "_queue_reindex", lambda *a: None)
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
    assert "60 queries from 20 sessions" in out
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
    for word in ("bm", "weight", "winner", "MRR", "hit", "reset"):
        assert word in tune.ALLOWED_WORDS
    for word in ("path", "file", "repository_name", "id"):
        assert word not in tune.ALLOWED_WORDS
    assert (tune.MIN_QUERIES, tune.MIN_SESSIONS, tune.MIN_MRR_GAIN,
            tune.BOOTSTRAP_N, tune.MAX_SESSION_SHARE, tune.ALPHA,
            tune.MAX_ITEMS) == (50, 20, 0.03, 5000, 0.40, 0.025, 300)
    assert insights.ABS_MARK == "<abs>"
