import json
import threading
import time
import pytest
from pathlib import Path
from tests.engine.test_repoident import make_repo, _git

pytestmark = pytest.mark.slow  # loads the embedding model once per session

from engine.repo_index import RepoIndex, clone_index


@pytest.fixture(scope="module")
def indexed(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ri")
    repo = make_repo(tmp)
    (repo / "auth.py").write_text(
        "def authenticate(user, password):\n    return user == 'admin'\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_auth.py").write_text(
        "def test_authenticate():\n    assert True\n")
    _git("add", ".", cwd=repo)
    idx_dir = tmp / "idx"
    ri = RepoIndex(repo, idx_dir)
    stats = ri.index()
    return repo, idx_dir, ri, stats


def test_index_reports_stats(indexed):
    _, _, _, stats = indexed
    assert stats["upserted"] > 0 and stats["deleted"] == 0


def test_search_finds_auth_with_relative_path(indexed):
    _, _, ri, _ = indexed
    results = ri.search("user authentication check")
    assert results, "expected at least one result"
    paths = [r[0] for r in results]
    assert "auth.py" in paths
    assert all(not Path(p).is_absolute() for p in paths)


def test_search_labels_file_type(indexed):
    _, _, ri, _ = indexed
    results = ri.search("test authenticate", all_files=False)
    types = {r[0]: r[4] for r in results}
    if "tests/test_auth.py" in types:
        assert types["tests/test_auth.py"] == "test"


def test_incremental_reindex_skips_unchanged(indexed):
    _, _, ri, _ = indexed
    stats2 = ri.index()
    assert stats2["upserted"] == 0 and stats2["deleted"] == 0


def test_index_never_depends_on_cwd(indexed, tmp_path, monkeypatch):
    repo, idx_dir, _, _ = indexed
    monkeypatch.chdir(tmp_path)  # anywhere but the repo
    ri = RepoIndex(repo, idx_dir)
    assert ri.search("authentication")  # works from foreign cwd


def test_clone_index_then_catch_up(indexed, tmp_path_factory):
    repo, idx_dir, _, _ = indexed
    tmp = tmp_path_factory.mktemp("clone")
    dst = tmp / "idx2"
    clone_index(idx_dir, dst)
    ri2 = RepoIndex(repo, dst)
    stats = ri2.index()  # catch-up on identical tree: nothing to do
    assert stats["upserted"] == 0 and stats["deleted"] == 0
    assert ri2.search("authentication")


def test_concurrent_load_bm25_no_torn_read(tmp_path, monkeypatch):
    """#36: _bm25_loaded must be set AFTER the corpus is built, under a lock,
    so a concurrent caller never observes loaded=True with _bm25 still None
    (a transient degrade to semantic-only)."""
    idx = tmp_path / "idx"
    idx.mkdir()
    (idx / "bm25_corpus.json").write_text(json.dumps({"c1": "hello world"}))
    ri = RepoIndex(tmp_path, idx)

    entered = threading.Event()
    release = threading.Event()
    import rank_bm25
    real = rank_bm25.BM25Okapi

    def slow(*a, **k):
        entered.set()
        release.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(rank_bm25, "BM25Okapi", slow)

    a_result = {}
    b_result = {}
    ta = threading.Thread(target=lambda: a_result.__setitem__("v", ri._load_bm25()))
    ta.start()
    assert entered.wait(5), "builder thread never entered corpus build"
    # Concurrent caller while the builder is still constructing the corpus:
    tb = threading.Thread(target=lambda: b_result.__setitem__("v", ri._load_bm25()))
    tb.start()
    time.sleep(0.1)
    release.set()
    ta.join(5)
    tb.join(5)
    assert a_result["v"] is not None
    assert b_result["v"] is not None, \
        "concurrent search saw a torn semantic-only state"


def test_invalidate_caches_serializes_with_builder(tmp_path, monkeypatch):
    """#36 follow-up: invalidate_caches must take _bm25_lock, else it can
    interleave between the builder's two stores and leave a persistent
    (loaded=True, _bm25=None) state that disables BM25 until the next reindex."""
    idx = tmp_path / "idx"
    idx.mkdir()
    (idx / "bm25_corpus.json").write_text(json.dumps({"c1": "hello world"}))
    ri = RepoIndex(tmp_path, idx)

    entered = threading.Event()
    release = threading.Event()
    import rank_bm25
    real = rank_bm25.BM25Okapi

    def slow(*a, **k):
        entered.set()
        release.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(rank_bm25, "BM25Okapi", slow)

    threading.Thread(target=ri._load_bm25, daemon=True).start()
    assert entered.wait(5), "builder never entered corpus build"

    inv_done = threading.Event()
    threading.Thread(
        target=lambda: (ri.invalidate_caches(), inv_done.set()),
        daemon=True).start()
    # While the builder holds _bm25_lock, invalidate must NOT complete.
    assert not inv_done.wait(0.3), \
        "invalidate_caches mutated bm25 state without holding _bm25_lock"
    release.set()
    assert inv_done.wait(5)


def test_count_does_not_create_index_dir(tmp_path):
    """#30 follow-up: a read (count) must not materialize the index dir — that
    side effect races the queued seed-clone's `not my_idx.exists()` guard."""
    idx = tmp_path / "idx"   # intentionally absent
    ri = RepoIndex(tmp_path, idx)
    assert ri.count() == 0
    assert not idx.exists(), "count() created the index dir on a read path"


def test_chroma_client_created_once_under_concurrent_access(tmp_path, monkeypatch):
    # Search thread (count) and index worker both call _chroma() on a fresh
    # index. Two clients for one path made chromadb drop the shared system:
    # KeyError(<index path>) on the first real `code-search enable`.
    import threading
    import time
    from engine import repo_index

    created = []

    def slow_client(path, **kwargs):
        time.sleep(0.05)          # widen the check-then-create window
        created.append(path)
        return object()

    monkeypatch.setattr(repo_index.chromadb, "PersistentClient", slow_client)
    ri = repo_index.RepoIndex(tmp_path, tmp_path / "idx")
    got = []
    threads = [threading.Thread(target=lambda: got.append(ri._chroma()))
               for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(created) == 1
    assert len({id(c) for c in got}) == 1


def test_close_releases_index_so_purge_is_real(tmp_path):
    # disable --purge = close() then rmtree(index_dir). A later RepoIndex on
    # the same path in the same process must see an empty index, not the
    # deleted one served from chromadb's per-path cache.
    import shutil
    from engine import repo_index

    idx = tmp_path / "idx"
    ri = repo_index.RepoIndex(tmp_path, idx)
    col = ri._chroma().get_or_create_collection(repo_index.COLLECTION_NAME)
    col.add(ids=["a"], documents=["x"], embeddings=[[0.1, 0.2, 0.3]])
    assert ri.count() == 1
    ri.close()
    shutil.rmtree(idx)

    ri2 = repo_index.RepoIndex(tmp_path, idx)
    assert ri2.count() == 0
    col2 = ri2._chroma().get_or_create_collection(repo_index.COLLECTION_NAME)
    col2.add(ids=["b"], documents=["y"], embeddings=[[0.1, 0.2, 0.3]])
    assert (idx / "chroma.sqlite3").exists()
    ri2.close()


def test_close_during_index_is_deferred_until_it_finishes(tmp_path):
    # The daemon prunes a watch whose session pid is gone (always true after a
    # bare `code-search enable`) and closes its RepoIndex while the first
    # index job is still running. That close must wait for the job.
    from engine import repo_index

    ri = repo_index.RepoIndex(tmp_path, tmp_path / "idx")
    with ri._in_use():
        col = ri._chroma().get_or_create_collection(repo_index.COLLECTION_NAME)
        ri.close()                       # arrives mid-job
        assert ri._client is not None    # still usable by the running job
        col.add(ids=["a"], documents=["x"], embeddings=[[0.1, 0.2, 0.3]])
        assert col.count() == 1
    assert ri._client is None            # closed once the job left
    assert ri.count() == 1               # data persisted; reopens cleanly
    ri.close()
    assert ri._client is None


def test_reuse_after_close_does_not_leak_the_client(tmp_path):
    # prune closes a RepoIndex before its queued job ever opened it; the job
    # then indexes on the dropped object. That late open must close itself,
    # or chromadb keeps the path cached and a later purge is not real.
    import shutil
    from engine import repo_index

    idx = tmp_path / "idx"
    orphan = repo_index.RepoIndex(tmp_path, idx)
    orphan.close()                           # prune: nothing open yet
    with orphan._in_use():                   # the job runs afterwards
        col = orphan._chroma().get_or_create_collection(
            repo_index.COLLECTION_NAME)
        col.add(ids=["a"], documents=["x"], embeddings=[[0.1, 0.2, 0.3]])
    assert orphan.is_closed()

    shutil.rmtree(idx)                       # purge
    fresh = repo_index.RepoIndex(tmp_path, idx)
    assert fresh.count() == 0
    col = fresh._chroma().get_or_create_collection(repo_index.COLLECTION_NAME)
    col.add(ids=["b"], documents=["y"], embeddings=[[0.1, 0.2, 0.3]])
    assert (idx / "chroma.sqlite3").exists()
    fresh.close()


def test_index_search_count_hold_the_index_open(tmp_path, monkeypatch):
    # The deferred close only protects calls that register as users.
    from engine import repo_index

    ri = repo_index.RepoIndex(tmp_path, tmp_path / "idx")
    seen = []
    monkeypatch.setattr(ri, "_index", lambda *a: seen.append(ri._users))
    monkeypatch.setattr(ri, "_search", lambda *a: seen.append(ri._users))
    ri.index()
    ri.search("q")
    assert seen == [1, 1]
    assert ri._users == 0


# ---- usage-log trace (schema v2 search record) ------------------------------
def test_search_trace_candidates_are_ranked_in_fused_order(indexed):
    _, _, ri, _ = indexed
    plain = ri.search("user authentication check", n_results=1)
    trace = {}
    traced = ri.search("user authentication check", n_results=1, trace=trace)
    assert traced == plain, "trace must not change the return value"
    cands = trace["candidates"]
    assert len(cands) == 3, "every chunk is a candidate, not only the returned"
    assert [c["rank"] for c in cands] == [1, 2, 3]
    assert [c["returned"] for c in cands] == [True, False, False]
    assert [c["sem_rank"] for c in cands] == [1, 2, 3]
    dists = [c["sem_dist"] for c in cands]
    assert dists == sorted(dists) and all(isinstance(d, float) for d in dists)
    assert trace["bm25_active"] is False and trace["filter"] == "file_type"
    assert trace["n_candidates"] == 3
    for c in cands:
        assert set(c) == {"rank", "returned", "chunk_id", "path", "start_line",
                          "end_line", "file_type", "lang", "hash", "sem_rank",
                          "sem_dist", "bm25_rank", "bm25_score", "rrf"}
        assert c["chunk_id"] == c["path"] + "::0"
        assert c["bm25_rank"] is None and c["bm25_score"] is None
        assert c["rrf"] is None
        assert len(c["hash"]) == 16 and int(c["hash"], 16) >= 0
        assert c["lang"] == "python" and c["file_type"] in ("prod", "test")
        assert c["start_line"] >= 1 and c["end_line"] >= c["start_line"]
    assert "block" not in cands[0], "block is the daemon's to compute"
    # chunk text is never part of the trace
    assert "admin" not in json.dumps(trace)


def test_search_trace_filter_none_with_all_files(indexed):
    _, _, ri, _ = indexed
    trace = {}
    ri.search("authentication", all_files=True, trace=trace)
    assert trace["filter"] == "none"


def test_index_writes_index_meta(indexed):
    _, idx_dir, ri, _ = indexed
    meta = json.loads((idx_dir / "index_meta.json").read_text())
    assert set(meta) == {"indexed_at"}
    first = meta["indexed_at"]
    assert len(first) == 24 and first.endswith("Z")
    time.sleep(0.01)
    ri.index()
    again = json.loads((idx_dir / "index_meta.json").read_text())["indexed_at"]
    assert again > first, "rewritten at the end of every index run"


def test_search_trace_with_bm25_is_not_truncated(tmp_path):
    repo = make_repo(tmp_path)
    for i in range(30):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(request):\n    return dispatch_{i}(request)\n")
    (repo / "widget.py").write_text(
        "def zebra_crossing_signal():\n    return 'walk'\n")
    _git("add", ".", cwd=repo)
    ri = RepoIndex(repo, tmp_path / "idx")
    ri.index(use_bm25=True)
    plain = ri.search("zebra crossing signal", n_results=10, use_bm25=True)
    trace = {}
    traced = ri.search("zebra crossing signal", n_results=10, use_bm25=True,
                       trace=trace)
    ri.close()
    assert traced == plain
    cands = trace["candidates"]
    assert trace["bm25_active"] is True
    assert trace["n_candidates"] == 32          # min(10 * 4, 32 chunks)
    assert len(cands) == 32, "every fused candidate, not just the top 10"
    assert [c["rank"] for c in cands] == list(range(1, 33))
    assert [c["returned"] for c in cands] == [True] * 10 + [False] * 22
    assert all(isinstance(c["rrf"], float) for c in cands)
    rrfs = [c["rrf"] for c in cands]
    assert rrfs == sorted(rrfs, reverse=True), "fused order is rrf order"
    assert sorted(c["bm25_rank"] for c in cands) == list(range(1, 33))
    assert all(isinstance(c["bm25_score"], float) for c in cands)
    by_bm25 = sorted(cands, key=lambda c: c["bm25_rank"])
    assert by_bm25[0]["path"] == "widget.py"
    scores = [c["bm25_score"] for c in by_bm25]
    assert scores == sorted(scores, reverse=True)
    by_sem = sorted(cands, key=lambda c: c["sem_rank"])
    dists = [c["sem_dist"] for c in by_sem]
    assert dists == sorted(dists)
    top = cands[0]
    assert top["rrf"] == pytest.approx(
        1.0 / (60 + top["sem_rank"]) + 1.0 / (60 + top["bm25_rank"]))


def test_no_stale_corpus_after_a_period_with_bm25_off(tmp_path):
    """The reviewer's scenario: a symbol moves between files while BM25 is
    off (after `tune --apply` or `--reset`). An index run without BM25
    removes the stored corpus, so nothing can fuse the old text later: not
    a `--bm25` search, not the replay of "bm25 on", and not the search
    after BM25 is turned on again."""
    repo = make_repo(tmp_path)
    for i in range(30):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(request):\n    return dispatch_{i}(request)\n")
    (repo / "widget.py").write_text(
        "def zebra_crossing_signal():\n    return 'walk'\n")
    (repo / "other.py").write_text("def unrelated_thing():\n    return 1\n")
    _git("add", ".", cwd=repo)
    idx = tmp_path / "idx"
    corpus = idx / "bm25_corpus.json"
    ri = RepoIndex(repo, idx)

    def bm25_ranks(**kw):
        trace = {}
        ri.search("zebra_crossing_signal", n_results=5, use_bm25=True,
                  trace=trace, **kw)
        ranks = {c["path"]: c["bm25_rank"] for c in trace["candidates"]}
        return trace["bm25_active"], ranks.get("widget.py"), \
            ranks.get("other.py")
    ri.index(use_bm25=True)
    active, widget, other = bm25_ranks()
    assert active and widget == 1 and other != 1
    # BM25 goes off; the symbol moves; the file change is indexed
    (repo / "widget.py").write_text("def nothing_here():\n    return 0\n")
    (repo / "other.py").write_text(
        "def zebra_crossing_signal():\n    return 'moved here'\n")
    ri.index(use_bm25=False)
    assert not corpus.exists(), "a corpus left here goes stale"
    assert ri._bm25 is None and not ri._bm25_loaded
    # `search --bm25` now behaves as in a repo that never had BM25
    assert bm25_ranks()[0] is False
    # the replay of "bm25 on" reads the index, not an old file
    active, widget, other = bm25_ranks(replay_bm25=True)
    assert active and other == 1 and widget != 1
    assert not corpus.exists()
    # BM25 on again: the corpus is built from the index as it is now
    ri.index(use_bm25=True)
    stored = json.loads(corpus.read_text())
    assert "zebra_crossing_signal" in stored["other.py::0"]
    assert "zebra_crossing_signal" not in stored["widget.py::0"]
    active, widget, other = bm25_ranks()
    assert active and other == 1 and widget != 1
    # a run without BM25 in an index that never had a corpus: no error
    ri.index(use_bm25=False)
    ri.index(use_bm25=False)
    ri.close()


# ---- replay-only BM25 (insights and eval; spec 4.7) --------------------------
def test_replay_bm25_is_built_in_memory_and_never_used_by_a_real_search(
        indexed, monkeypatch):
    from engine import repo_index
    _, idx_dir, ri, _ = indexed
    ri.invalidate_caches()
    before = sorted(p.name for p in idx_dir.iterdir())
    assert "bm25_corpus.json" not in before
    trace = {}
    ri.search("authenticate", use_bm25=True, trace=trace, replay_bm25=True)
    assert trace["bm25_active"] is True
    assert all(c["bm25_rank"] is not None for c in trace["candidates"])
    # nothing written, and the cache a real search reads is still empty
    assert sorted(p.name for p in idx_dir.iterdir()) == before
    assert ri._bm25 is None and ri._replay_bm25 is not None
    real = {}
    plain = ri.search("authenticate", use_bm25=True, trace=real)
    assert real["bm25_active"] is False
    assert plain == ri.search("authenticate")
    # semantic-only replay does not touch BM25 at all
    ri.invalidate_caches()
    assert ri._replay_bm25 is None
    ri.search("authenticate", trace={}, replay_bm25=True)
    assert ri._replay_bm25 is None
    # above the cap there is no in-memory build
    monkeypatch.setattr(repo_index, "REPLAY_BM25_MAX_CHUNKS", 1)
    with pytest.raises(repo_index.ReplayBM25Unavailable):
        ri.search("authenticate", use_bm25=True, trace={}, replay_bm25=True)
    assert ri._replay_bm25 is None


def test_search_trace_bm25_only_candidate_and_filtered_chunk(tmp_path):
    """Two trace cases the fused list can hold: a chunk that only BM25 found
    (no semantic rank or distance), and a BM25 hit that the file filter drops
    (never a candidate, and the ranks stay 1..n)."""
    repo = make_repo(tmp_path)
    for i in range(30):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(request):\n    return dispatch_{i}(request)\n")
    (repo / "NOTES.md").write_text(
        "# quokka\nquokka quokka marsupial notes quokka\n")
    _git("add", ".", cwd=repo)
    ri = RepoIndex(repo, tmp_path / "idx")
    ri.index(use_bm25=True)
    plain = ri.search("quokka", n_results=1, use_bm25=True)
    trace = {}
    traced = ri.search("quokka", n_results=1, use_bm25=True, trace=trace)
    ri.close()
    assert traced == plain
    cands = trace["candidates"]
    assert trace["bm25_active"] is True and trace["n_candidates"] == 4
    assert trace["filter"] == "file_type"
    # the doc chunk is BM25's best hit and is filtered out
    assert all(c["path"] != "NOTES.md" for c in cands)
    assert all(c["file_type"] in ("prod", "test") for c in cands)
    assert [c["rank"] for c in cands] == list(range(1, len(cands) + 1))
    assert [c["returned"] for c in cands] == [True] + [False] * (len(cands) - 1)
    assert len(cands) <= 8
    bm25_only = [c for c in cands if c["sem_rank"] is None]
    assert bm25_only, "expected a chunk that only BM25 put in the list"
    for c in bm25_only:
        assert c["sem_dist"] is None
        assert isinstance(c["bm25_rank"], int)
        assert isinstance(c["bm25_score"], float)
        assert c["rrf"] == pytest.approx(1.0 / (60 + c["bm25_rank"]))
    sem_only = [c for c in cands if c["bm25_rank"] is None]
    for c in sem_only:
        assert c["bm25_score"] is None and isinstance(c["sem_dist"], float)
        assert c["rrf"] == pytest.approx(1.0 / (60 + c["sem_rank"]))
    assert len(bm25_only) + len(sem_only) < len(cands) or sem_only


# ---- BM25 fusion weight (step 11; spec 5.1) ----------------------------------
def _rrf_merge_before_step_11(semantic_ids, bm25_ids, k=60):
    """The fusion as it was before the weight existed, kept here to pin
    that weight 1.0 changes nothing."""
    scores = {}
    for rank, cid in enumerate(semantic_ids, 1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    for rank, cid in enumerate(bm25_ids, 1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda c: scores[c], reverse=True)


def test_rrf_weight_one_is_the_unweighted_fusion():
    import random
    from engine.repo_index import _rrf_merge
    rng = random.Random(7)
    ids = ["c%d" % i for i in range(60)]
    for _ in range(200):
        sem = rng.sample(ids, rng.randint(0, 40))
        bm = rng.sample(ids, rng.randint(0, 40))
        want = _rrf_merge_before_step_11(sem, bm)
        assert _rrf_merge(sem, bm) == want
        assert _rrf_merge(sem, bm, bm25_weight=1.0) == want


def test_rrf_weight_moves_bm25_candidates():
    from engine.repo_index import _rrf_merge
    sem, bm = ["a", "b", "c", "d"], ["x", "c"]
    assert _rrf_merge(sem, bm) == ["c", "a", "x", "b", "d"]
    # a large weight: BM25's own order first, then the rest
    assert _rrf_merge(sem, bm, bm25_weight=100.0) == ["x", "c", "a", "b", "d"]
    # a small weight: the BM25-only chunk falls behind every semantic one
    assert _rrf_merge(sem, bm, bm25_weight=0.01) == ["a", "b", "c", "d", "x"]


def test_search_bm25_weight(tmp_path):
    repo = make_repo(tmp_path)
    for i in range(30):
        (repo / f"mod{i}.py").write_text(
            f"def handler_{i}(request):\n    return dispatch_{i}(request)\n")
    (repo / "widget.py").write_text(
        "def zebra_crossing_signal():\n    return 'walk'\n")
    _git("add", ".", cwd=repo)
    ri = RepoIndex(repo, tmp_path / "idx")
    ri.index(use_bm25=True)
    # a query about the handlers that also names the zebra: the widget chunk
    # is BM25's best hit and far down the semantic list
    q = "handler request dispatch zebra"
    base, one, heavy, light = {}, {}, {}, {}
    r_base = ri.search(q, n_results=3, use_bm25=True, trace=base)
    r_one = ri.search(q, n_results=3, use_bm25=True, trace=one,
                      bm25_weight=1.0)
    ri.search(q, n_results=3, use_bm25=True, trace=heavy, bm25_weight=1000.0)
    ri.search(q, n_results=3, use_bm25=True, trace=light, bm25_weight=0.02)
    plain = {}
    r_plain = ri.search(q, n_results=3, trace=plain)
    r_plain_weighted = ri.search(q, n_results=3, bm25_weight=1000.0)
    ri.close()

    # weight 1.0 is today's ranking, exactly: results, order and scores
    assert r_one == r_base and one == base
    sem = [c["chunk_id"] for c in sorted(
        (c for c in base["candidates"] if c["sem_rank"]),
        key=lambda c: c["sem_rank"])]
    bm = [c["chunk_id"] for c in sorted(
        (c for c in base["candidates"] if c["bm25_rank"]),
        key=lambda c: c["bm25_rank"])]
    assert [c["chunk_id"] for c in base["candidates"]] \
        == _rrf_merge_before_step_11(sem, bm)

    def rank_of(trace, path="widget.py"):
        return next(c["rank"] for c in trace["candidates"]
                    if c["path"] == path)
    widget = next(c for c in base["candidates"] if c["path"] == "widget.py")
    assert widget["bm25_rank"] == 1
    assert widget["sem_rank"] is None or widget["sem_rank"] > 1
    # a large weight moves BM25's best chunk to the top, a small one down
    assert rank_of(heavy) == 1
    assert rank_of(light) > rank_of(base) >= rank_of(heavy)
    assert [c["chunk_id"] for c in heavy["candidates"]][:len(bm)] == bm
    top = heavy["candidates"][0]
    assert top["rrf"] == pytest.approx(
        (1.0 / (60 + top["sem_rank"]) if top["sem_rank"] else 0.0)
        + 1000.0 / (60 + top["bm25_rank"]))
    # without BM25 the weight has nothing to act on
    assert r_plain_weighted == r_plain
    assert all(c["rrf"] is None for c in plain["candidates"])


def test_a_slow_replay_bm25_build_blocks_nobody(indexed, monkeypatch):
    """While a replay builds its in-memory BM25, invalidate_caches() and a
    live --bm25 search do not wait for it, and a build that an invalidation
    overtook is not published (review I5)."""
    import threading
    import time
    from engine import repo_index
    _, _idx_dir, ri, _ = indexed
    ri.invalidate_caches()
    started, release = threading.Event(), threading.Event()
    real = repo_index._tokenize_for_bm25

    def slow(text):
        if threading.current_thread().name == "replay-build":
            started.set()
            assert release.wait(30)
        return real(text)
    monkeypatch.setattr(repo_index, "_tokenize_for_bm25", slow)
    done = {}

    def build():
        trace = {}
        ri.search("authenticate", use_bm25=True, trace=trace,
                  replay_bm25=True)
        done["bm25_active"] = trace["bm25_active"]
    t = threading.Thread(target=build, name="replay-build")
    t.start()
    assert started.wait(30)
    try:
        gen = ri._replay_gen
        start = time.monotonic()
        ri.invalidate_caches()                   # the index worker's call
        real_trace = {}
        ri.search("authenticate", use_bm25=True, trace=real_trace)
        waited = time.monotonic() - start
        assert t.is_alive(), "the replay build is still in flight"
        assert not ri._bm25_lock.locked() and not ri._replay_lock.locked()
        assert waited < 5 and real_trace["bm25_active"] is False
        assert ri._replay_gen == gen + 1
    finally:
        release.set()
        t.join(30)
    # the replay got its answer, but the overtaken build was not kept
    assert done == {"bm25_active": True}
    assert ri._replay_bm25 is None
    # with no invalidation in between it is kept, and reused
    ri.search("authenticate", use_bm25=True, trace={}, replay_bm25=True)
    kept = ri._replay_bm25
    assert kept is not None
    ri.search("something else", use_bm25=True, trace={}, replay_bm25=True)
    assert ri._replay_bm25 is kept


def test_replay_bm25_is_dropped_when_idle(indexed, monkeypatch):
    from engine import repo_index
    _, _idx_dir, ri, _ = indexed
    ri.invalidate_caches()
    ri.search("authenticate", use_bm25=True, trace={}, replay_bm25=True)
    assert ri._replay_bm25 is not None
    ri.drop_idle_replay_bm25()                   # used a moment ago: kept
    assert ri._replay_bm25 is not None
    now = repo_index.time.monotonic()
    monkeypatch.setattr(repo_index.time, "monotonic",
                        lambda: now + repo_index.REPLAY_BM25_IDLE_S + 1)
    ri.drop_idle_replay_bm25()
    assert ri._replay_bm25 is None
    assert repo_index.REPLAY_BM25_MAX_CHUNKS == 20000
    assert repo_index.REPLAY_BM25_IDLE_S == 60
