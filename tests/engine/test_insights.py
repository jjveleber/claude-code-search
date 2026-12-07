# tests/engine/test_insights.py
"""Task, join, episode and measure rules of engine/insights.py, each on a
synthetic event stream (spec 2.4, 2.7, 2.8, 4.3)."""
from datetime import datetime, timedelta, timezone

import pytest

from engine import insights

REPO = "aaaaaaaaaaaaaaaa"
FAMILY = "bbbbbbbbbbbbbbbb"
RANGES = {"provisional": False, "min_samples": 1, "measures": {
    "hit_rate": {"min": 0.40, "max": None},
    "top_result_hit_rate": {"min": 0.15, "max": None},
    "miss_rate": {"min": None, "max": 0.40}}}


class Log:
    """Builds schema v2 events. Times are seconds after a fixed start."""

    def __init__(self, session="sess-1", repo=REPO, family=FAMILY,
                 start=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)):
        self.session, self.repo, self.family = session, repo, family
        self.start = start
        self.events = []
        self.pid = None

    def ts(self, at):
        return (self.start + timedelta(seconds=at)).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")

    def _add(self, typ, at, session="same", **fields):
        ev = {"v": 2, "type": typ, "ts": self.ts(at),
              "session_id": self.session if session == "same" else session,
              "repo_id": self.repo, "family_id": self.family}
        ev.update(fields)
        self.events.append(ev)
        return ev

    def session_start(self, at, protocol="0123abcd"):
        return self._add("session_start", at, source="startup", model=None,
                         protocol_version=protocol,
                         build={"version": "2.0.0", "commit": "001d0eb"})

    def session_end(self, at):
        return self._add("session_end", at, reason="other")

    def prompt(self, at, pid, synthetic=False, named=False):
        if not synthetic:
            self.pid = pid
        return self._add("prompt", at, prompt_id=pid, synthetic=synthetic,
                         named_file=None if synthetic else named)

    def tool(self, at, tool, pid="current", agent=None, ok=True, path=None,
             outside=False, duration_ms=100, **obj):
        return self._add(
            "tool", at, prompt_id=self.pid if pid == "current" else pid,
            agent_id=agent, agent_type="Explore" if agent else None,
            tool_use_id="toolu_%d" % len(self.events), tool=tool, ok=ok,
            interrupted=None, duration_ms=duration_ms, path=path,
            outside_repo=outside, **obj)

    def read(self, at, path, offset=None, limit=None, **kw):
        return self.tool(at, "Read", path=path,
                         read={"offset": offset, "limit": limit}, **kw)

    def grep(self, at, pattern, path=None, **kw):
        return self.tool(at, "Grep", path=path, grep={
            "pattern": pattern, "glob": None, "output_mode": None}, **kw)

    def glob(self, at, pattern, **kw):
        return self.tool(at, "Glob", glob={"pattern": pattern}, **kw)

    def edit(self, at, path, start=None, end=None, created=None, tool="Edit",
             **kw):
        return self.tool(at, tool, path=path, edit={
            "start_line": start, "end_line": end,
            "lines_source": "patch" if start else None, "created": created},
            **kw)

    def bash(self, at, segments, kind=None, **kw):
        segs = [{"type": t, "cmd": c, "pattern": p, "paths": list(paths)}
                for t, c, p, paths in segments]
        if kind is None:
            kind = "search" if any(s["type"] == "search" for s in segs) \
                else "locate" if segs else "other"
        return self.tool(at, "Bash", bash={"kind": kind, "segments": segs},
                         **kw)

    def attempt(self, at, *queries, **kw):
        return self.bash(at, [("search", "code-search search", q, [])
                              for q in queries], **kw)

    def record(self, at, query, chunks=(), status=None, returned=None,
               session="same", bm25=False, **kw):
        """A search record. chunks: (path, start, end) in rank order."""
        cands = [{"rank": i, "returned": returned is None or i <= returned,
                  "block": None, "chunk_id": "%s::%d" % (c[0], i),
                  "path": c[0], "start_line": c[1], "end_line": c[2],
                  "file_type": "prod", "lang": "python",
                  "hash": "0123456789abcdef", "sem_rank": i,
                  "sem_dist": 0.1 * i, "bm25_rank": None, "bm25_score": None,
                  "rrf": None} for i, c in enumerate(chunks, 1)]
        if status is None:
            status = "ok" if cands else "no_results"
        return self._add(
            "search", at, session=session,
            search_id="%032x" % len(self.events), status=status, query=query,
            settings={"n_results": 5, "all_files": False, "use_bm25": bm25,
                      "bm25_active": False, "bm25_weight": 1.0, "rrf_k": 60,
                      "n_candidates": 20, "filter": "file_type"},
            index={"indexed_at": None, "chunks": 10, "model": "m",
                   "head": "c" * 40, "dirty": False, "pending": False},
            build={"version": "2.0.0", "commit": "001d0eb"}, latency_ms=40,
            result_count=len(cands), candidates=cands, **kw)

    def search(self, at, query, chunks=(), **kw):
        """A search as it is logged: the daemon's record, then the hook's
        Bash event just after it."""
        rec = self.record(at, query, chunks, session=None,
                          **{k: v for k, v in kw.items()
                             if k in ("status", "returned")})
        self.attempt(at + 0.2, query,
                     **{k: v for k, v in kw.items()
                        if k not in ("status", "returned")})
        return rec


def episodes(log, replay=None):
    tasks = insights.join_searches(insights.build_tasks(log.events),
                                   log.events)
    return insights.build_episodes(tasks, replay)


def one(log, replay=None):
    (ep,) = episodes(log, replay)
    return ep


def report(log, replay=None, ranges=RANGES, **kw):
    return insights.build_report(log.events, ranges, replay, **kw)


A = [("a.py", 10, 40), ("b.py", 1, 30), ("c.py", 5, 25)]


# ---- tasks --------------------------------------------------------------------
def observed_sequence(with_ids=True):
    """The sequence the live probe saw (spec 0.1): a background subagent's
    result arrives as a synthetic prompt with a new prompt id."""
    log = Log()
    log.session_start(0)
    log.prompt(1, "A")
    log.bash(10, [("grep", "grep", "needle", ["src"])],
             pid="A" if with_ids else None)
    log.bash(20, [("grep", "rg", "needle", [])], agent="agent-7",
             pid="A" if with_ids else None)
    log.prompt(30, "B", synthetic=True)
    log.edit(40, "a.py", 3, 4, pid="B" if with_ids else None)
    log._add("session_end", 50, reason="other", prompt_id="never-seen")
    return log


def test_observed_synthetic_prompt_sequence_is_one_task_one_episode():
    log = observed_sequence()
    tasks = [t for t in insights.build_tasks(log.events) if t["events"]]
    assert len(tasks) == 1 and len(tasks[0]["events"]) == 3
    ep = one(log)
    assert ep["calls_to_first_edit"] == 2
    assert [e["actor"] for e in ep["events"]] == ["main", "agent-7", "main"]
    assert ep["label"] == "good_skip"


def test_prompt_id_assignment_and_time_fallback_agree():
    def shape(log):
        return [[e["ts"] for e in t["events"]]
                for t in insights.build_tasks(log.events)]
    assert shape(observed_sequence(True)) == shape(observed_sequence(False))


def test_prompt_id_wins_over_time_for_a_late_subagent_event():
    log = Log()
    log.prompt(0, "A")
    log.grep(5, "one")
    log.prompt(20, "B")
    log.grep(25, "late", pid="A", agent="agent-1")   # still task A's work
    log.grep(26, "two")
    pre, a, b = insights.build_tasks(log.events)
    assert [len(t["events"]) for t in (pre, a, b)] == [0, 2, 1]


def test_events_before_first_user_prompt_form_one_task():
    log = Log()
    log.read(0, "a.py", pid=None)
    log.grep(1, "x", pid="gone")
    log.prompt(10, "A", named=True)
    log.read(11, "b.py")
    pre, a = insights.build_tasks(log.events)
    assert len(pre["events"]) == 2 and pre["named_file"] is None
    assert pre["prompt"] is None and a["named_file"] is True
    assert len(episodes(log)) == 2


# ---- merge rule ----------------------------------------------------------------
def test_merge_locate_only_task_then_edit_first_task():
    log = Log()
    log.prompt(0, "A", named=False)
    log.grep(5, "one")
    log.prompt(20, "B", named=True)
    log.edit(25, "a.py")
    log.read(30, "b.py")
    ep = one(log)
    assert len(ep["tasks"]) == 2 and ep["named_file"] is False
    assert ep["calls_to_first_edit"] == 1 and len(ep["events"]) == 3


def test_no_merge_when_second_task_locates_first():
    log = Log()
    log.prompt(0, "A")
    log.grep(5, "one")
    log.prompt(20, "B")
    log.read(22, "a.py")
    log.edit(25, "a.py")
    assert [len(ep["tasks"]) for ep in episodes(log)] == [1, 1]


def test_merge_takes_at_most_two_tasks_and_stays_in_one_session():
    log = Log()
    log.prompt(0, "A")
    log.grep(5, "one")
    log.prompt(20, "B")
    log.edit(25, "a.py")
    log.prompt(40, "C")
    log.edit(45, "a.py")
    log.grep(46, "two")
    eps = episodes(log)
    assert [len(ep["tasks"]) for ep in eps] == [2, 1]
    other = Log(session="sess-2")
    other.prompt(0, "A")
    other.grep(5, "one")
    log2 = Log()
    log2.prompt(20, "B")
    log2.edit(25, "a.py")
    other.events += log2.events
    assert [len(ep["tasks"]) for ep in episodes(other)] == [1]


def test_task_without_locating_call_is_no_episode():
    log = Log()
    log.prompt(0, "A")
    log.edit(5, "a.py")
    log.bash(6, [], kind="other")
    assert episodes(log) == []
    assert report(log)["counts"]["episodes"] == 0


# ---- join ----------------------------------------------------------------------
def joined(log):
    tasks = insights.join_searches(insights.build_tasks(log.events),
                                   log.events)
    return [s for t in tasks for s in t["searches"]]


def test_join_time_window():
    for at, want in ((10 - 2 - 5.5, 0), (10 - 2 - 4.5, 1), (10.9, 1),
                     (11.5, 0)):
        log = Log()
        log.prompt(0, "A")
        log.record(at, "q", A, session=None)
        log.attempt(10, "q", duration_ms=2000)
        assert len(joined(log)) == want, at
    # no duration: the client may have waited for a warm-up
    log = Log()
    log.prompt(0, "A")
    log.record(400 - 334, "q", A, session=None)
    log.attempt(400, "q", duration_ms=None)
    assert len(joined(log)) == 1


def test_join_needs_same_repo_and_same_session_when_both_known():
    log = Log()
    log.prompt(0, "A")
    log.record(10, "q", A, session="someone-else")
    log.attempt(10.2, "q")
    assert joined(log) == []
    log = Log()
    log.prompt(0, "A")
    log.record(10, "q", A, session=None)["repo_id"] = "c" * 16
    log.attempt(10.2, "q")
    assert joined(log) == []
    log = Log()
    log.prompt(0, "A")
    log.record(10, "q", A)            # same session id on both
    log.attempt(10.2, "q")
    assert len(joined(log)) == 1


def test_join_prefers_same_query_over_nearest_in_time():
    log = Log()
    log.prompt(0, "A")
    log.record(10.0, "Second   Query", A, session=None)
    log.record(10.1, "first query", A, session=None)
    log.attempt(10.15, "first query")
    log.attempt(10.05, "second query", agent="agent-1")
    got = {s["rec"]["query"]: s["actor"] for s in joined(log)}
    assert got == {"first query": "main", "Second   Query": "agent-1"}


def test_join_two_search_segments_in_one_attempt():
    log = Log()
    log.prompt(0, "A")
    for i, q in enumerate(("one", "two", "three")):
        log.record(10 + i / 10, q, A, session=None)
    att = log.attempt(10.5, "one", "two")
    got = joined(log)
    assert sorted(s["rec"]["query"] for s in got) == ["one", "two"]
    assert all(s["attempt"]["ts"] == att["ts"] for s in got)


def test_join_variable_query_by_time():
    log = Log()
    log.prompt(0, "A")
    log.record(10, "whatever was in $q", A, session=None)
    log.attempt(10.2, None)           # code-search search "$q": pattern null
    (s,) = joined(log)
    assert s["actor"] == "main" and s["attempt"] is not None


def test_join_session_hint_fallback_and_unattributed():
    log = Log()
    log.session_start(0)
    log.prompt(1, "A")
    log.read(2, "z.py")
    log.prompt(50, "B")
    log.read(51, "z.py")
    log.record(60, "hinted", A)                       # known session
    log.record(61, "stranger", A, session="unknown")  # nobody's
    log.record(62, "no hint", A, session=None)
    (s,) = joined(log)
    assert s["rec"]["query"] == "hinted" and s["actor"] == "main"
    assert s["attempt"] is None
    tasks = insights.join_searches(insights.build_tasks(log.events),
                                   log.events)
    assert [len(t["searches"]) for t in tasks] == [0, 0, 1]
    rep = report(log)
    assert rep["counts"]["searches"] == 3
    assert rep["counts"]["searches_attributed"] == 1
    assert rep["counts"]["scored_searches"] == 1


# ---- C3: search unavailable ----------------------------------------------------
def test_search_attempt_without_record_is_unclear_and_excluded():
    log = Log()
    log.prompt(0, "A", named=True)
    log.attempt(10, "daemon was down", ok=False)
    log.read(20, "a.py")
    log.edit(30, "a.py")
    ep = one(log)
    assert ep["search_unavailable"] is True
    assert (ep["label"], ep["reason"]) == ("unclear", "search_unavailable")
    rep = report(log)
    assert rep["counts"]["search_unavailable_episodes"] == 1
    skip = rep["health"]["measures"][3]
    assert skip["name"] == "skip_rate" and skip["n"] == 0
    assert skip["value"] is None
    assert rep["counts"]["labels"]["good_skip"] == 0
    assert rep["counts"]["labels"]["over_use"] == 0
    assert rep["counts"]["labels"]["under_use"] == 0


def test_no_results_is_a_miss_and_empty_or_index_error_are_not_scored():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "nothing matches this")
    ep = one(log)
    assert [s["outcome"] for s in ep["scored"]] == ["miss"]
    assert ep["label"] == "retrieval_failure"
    for status in ("empty", "index_error"):
        log = Log()
        log.prompt(0, "A")
        log.search(10, "q", status=status)
        ep = one(log)
        assert len(ep["searches"]) == 1 and ep["scored"] == []
        assert (ep["label"], ep["reason"]) == ("unclear",
                                               "search_unavailable")
        assert report(log)["counts"]["scored_searches"] == 0


def test_one_search_scored_one_missing_sets_search_unavailable():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "first", A)
    log.read(12, "a.py")
    log.attempt(40, "second, never answered")
    ep = one(log)
    assert ep["search_unavailable"] and ep["label"] == "unclear"
    assert ep["scored"][0]["outcome"] == "hit"   # still scored


# ---- hits ----------------------------------------------------------------------
def outcome(log):
    return one(log)["scored"][0]


def test_read_of_returned_file_is_a_hit():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.read(20, "b.py", agent="agent-1")       # any actor
    s = outcome(log)
    assert (s["outcome"], s["hit_rank"], s["rank_basis"]) == ("hit", 2, "file")
    assert one(log)["label"] == "good_use"


def test_no_credit_for_a_path_read_before_the_search():
    log = Log()
    log.prompt(0, "A")
    log.read(5, "a.py")
    log.search(10, "q", A)
    log.read(20, "a.py")
    assert outcome(log)["outcome"] == "unopened"
    # but a file first opened after the search is credited to it
    log.read(21, "c.py")
    assert outcome(log)["outcome"] == "hit"


def test_credit_goes_to_the_most_recent_search_that_returned_the_path():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "alpha words", [("a.py", 1, 9)])
    log.search(200, "other terms", [("b.py", 1, 9), ("a.py", 1, 9)])
    log.read(210, "a.py")
    first, second = one(log)["scored"]
    assert first["outcome"] == "unopened"
    assert (second["outcome"], second["hit_rank"]) == ("hit", 2)


def test_strongest_hit_needs_the_edit_inside_a_returned_chunk():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.edit(20, "a.py", 38, 45)                 # overlaps 10-40
    s = outcome(log)
    assert (s["outcome"], s["hit_rank"], s["rank_basis"]) \
        == ("strong_hit", 1, "lines")
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.edit(20, "a.py", 41, 45)                 # same file, outside chunk
    s = outcome(log)
    assert (s["outcome"], s["hit_rank"], s["rank_basis"]) == ("hit", 1, "file")
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.edit(20, "a.py")                         # no line range: file level
    assert outcome(log)["outcome"] == "hit"


def test_hit_rank_by_lines_and_by_file():
    chunks = [("a.py", 100, 140), ("b.py", 1, 30), ("a.py", 10, 40)]
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", chunks)
    log.read(20, "a.py", offset=20, limit=10)    # inside the rank 3 chunk
    s = outcome(log)
    assert (s["hit_rank"], s["rank_basis"]) == (3, "lines")
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", chunks)
    log.read(20, "a.py", offset=50, limit=10)    # between the chunks
    s = outcome(log)
    assert (s["hit_rank"], s["rank_basis"]) == (1, "file")
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", chunks)
    log.read(20, "a.py", offset=120)             # open-ended, reaches 100-140
    s = outcome(log)
    assert (s["hit_rank"], s["rank_basis"]) == (1, "lines")
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", chunks, returned=2)      # rank 3 was not shown
    log.read(20, "a.py", offset=20, limit=10)
    s = outcome(log)
    assert (s["hit_rank"], s["rank_basis"]) == (1, "file")


def test_top_result_hit():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.read(20, "a.py")
    assert outcome(log)["hit_rank"] == 1
    rep = report(log)
    top = rep["health"]["measures"][1]
    assert top["name"] == "top_result_hit_rate" and top["value"] == 1.0


@pytest.mark.parametrize("cmd,want", [
    ("cat", "hit"), ("head", "hit"), ("sed", "hit"), ("awk", "hit"),
    ("ls", "unopened"), ("wc", "unopened"), ("tree", "unopened")])
def test_bash_read_segment_opens_only_when_it_shows_content(cmd, want):
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.bash(20, [("read", cmd, None, ["a.py"])])
    assert outcome(log)["outcome"] == want


def test_grep_with_path_is_an_open():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "widget", A)
    log.grep(200, "unrelated", path="b.py")
    assert outcome(log)["outcome"] == "hit"


# ---- misses --------------------------------------------------------------------
def test_miss_a_research_within_30s_whatever_the_terms():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.search(35, "completely unrelated words", A)
    first, second = one(log)["scored"]
    assert first["outcome"] == "miss" and second["outcome"] == "unopened"
    assert one(log)["label"] == "retrieval_failure"


def test_miss_a_research_at_60s_needs_a_shared_token():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idleExit timer", A)
    log.search(70, "where is IDLE handled", A)
    assert one(log)["scored"][0]["outcome"] == "miss"
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.search(70, "completely unrelated words", A)
    assert one(log)["scored"][0]["outcome"] == "unopened"
    # past the window even a shared token is no miss
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.search(140, "daemon again", A)
    assert one(log)["scored"][0]["outcome"] == "unopened"


def test_miss_a_only_when_the_next_locating_call_of_that_actor_is_a_search():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.glob(15, "*.md")                          # main looked elsewhere first
    log.search(25, "other words entirely", A)
    assert one(log)["scored"][0]["outcome"] == "unopened"
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.search(25, "other words entirely", A, agent="agent-1")
    assert one(log)["scored"][0]["outcome"] == "unopened"


def test_miss_b_same_term_grep():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.grep(100, "IDLE_since")
    assert outcome(log)["outcome"] == "miss"
    log = Log()
    log.prompt(0, "A")
    log.search(10, "daemon idle exit", A)
    log.bash(100, [("find", "find", "*daemon*", ["."])])
    assert outcome(log)["outcome"] == "miss"
    for at, pattern, agent in ((140, "idle", None), (100, "exit", "agent-1"),
                               (100, "xyz", None)):
        log = Log()
        log.prompt(0, "A")
        log.search(10, "daemon idle exit", A)
        log.grep(at, pattern, agent=agent)
        assert outcome(log)["outcome"] == "unopened", (at, pattern, agent)


def test_miss_c_edited_elsewhere():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "first", A)
    log.search(300, "second", A)
    log.edit(600, "elsewhere.py")
    first, second = one(log)["scored"]
    assert first["outcome"] == "unopened"         # not the last before the edit
    assert second["outcome"] == "miss"
    assert one(log)["label"] == "retrieval_failure"


def test_hit_followed_by_research_is_a_hit_with_requeried():
    log = Log()
    log.prompt(0, "A", named=True)
    log.search(10, "first", A)
    log.search(20, "second", A)
    log.read(30, "c.py")              # credited to the most recent search
    log.read(31, "b.py", agent="agent-1")
    first, second = one(log)["scored"]
    assert first["outcome"] == "miss" and not first["requeried"]
    assert second["outcome"] == "hit" and not second["requeried"]
    log = Log()
    log.prompt(0, "A", named=True)
    log.search(10, "first", [("a.py", 1, 5)])
    log.search(20, "second", [("b.py", 1, 5)])
    log.read(30, "a.py")
    first, second = one(log)["scored"]
    assert first["outcome"] == "hit" and first["requeried"] is True
    assert first["prompt_named_file"] is True


# ---- labels ---------------------------------------------------------------------
def test_label_good_use_even_when_prompt_named_a_file():
    log = Log()
    log.prompt(0, "A", named=True)
    log.search(10, "q", A)
    log.read(20, "a.py")
    ep = one(log)
    assert ep["label"] == "good_use" and ep["reason"] is None
    assert ep["scored"][0]["prompt_named_file"] is True


def test_label_retrieval_failure_beats_over_use():
    log = Log()
    log.prompt(0, "A", named=True)
    log.search(10, "q")
    assert one(log)["label"] == "retrieval_failure"


def test_label_over_use_and_its_sub_reasons():
    log = Log()
    log.prompt(0, "A", named=True)
    log.search(10, "q", A)
    ep = one(log)
    assert (ep["label"], ep["reason"]) == ("over_use", "named_file")
    log = Log()
    log.prompt(0, "A")
    log.read(5, "a.py")
    log.search(10, "q", A)
    log.edit(20, "a.py")              # already known: no credit, no miss
    ep = one(log)
    assert ep["scored"][0]["outcome"] == "unopened"
    assert (ep["label"], ep["reason"]) == ("over_use", "unopened")


def test_label_unclear_unopened_no_edit():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    ep = one(log)
    assert (ep["label"], ep["reason"]) == ("unclear", "unopened_no_edit")


def test_label_good_skip():
    log = Log()
    log.prompt(0, "A")
    log.read(5, "a.py")
    log.grep(6, "x")
    log.edit(7, "a.py")
    log.read(8, "b.py")
    log.read(9, "c.py")               # after the first edit: not counted
    assert one(log)["label"] == "good_skip"
    log = Log()
    log.prompt(0, "A", named=True)
    for i, p in enumerate(("one", "two", "three", "four")):
        log.grep(5 + i, p)
    assert one(log)["label"] == "good_skip"


def thrash(created=None, edit=True, patterns=("alpha", "beta", "gamma")):
    log = Log()
    log.prompt(0, "A")
    log.grep(5, patterns[0])
    log.glob(6, patterns[1])
    log.bash(7, [("grep", "rg", patterns[2], [])])
    if edit:
        log.edit(20, "target.py", created=created, tool="Write"
                 if created else "Edit")
    return log


def finds(path):
    calls = []

    def replay(repo_id, query, use_bm25):
        calls.append((repo_id, query, use_bm25))
        return [{"rank": 1, "path": path if query == "gamma" else "no.py",
                 "start_line": 1, "end_line": 9, "returned": True,
                 "file_type": "prod", "lang": "python"},
                {"rank": 2, "path": "target.py", "start_line": 1,
                 "end_line": 9, "returned": False, "file_type": "prod",
                 "lang": "python"}]
    replay.calls = calls
    return replay


def test_label_under_use_needs_a_confirming_replay():
    replay = finds("target.py")
    ep = one(thrash(), replay)
    assert ep["thrash"] and ep["label"] == "under_use"
    # only thrash patterns are replayed, with default settings, in order,
    # and it stops at the first that returns the edited file
    assert replay.calls == [(REPO, "alpha", False), (REPO, "beta", False),
                            (REPO, "gamma", False)]
    ep = one(thrash(), finds("somewhere_else.py"))   # only as a non-returned
    assert (ep["label"], ep["reason"]) == ("unclear", "thrash_not_confirmed")


def test_label_unclear_reasons_without_search():
    never = finds("target.py")
    ep = one(thrash(created=True), never)
    assert (ep["label"], ep["reason"]) == ("unclear", "thrash_created_file")
    ep = one(thrash(edit=False), never)
    assert (ep["label"], ep["reason"]) == ("unclear", "thrash_no_edit")
    assert never.calls == []
    ep = one(thrash())                              # no replay at all
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_unavailable")
    ep = one(thrash(), lambda *a: None)             # daemon said no
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_unavailable")
    log = Log()
    log.prompt(0, "A")
    for i in range(3):
        log.read(5 + i, "f%d.py" % i)
    log.edit(20, "target.py")
    ep = one(log, never)
    assert (ep["label"], ep["reason"]) == ("unclear", "many_calls")


def test_thrash_needs_three_distinct_patterns():
    ep = one(thrash(patterns=("alpha", "beta", "alpha")), finds("target.py"))
    assert not ep["thrash"]
    assert (ep["label"], ep["reason"]) == ("unclear", "many_calls")
    log = thrash()
    log.events = [e for e in log.events if e.get("tool") != "Glob"]
    assert not one(log, finds("target.py"))["thrash"]    # two calls only


def test_replay_that_raises_counts_as_unavailable():
    def boom(*a):
        raise RuntimeError("zqcanary")
    ep = one(thrash(), boom)
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_unavailable")


def test_replay_unavailable_means_under_use_is_not_evaluated():
    rep = report(thrash())
    assert rep["counts"]["labels"]["unclear"] == 1
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 1
    (f,) = [f for f in rep["findings"] if f["id"] == "under_use"]
    assert f["values"] == {"evaluated": False}
    text = insights.render_text(rep)
    assert "Under-use: not evaluated (replay unavailable)" in text
    assert "replay: unavailable (daemon not running)" in text
    assert rep["replay"] == {"available": False, "replayed": 0,
                             "requested": 0, "excluded": 0, "capped": 0,
                             "stopped": None, "disabled": False}
    text = insights.render_text(report(thrash(), replay_off=True))
    assert "replay: off (--no-replay)" in text


def test_replay_cap_limits_the_queries_sent():
    calls = []
    replay = insights.Replay(lambda *a: calls.append(a) or [], cap=2)
    ep = one(thrash(), replay)
    assert len(calls) == 2 and (replay.requested, replay.replayed) == (2, 2)
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_cap")
    assert replay.capped == 1



def test_text_with_abs_mark_is_never_replayed():
    """Capture replaced a term with `<abs>` (spec 2.6), so the stored text
    is not what ran: it is never sent to replay, and it is counted."""
    # another pattern still confirms the episode
    replay = insights.Replay(finds("target.py"))
    ep = one(thrash(patterns=("alpha", "<abs>", "gamma")), replay)
    assert ep["label"] == "under_use"
    assert replay.fn.calls == [(REPO, "alpha", False), (REPO, "gamma", False)]
    assert (replay.requested, replay.replayed, replay.excluded) == (2, 2, 1)
    # no other pattern confirms: unclear, with a reason of its own
    replay = insights.Replay(finds("somewhere_else.py"))
    ep = one(thrash(patterns=("alpha", "x <abs>", "gamma")), replay)
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_excluded")
    assert all("<abs>" not in q for _r, q, _b in replay.fn.calls)
    # replay down wins over excluded: the measure is not evaluated
    ep = one(thrash(patterns=("alpha", "<abs>", "gamma")))
    assert (ep["label"], ep["reason"]) == ("unclear", "replay_unavailable")


def test_excluded_episodes_leave_the_under_use_denominator():
    def one_ep(log, at, i):
        log.grep(at + 5, "alpha")
        log.glob(at + 6, "<abs>" if i < 2 else "beta")
        log.grep(at + 7, "gamma")
        log.edit(at + 20, "target.py")

    def replay(repo_id, query, use_bm25):
        assert "<abs>" not in query
        return [{"path": "target.py" if query == "beta" else "no.py",
                 "returned": True}]
    rep = report(many(22, one_ep), replay)
    assert rep["counts"]["unclear_reasons"]["replay_excluded"] == 2
    f = finding(rep, "under_use")
    assert f["values"]["evaluated"] is True
    assert (f["values"]["n"], f["values"]["excluded"],
            f["values"]["under_use_episodes"], f["values"]["rate"]) == (
        20, 2, 20, 1.0)
    assert rep["replay"]["excluded"] == 1
    text = insights.render_text(rep)
    assert ("  2 episodes left out: one of their calls cannot be replayed "
            "as stored (a term was\n    removed at capture, or it is empty "
            "or too long).") in text
    assert ", 1 excluded (not replayable as stored)" in text
    # 21 episodes with 2 excluded is below the threshold of 20
    assert finding(report(many(21, one_ep), replay), "under_use") is None


def test_missed_search_with_abs_mark_is_not_replayed_with_bm25():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "find <abs> thing", A)
    log.grep(20, "thing")
    log.edit(30, "elsewhere.py")
    calls = []
    rep = report(log, lambda *a: calls.append(a) or [])
    assert rep["counts"]["labels"]["retrieval_failure"] == 1
    assert calls == [] and rep["replay"]["excluded"] == 1

# ---- sessions and versions --------------------------------------------------------
def test_two_session_starts_are_one_session_and_protocol_is_the_latest_earlier():
    log = Log()
    log.session_start(0, protocol="11111111")
    log.prompt(1, "A")
    log.search(10, "early", A)
    log.session_start(100, protocol="22222222")     # resume, same session id
    log.search(110, "late", A)
    log.session_start(500, protocol="33333333")
    got = {s["rec"]["query"]: s["protocol"] for s in joined(log)}
    assert got == {"early": "11111111", "late": "22222222"}
    rep = report(log)
    assert rep["counts"]["sessions"] == 1
    assert rep["versions"] == {
        "schema": 2, "build_version": "2.0.0", "build_commits": ["001d0eb"],
        "protocols": ["11111111", "22222222", "33333333"]}


# ---- measures ---------------------------------------------------------------------
def test_measures_match_hand_computed_values():
    log = Log()
    log.session_start(0)
    log.prompt(1, "E1")                 # hit at rank 1
    log.search(10, "one", A)
    log.read(12, "a.py")
    log.prompt(1001, "E2")              # hit at rank 3
    log.search(1010, "two", A)
    log.read(1012, "c.py")
    log.prompt(2001, "E3")              # miss: edited elsewhere
    log.search(2010, "three", A)
    log.edit(2020, "z.py")
    log.prompt(3001, "E4")              # unopened, no edit
    log.search(3010, "four", A)
    log.prompt(4001, "E5")              # good skip
    log.read(4005, "q.py")
    log.read(4006, "r.py")
    log.edit(4010, "q.py")
    log.prompt(5001, "E6")              # search unavailable
    log.attempt(5010, "five")
    log.prompt(6001, "E7")              # no locating call: not an episode
    log.edit(6002, "q.py")
    rep = report(log, finds("x"), skipped=3, days=30)
    assert rep["window"] == {"first": "2026-12-01", "last": "2026-12-01",
                             "days": 30}
    assert rep["counts"] == {
        "sessions": 1, "searches": 4, "searches_attributed": 4,
        "scored_searches": 4, "episodes": 6,
        "search_unavailable_episodes": 1, "tool_events": 12,
        "skipped_lines": 3, "unregistered_events": 0,
        "labels": {"good_use": 2, "retrieval_failure": 1, "over_use": 0,
                   "good_skip": 1, "under_use": 0, "unclear": 2},
        "unclear_reasons": {
            "search_unavailable": 1, "unopened_no_edit": 1,
            "thrash_no_edit": 0, "thrash_created_file": 0,
            "thrash_not_confirmed": 0, "replay_unavailable": 0,
            "replay_excluded": 0, "replay_cap": 0, "repo_gone": 0,
            "many_calls": 0}}
    got = {m["name"]: (m["value"], m["n"]) for m in rep["health"]["measures"]}
    assert got == {"hit_rate": (0.5, 4), "top_result_hit_rate": (0.25, 4),
                   "miss_rate": (0.25, 4), "skip_rate": (0.2, 5)}
    hit, top, miss, skip = rep["health"]["measures"]
    assert hit["value"] + miss["value"] <= 1.0
    assert rep["capture_check"] == {"status": "ok"}


def many(n, build):
    """n episodes in one session, each built by build(log, at, i)."""
    log = Log()
    log.session_start(0)
    for i in range(n):
        at = 1000 * (i + 1)
        log.prompt(at, "P%d" % i)
        build(log, at, i)
    return log


def finding(rep, fid):
    got = [f for f in rep["findings"] if f["id"] == fid]
    return got[0] if got else None


def test_finding_miss_rate_by_query_style_and_its_threshold():
    def build(n_each):
        def one_ep(log, at, i):
            ident = i < n_each
            query = "parseConfig value" if ident else "where is config parsed"
            log.search(at + 10, query, A)
            if ident and i % 2 == 0:
                log.edit(at + 500, "settings.yaml")      # miss (c)
            else:
                log.read(at + 12, "a.py")
        return many(2 * n_each, one_ep)
    assert finding(report(build(19)), "miss_by_style") is None
    rep = report(build(20), lambda rid, q, bm25: [
        {"path": "settings.yaml", "returned": bm25 is True}])
    f = finding(rep, "miss_by_style")
    assert f["values"] == {
        "identifier_miss_rate": 0.5, "identifier_n": 20,
        "natural_language_miss_rate": 0.0, "natural_language_n": 20,
        "bm25_replayed": 10, "bm25_added": 10}
    assert f["likely_cause_id"] == "bm25"
    # ten missed searches, one distinct query: asked once each way
    assert rep["replay"] == {"available": True, "replayed": 2,
                             "requested": 2, "excluded": 0, "capped": 0,
                             "stopped": None, "disabled": False}
    text = insights.render_text(rep)
    assert "Identifier queries: 50% miss rate (n=20)" in text
    assert "  vs natural-language queries: 0% (n=20)" in text
    assert "  replay with BM25 on: 10 of 10 missed targets are returned " \
           "only with BM25." in text
    assert "likely cause: semantic-only retrieval is weak on exact " \
           "identifiers; BM25 may help" in text
    # where the misses concentrate: 10 misses, all resolved in a yaml file
    c = finding(rep, "miss_concentration")
    assert c["values"] == {"n": 10, "categories": [
        {"label": "prod", "share": 1.0}, {"label": "yaml", "share": 1.0}]}
    assert "Misses concentrate in: prod (100%), yaml (100%)" in text
    # without replay the BM25 line is absent, the finding stays
    rep = report(build(20))
    assert "bm25_replayed" not in finding(rep, "miss_by_style")["values"]
    assert "replay with BM25" not in insights.render_text(rep)


def test_finding_miss_concentration_cause_and_threshold():
    def build(n, target):
        def one_ep(log, at, i):
            log.search(at + 10, "some words here", A)
            log.edit(at + 500, target)
        return many(n, one_ep)
    assert finding(report(build(9, "conf/app.toml")),
                   "miss_concentration") is None
    f = finding(report(build(10, "conf/app.toml")), "miss_concentration")
    assert f["likely_cause_id"] == "config"
    assert [c["label"] for c in f["values"]["categories"]] == ["prod", "toml"]
    f = finding(report(build(10, "docs/guide.md")), "miss_concentration")
    assert f["likely_cause_id"] == "scope"
    assert [c["label"] for c in f["values"]["categories"]] \
        == ["doc", "markdown"]
    f = finding(report(build(10, "src/zqcanarydir/Thing.zqext")),
                "miss_concentration")
    assert [c["label"] for c in f["values"]["categories"]] \
        == ["prod", "unknown"]
    # under an out-of-range miss rate the line is repeated in the health check
    rep = report(build(60, "conf/app.toml"))
    miss = rep["health"]["measures"][2]
    assert miss["verdict"] == "OUT OF RANGE (high)"
    assert miss["concentrates"] == ["prod", "toml"]
    assert "    misses concentrate in: prod, toml" in insights.render_text(rep)


def test_finding_top_result_ignored_threshold():
    def one_ep(log, at, i):
        log.search(at + 10, "some words here", A)
        log.read(at + 12, "c.py" if i < 5 else "a.py")
    assert finding(report(many(19, one_ep)), "top_ignored") is None
    rep = report(many(20, one_ep))
    f = finding(rep, "top_ignored")
    assert f["values"] == {"share": 0.25, "n": 20, "rank": 3}
    assert "Top result ignored, rank 3 or lower opened instead: 25% of " \
           "hits (n=20)" in insights.render_text(rep)
    assert finding(rep, "requeried")["values"] == {"share": 0.0, "n": 20}


def test_finding_under_use_threshold_and_text():
    def one_ep(log, at, i):
        if i < 5:                       # under-use: thrash, then the edit
            log.grep(at + 5, "alpha%d" % i)
            log.glob(at + 6, "beta")
            log.grep(at + 7, "gamma")
            log.edit(at + 20, "target.py")
        else:                           # search used: one call to the edit
            log.search(at + 10, "some words here", A)
            log.edit(at + 20, "a.py")

    def replay(repo_id, query, use_bm25):
        return [{"path": "target.py", "returned": True}]
    assert finding(report(many(19, one_ep), replay), "under_use") is None
    rep = report(many(20, one_ep), replay)
    f = finding(rep, "under_use")
    assert f["values"] == {
        "evaluated": True, "rate": 0.25, "n": 20, "excluded": 0,
        "capped": 0, "repo_gone": 0, "under_use_episodes": 5,
        "median_calls_without_search": 3, "median_calls_with_search": 1,
        "early_share": 0.2}
    assert f["likely_cause_id"] == "protocol"
    text = insights.render_text(rep)
    assert "Under-use: 25% of episodes (n=20). Median 3 calls to first " \
           "edit, vs 1 when search was used." in text
    assert "  20% start in the first 2 calls of a session." in text
    assert "  Replay uses the current index, so this is an upper bound." \
        in text
    assert "likely cause: instructions: the Precision Protocol is not " \
           "being followed" in text
    assert "session-start injection" not in text


def test_finding_under_use_mostly_at_session_start():
    log = Log()
    for i in range(20):
        s = Log(session="sess-%d" % i)
        s.session_start(1000 * i)
        s.prompt(1000 * i + 1, "A")
        s.grep(1000 * i + 5, "alpha")
        s.glob(1000 * i + 6, "beta")
        s.grep(1000 * i + 7, "gamma")
        s.edit(1000 * i + 20, "target.py")
        log.events += s.events
    rep = report(log, lambda *a: [{"path": "target.py", "returned": True}])
    f = finding(rep, "under_use")
    assert f["values"]["rate"] == 1.0 and f["values"]["early_share"] == 1.0
    assert f["likely_cause_id"] == "protocol_session_start"
    assert rep["counts"]["sessions"] == 20
    assert "  mostly at session start: check the session-start injection" \
        in insights.render_text(rep)


def test_finding_over_use_threshold_and_split():
    def one_ep(log, at, i):
        if i < 2:                       # prompt named a file, never opened
            log.events[-1]["named_file"] = True
            log.search(at + 10, "some words here", A)
        elif i < 3:                     # results never opened, then an edit
            log.read(at + 5, "a.py")
            log.search(at + 10, "some words here", [("a.py", 1, 9)])
            log.edit(at + 20, "a.py")
        elif i < 5:                     # named a file, and the search hit
            log.events[-1]["named_file"] = True
            log.search(at + 10, "some words here", A)
            log.read(at + 12, "a.py")
        else:
            log.search(at + 10, "some words here", A)
            log.read(at + 12, "a.py")
    assert finding(report(many(19, one_ep)), "over_use") is None
    rep = report(many(20, one_ep))
    f = finding(rep, "over_use")
    assert f["values"] == {"rate": 0.15, "n": 20, "named_file_rate": 0.1,
                           "unopened_rate": 0.05,
                           "prompt_named_file_share": 0.2}
    assert f["likely_cause_id"] == "when_not_to_search"
    text = insights.render_text(rep)
    assert "Likely over-use: 15% of searches. 10% prompt named a file, 5% " \
           "results never opened." in text
    assert "  20% of all searches ran although the prompt named a file." \
        in text
    assert "likely cause: instructions: say when not to search" in text


def test_finding_outcome_measure_threshold():
    def one_ep(log, at, i):
        for k in range(1 + i % 3):
            log.read(at + 5 + k, "f%d.py" % k)
        log.edit(at + 20, "f0.py")
    assert finding(report(many(9, one_ep)), "outcome") is None
    rep = report(many(10, one_ep))
    assert finding(rep, "outcome")["values"] == {"median_calls": 2, "n": 10}
    assert "Calls to first edit: median 2 (n=10)" in insights.render_text(rep)


def test_no_findings_line_when_nothing_reaches_its_threshold():
    log = Log()
    log.prompt(0, "A")
    log.read(5, "a.py")
    text = insights.render_text(report(log))
    assert "Findings: none yet (not enough data)" in text


# ---- capture check -----------------------------------------------------------------
def test_capture_check_statuses():
    assert report(Log())["capture_check"] == {"status": "no data"}
    text = insights.render_text(report(Log(), skipped=2))
    assert text.startswith("code-search insights: no usage recorded yet\n")
    assert "Capture check: no usage recorded yet (0 searches, 0 attributed, " \
           "0 tool events, 0 episodes with search unavailable, 2 unreadable " \
           "lines)" in text
    log = Log()
    for i in range(5):
        log.record(i, "q", A, session=None)
    rep = report(log)
    assert rep["capture_check"] == {"status": "hooks not delivering"}
    assert "searches are logged but no hook events arrived: capture hooks " \
           "are not running" in insights.render_text(rep)
    log = Log()
    log.prompt(0, "A")
    log.read(1, "a.py")
    for i in range(10):
        log.record(5000 + i, "q", A, session=None)
    for i in range(4):
        log.search(10 + i, "joined", A)
    rep = report(log)
    assert rep["counts"]["searches"] == 14
    assert rep["counts"]["searches_attributed"] == 4
    assert rep["capture_check"] == {"status": "searches unattributed"}
    assert "most searches could not be tied to a session" \
        in insights.render_text(rep)


# ---- helpers ------------------------------------------------------------------------
def test_query_tokens_and_style():
    assert insights.query_tokens("daemon idleExit get_user_by_id x.py") \
        == {"daemon", "idle", "exit", "user"}
    assert insights.query_style("parseConfig") == "identifier"
    assert insights.query_style("get_user by id") == "identifier"
    assert insights.query_style("Foo::bar") == "identifier"
    assert insights.query_style("render(") == "identifier"
    assert insights.query_style("config.yaml loader") == "identifier"
    assert insights.query_style("parseConfig is called from where") \
        == "natural-language"
    assert insights.query_style("where is the idle timer") \
        == "natural-language"


def test_label_maps_unknown_values_to_other():
    assert insights._label("yaml", insights.LANGUAGES) == "yaml"
    assert insights._label("zqcanary", insights.LANGUAGES) == "other"
    assert insights._label(None, insights.LANGUAGES) == "other"
    assert insights._label(["x"], insights.FILE_TYPES) == "other"


def test_events_are_read_defensively():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "q", A)
    log.read(12, "a.py")
    good = report(log)
    junk = [
        "a string", 17, None, ["a", "list"], {},
        {"v": 2, "type": "tool", "ts": "not a time", "session_id": "s"},
        {"v": 2, "type": "tool", "ts": log.ts(1), "session_id": 5},
        {"v": 2, "type": "tool", "ts": log.ts(1), "session_id": "sess-1",
         "tool": ["Read"]},
        {"v": 2, "type": ["tool"], "ts": log.ts(1)},
        {"v": 2, "type": "future_type", "ts": log.ts(1)},
    ]
    odd = [
        {"v": 2, "type": "tool", "ts": log.ts(13), "session_id": "sess-1",
         "tool": "Bash", "bash": "nope", "extra": {"unknown": 1}},
        {"v": 2, "type": "tool", "ts": log.ts(14), "session_id": "sess-1",
         "tool": "Bash", "bash": {"kind": ["x"], "segments": "nope"}},
        {"v": 2, "type": "tool", "ts": log.ts(15), "session_id": "sess-1",
         "tool": "Read", "read": [1, 2], "path": {"a": 1}},
        {"v": 2, "type": "search", "ts": log.ts(16), "candidates": "x",
         "settings": [], "query": 9, "status": {}},
        {"v": 2, "type": "search", "ts": log.ts(17), "session_id": "sess-1",
         "status": "ok", "query": "q", "candidates": [
             7, {"rank": "1", "path": "a.py"}, {"rank": 1, "path": None},
             {"rank": 1, "path": "a.py", "returned": "yes",
              "start_line": "x"}]},
        {"v": 2, "type": "prompt", "ts": log.ts(18), "session_id": "sess-1",
         "prompt_id": 4, "synthetic": "no", "named_file": "yes"},
        {"v": 2, "type": "session_start", "ts": log.ts(19),
         "session_id": "sess-1", "protocol_version": 12, "build": "x"},
    ]
    rep = insights.build_report(log.events + junk + odd, RANGES, skipped=1)
    assert rep["counts"]["skipped_lines"] == 1 + len(junk)
    assert rep["counts"]["searches"] == good["counts"]["searches"] + 2
    # the odd search record carries a known session id: placed by the hint
    assert rep["counts"]["scored_searches"] == 2
    assert rep["health"]["measures"][0]["value"] == 0.5
    insights.render_text(rep)


# ---- replay limits and what they are called (review I2, I6) -------------------
def thrash_ep(log, at, i):
    log.grep(at + 5, "alpha %d" % i)
    log.glob(at + 6, "beta %d" % i)
    log.grep(at + 7, "gamma %d" % i)
    log.edit(at + 20, "target.py")


def confirms_on_gamma(repo_id, query, use_bm25):
    return [{"path": "target.py" if query.startswith("gamma") else "no.py",
             "returned": True}]


def test_episodes_past_the_cap_are_left_out_not_called_unavailable():
    # 30 thrash episodes, 3 patterns each, most recent first: a cap of 60
    # checks 20 of them. The other 10 are not a daemon problem.
    replay = insights.Replay(confirms_on_gamma, cap=60)
    rep = report(many(30, thrash_ep), replay)
    assert rep["counts"]["labels"]["under_use"] == 20
    assert rep["counts"]["unclear_reasons"]["replay_cap"] == 10
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    f = finding(rep, "under_use")
    assert (f["values"]["evaluated"], f["values"]["n"], f["values"]["capped"],
            f["values"]["rate"]) == (True, 20, 10, 1.0)
    assert rep["replay"] == {"available": True, "replayed": 60,
                             "requested": 60, "excluded": 0, "capped": 30,
                             "stopped": None, "disabled": False}
    text = insights.render_text(rep)
    assert "Under-use: not evaluated" not in text
    assert "  10 episodes left out: the replay limit was reached before " \
           "them." in text
    assert "replay: 60 of 60 queries replayed, 30 not sent (replay limit " \
           "reached)" in text


def test_thrash_and_bm25_replays_have_separate_budgets():
    def one_ep(log, at, i):
        if i < 12:
            log.search(at + 10, "parseConfig value %d" % i, A)
            log.edit(at + 500, "settings.yaml")          # a miss to replay
        else:
            thrash_ep(log, at, i)
    kinds = []
    replay = insights.Replay(lambda rid, q, bm25: kinds.append(bm25) or [
        {"path": "settings.yaml", "returned": True}], cap=24)
    report(many(40, one_ep), replay)
    # 28 thrash episodes want 84 requests and get 24; the 12 missed searches
    # still get their 24 (each one without and with BM25)
    assert kinds.count(True) == 12 and len(kinds) == 48
    assert replay.requested == 48


def test_a_repo_that_is_gone_leaves_the_denominator():
    def replay(repo_id, query, use_bm25):
        if repo_id == "gone":
            return insights.REPO_GONE
        return confirms_on_gamma(repo_id, query, use_bm25)
    log = many(21, thrash_ep)
    old = Log(session="sess-old", repo="gone",
              start=log.start - timedelta(days=2))
    old.prompt(0, "A")
    thrash_ep(old, 0, 99)
    log.events = old.events + log.events
    rep = report(log, replay)
    assert rep["counts"]["unclear_reasons"]["repo_gone"] == 1
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    f = finding(rep, "under_use")
    assert (f["values"]["evaluated"], f["values"]["n"],
            f["values"]["repo_gone"], f["values"]["under_use_episodes"]) == (
        True, 21, 1, 21)
    text = insights.render_text(rep)
    assert "Under-use: not evaluated" not in text
    assert "  1 episodes left out: their repo is no longer enabled or has " \
           "no index." in text
    (ep,) = [e for e in episodes(log, replay) if e["repo_id"] == "gone"]
    assert (ep["label"], ep["reason"]) == ("unclear", "repo_gone")


@pytest.mark.parametrize("answer,line", [
    (insights.TIMEOUT,
     "replay: stopped after a request timed out; the rest were not sent"),
    (insights.WARMING,
     "replay: daemon warming (a replay makes an idle daemon load its model), "
     "run again"),
])
def test_nothing_is_sent_after_a_timeout_or_a_warming_answer(answer, line):
    calls = []
    replay = insights.Replay(lambda *a: calls.append(a) or answer)
    rep = report(many(25, thrash_ep), replay)
    assert len(calls) == 1 and replay.stopped == answer
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 25
    assert finding(rep, "under_use")["values"] == {"evaluated": False}
    assert rep["replay"]["stopped"] == answer
    text = insights.render_text(rep)
    assert "Under-use: not evaluated (replay unavailable)" in text
    assert "replay: 0 of 1 queries replayed\n" + line in text


def test_replay_stops_at_the_deadline_of_the_run():
    now = [0.0]

    def slow(repo_id, query, use_bm25):
        now[0] += 10.0                   # every request takes ten seconds
        return confirms_on_gamma(repo_id, query, use_bm25)
    replay = insights.Replay(slow, deadline_s=120.0, clock=lambda: now[0])
    rep = report(many(30, thrash_ep), replay)
    # requests start at 0, 10, ... 120 s: 13 are sent, then no more
    assert replay.requested == 13 and replay.stopped == "deadline"
    reasons = rep["counts"]["unclear_reasons"]
    assert reasons["replay_unavailable"] == 0 and reasons["replay_cap"] == 26
    assert rep["counts"]["labels"]["under_use"] == 4
    text = insights.render_text(rep)
    assert "replay: stopped at the time limit; the rest were not sent" in text
    assert "Under-use: not evaluated" not in text


def test_replay_says_why_it_returned_nothing():
    replay = insights.Replay(lambda rid, q, b: {
        "ok": [], "gone": insights.REPO_GONE, "bad": 7}.get(q), cap=4)
    assert replay("r", "ok", False) == [] and replay.last is None
    assert replay("r", "gone", False) is None and replay.last == "repo_gone"
    assert replay("r", "bad", False) is None and replay.last == "unavailable"
    assert replay("r", "none", False) is None and replay.last == "unavailable"
    assert replay("r", "none2", False) is None
    assert replay("r", "more", False) is None and replay.last == "cap"
    assert replay("r", "gone", False) is None and replay.last == "repo_gone"
    assert (replay.requested, replay.replayed, replay.capped) == (4, 1, 1)
    # the other kind has a budget of its own
    assert replay("r", "ok", True, kind="bm25") == []
    assert insights.Replay()("r", "q", False) is None


# ---- review round: scoring rules ------------------------------------------------
def test_a_log_line_cannot_pass_for_a_cleaned_event():
    """A raw line with a `_t` key is one more unusable line, not a crash."""
    log = Log()
    log.prompt(0, "A")
    log.search(10, "first query", A)
    log.read(12, "a.py")
    forged = [{"v": 2, "ts": log.ts(13), "_t": 1},
              {"v": 2, "ts": log.ts(14), "_t": 1, "type": "tool",
               "session_id": "sess-1"}]
    rep = insights.build_report(log.events + forged, RANGES)
    assert rep["counts"]["skipped_lines"] == 2
    assert rep["counts"]["labels"]["good_use"] == 1
    assert rep["counts"]["tool_events"] == 2
    tasks = insights.build_tasks(log.events + forged)
    assert sum(len(tk["events"]) for tk in tasks) == 2


def test_second_search_in_the_same_bash_call_is_a_research():
    log = Log()
    log.prompt(0, "A")
    log.record(10, "first query", A, session=None)
    log.record(11, "other words", A, session=None)
    log.attempt(11.2, "first query", "other words")
    first, second = one(log)["scored"]
    assert (first["outcome"], second["outcome"]) == ("miss", "unopened")


def test_same_term_grep_after_the_search_in_the_same_bash_call():
    log = Log()
    log.prompt(0, "A")
    log.record(10, "widget factory", A, session=None)
    log.bash(10.2, [("search", "code-search search", "widget factory", []),
                    ("grep", "grep", "widget", [])])
    assert one(log)["scored"][0]["outcome"] == "miss"
    # a grep before the search in the same call is not a signal
    log = Log()
    log.prompt(0, "A")
    log.record(10, "widget factory", A, session=None)
    log.bash(10.2, [("grep", "grep", "widget", []),
                    ("search", "code-search search", "widget factory", [])])
    assert one(log)["scored"][0]["outcome"] == "unopened"


def test_a_failed_read_or_grep_is_not_an_open():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "some words here", A)
    log.read(12, "a.py", ok=False)
    log.grep(13, "zzzz", path="b.py", ok=False)
    ep = one(log)
    assert ep["scored"][0]["outcome"] == "unopened"
    assert ep["label"] == "unclear"
    log.read(14, "a.py")
    assert one(log)["label"] == "good_use"


def test_a_hint_placed_record_does_not_hide_a_lost_search():
    log = Log()
    log.prompt(0, "A")
    log.attempt(10, "the lost query")              # no record came back
    log.record(400, "unrelated words", A)           # placed by session hint
    log.read(402, "a.py")
    ep = one(log)
    assert ep["search_unavailable"] is True
    assert (ep["label"], ep["reason"]) == ("unclear", "search_unavailable")


def test_bm25_finding_counts_only_what_bm25_adds():
    def one_ep(log, at, i):
        ident = i < 20
        log.search(at + 10, "parseConfig value %d" % i if ident
                   else "where is config parsed", A)
        if ident and i % 2 == 0:
            log.edit(at + 500, "settings.yaml")
        else:
            log.read(at + 12, "a.py")

    def replay(repo_id, query, use_bm25):
        # today's index returns the target for 4 of the 10 queries either
        # way; BM25 adds 3 more
        n = int(query.split()[-1])
        found = n < 8 or (use_bm25 and n < 14)
        return [{"path": "settings.yaml" if found else "no.py",
                 "returned": True}]
    rep = report(many(40, one_ep), replay)
    values = finding(rep, "miss_by_style")["values"]
    assert (values["bm25_replayed"], values["bm25_added"]) == (10, 3)
    assert "bm25_returned" not in values
    assert rep["replay"]["requested"] == 20
    assert ("  replay with BM25 on: 3 of 10 missed targets are returned only "
            "with BM25.\n  Replay uses the current index, so this is an "
            "upper bound.") in insights.render_text(rep)


def test_concentration_cause_comes_from_the_largest_category():
    def one_ep(log, at, i):
        log.search(at + 10, "some words here", A)
        log.edit(at + 500, "src/mod%d.py" % i if i < 12
                 else "conf/app%d.json" % i if i < 18 else "notes/n%d.md" % i)
    f = finding(report(many(20, one_ep)), "miss_concentration")
    assert [c["label"] for c in f["values"]["categories"]] == [
        "prod", "python", "json"]
    assert f["likely_cause_id"] == "language"      # python, not json

    def only_prod(log, at, i):
        log.search(at + 10, "some words here", A)
        log.edit(at + 500, "src/mod%d.%s" % (i, "py rb go ts c".split()[i % 5]))
    f = finding(report(many(20, only_prod)), "miss_concentration")
    assert [c["label"] for c in f["values"]["categories"]] == ["prod"]
    assert f["likely_cause_id"] is None


def test_events_of_repos_outside_the_registry_are_counted_and_said():
    log = Log()
    log.prompt(0, "A")
    log.search(10, "some words here", A)
    log.read(12, "a.py")
    rep = report(log, known_repos={REPO}, days=30)
    assert rep["counts"]["unregistered_events"] == 0
    text = insights.render_text(rep)
    assert "no longer in the registry" not in text
    assert "Window: the last 30 days, rolling. Dates are UTC." in text
    rep = report(log, known_repos={"cccccccccccccccc"})
    assert rep["counts"]["unregistered_events"] == 4
    assert rep["counts"]["labels"]["good_use"] == 1     # still used
    assert "Includes 4 events from repos that are no longer in the " \
           "registry." in insights.render_text(rep)


def test_timestamps_need_three_or_six_fraction_digits():
    """What datetime.fromisoformat reads on every supported Python, so a
    line is usable on 3.9 exactly when it is on 3.12."""
    good = ["2026-12-01T10:00:00Z", "2026-12-01T10:00:00.123Z",
            "2026-12-01T10:00:00.123456Z"]
    bad = ["2026-12-01T10:00:00.1Z", "2026-12-01T10:00:00.12Z",
           "2026-12-01T10:00:00.1234Z", "2026-12-01T10:00:00.12345Z"]
    events = [{"v": 2, "type": "session_start", "ts": ts, "session_id": "s"}
              for ts in good + bad]
    rep = insights.build_report(events, RANGES)
    assert rep["counts"]["skipped_lines"] == len(bad)


def test_hex_strings_pass_only_as_short_commits_and_protocols():
    log = Log()
    ev = log.session_start(0)
    ev["build"] = {"version": "2.0.0", "commit": REPO}       # a 16-hex id
    log.session_start(1)
    rep = report(log)
    assert rep["versions"]["build_commits"] == ["001d0eb"]
    assert insights._seal({"status": REPO, "build_commits": [REPO, "001d0eb"],
                           "protocols": ["0123abcd", "001d0eb"]}) == {
        "status": "other", "build_commits": ["other", "001d0eb"],
        "protocols": ["0123abcd", "other"]}

# ---- second review round ------------------------------------------------------
def test_repo_gone_items_are_not_counted_as_requested():
    """Nothing is sent for a repo that is gone: it is not in the replay
    line and does not use the budget."""
    replay = insights.Replay(lambda rid, q, b: insights.REPO_GONE
                             if rid == "gone" else [], cap=3)
    for i in range(5):
        assert replay("gone", "q%d" % i, False) is None
        assert replay.last == "repo_gone"
    assert (replay.requested, replay.replayed, replay.capped) == (0, 0, 0)
    for i in range(3):
        assert replay("here", "q%d" % i, False) == []
    assert (replay.requested, replay.replayed, replay.capped) == (3, 3, 0)

    def one_ep(log, at, i):
        log.grep(at + 5, "alpha%d" % i)
        log.glob(at + 6, "beta%d" % i)
        log.grep(at + 7, "gamma%d" % i)
        log.edit(at + 20, "target.py")
    rep = report(many(4, one_ep), lambda rid, q, b: insights.REPO_GONE)
    assert (rep["replay"]["requested"], rep["replay"]["replayed"]) == (0, 0)
    assert "replay: 0 of 0 queries replayed" in insights.render_text(rep)


@pytest.mark.parametrize("text", ["", "x" * 4097], ids=["empty", "long"])
def test_empty_or_too_long_text_is_never_sent(text):
    """`grep "" file` is stored as an empty pattern and the daemon takes at
    most 4096 characters: such a text is left out like an excluded one."""
    def one_ep(log, at, i):
        log.grep(at + 5, "alpha")
        log.glob(at + 6, text if i < 2 else "beta")
        log.grep(at + 7, "gamma")
        log.edit(at + 20, "target.py")
    sent = []

    def replay(repo_id, query, use_bm25):
        sent.append(query)
        return [{"path": "target.py" if query == "beta" else "no.py",
                 "returned": True}]
    rep = report(many(22, one_ep), replay)
    assert text not in sent and set(sent) == {"alpha", "beta", "gamma"}
    assert rep["counts"]["unclear_reasons"]["replay_excluded"] == 2
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    f = finding(rep, "under_use")
    assert f["values"]["evaluated"] is True
    assert (f["values"]["n"], f["values"]["excluded"]) == (20, 2)
    assert rep["replay"]["excluded"] == 1
    assert "not evaluated" not in insights.render_text(rep)
    assert insights.Replay(lambda *a: [])("r", "x" * 4096, False) == []


def test_a_refused_text_is_a_skip_not_an_unavailable_daemon():
    def one_ep(log, at, i):
        log.grep(at + 5, "refused" if i < 2 else "alpha")
        log.glob(at + 6, "beta")
        log.grep(at + 7, "gamma")
        log.edit(at + 20, "target.py")

    def replay(repo_id, query, use_bm25):
        if query == "refused":
            return insights.SKIPPED
        return [{"path": "target.py" if i_confirm(query) else "no.py",
                 "returned": True}]

    def i_confirm(query):
        return query == "alpha"
    rep = report(many(22, one_ep), replay)
    assert rep["counts"]["unclear_reasons"]["replay_excluded"] == 2
    assert rep["counts"]["unclear_reasons"]["replay_unavailable"] == 0
    f = finding(rep, "under_use")
    assert f["values"]["evaluated"] is True
    assert (f["values"]["n"], f["values"]["excluded"],
            f["values"]["under_use_episodes"]) == (20, 2, 20)
    assert rep["replay"]["excluded"] == 1
