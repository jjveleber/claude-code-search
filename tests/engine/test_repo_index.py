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
