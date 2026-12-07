import subprocess
import threading
from pathlib import Path
import pytest
from engine import paths, registry, repoident
from tests.engine.test_repoident import make_repo, _git


@pytest.fixture(autouse=True)
def csh(monkeypatch, tmp_path):
    monkeypatch.setenv("CODE_SEARCH_HOME", str(tmp_path / "csh"))


def test_resolve_unknown_repo(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.resolve(repo)
    assert not r.registered and not r.family_enabled
    assert r.repo_id == repoident.repo_id(repo)


def test_enable_registers_main_worktree(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    assert r.registered and r.family_enabled
    assert r.main_path == str(repo.resolve())
    r2 = registry.resolve(repo)
    assert r2.registered


def test_enable_from_worktree_registers_family_and_worktree(tmp_path):
    repo = make_repo(tmp_path)
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", cwd=repo)
    r = registry.enable(wt)
    assert r.family_enabled and r.registered
    assert r.main_path == str(repo.resolve())
    # main worktree not yet registered, but family enabled
    rm = registry.resolve(repo)
    assert rm.family_enabled and not rm.registered


def test_register_worktree_inherits_enablement(tmp_path):
    repo = make_repo(tmp_path)
    registry.enable(repo)
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", cwd=repo)
    r0 = registry.resolve(wt)
    assert r0.family_enabled and not r0.registered
    r = registry.register_worktree(wt)
    assert r.registered
    assert registry.resolve(wt).registered


def test_register_worktree_rejects_disabled_family(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(registry.NotEnabledError):
        registry.register_worktree(repo)


def test_disable_returns_repo_ids(tmp_path):
    repo = make_repo(tmp_path)
    registry.enable(repo)
    ids = registry.disable(repo)
    assert ids == [repoident.repo_id(repo)]
    assert not registry.resolve(repo).family_enabled


def test_disable_on_already_removed_family_returns_empty(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    # simulate a concurrent disable() winning the race: family removed
    # from the registry after our resolve() but before our pop().
    reg = registry.load()
    del reg["repos"][r.family_id]
    registry.save(reg)
    assert registry.disable(repo) == []


def test_concurrent_enable_does_not_lose_writes(tmp_path):
    repo_a = make_repo(tmp_path, name="repo_a")
    repo_b = make_repo(tmp_path, name="repo_b")

    def worker(repo):
        for _ in range(20):
            registry.enable(repo)

    t1 = threading.Thread(target=worker, args=(repo_a,))
    t2 = threading.Thread(target=worker, args=(repo_b,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert registry.resolve(repo_a).registered
    assert registry.resolve(repo_b).registered
    reg = registry.load()
    assert len(reg["repos"]) == 2


def test_enable_bm25_upgrades_already_enabled_family(tmp_path):
    repo = make_repo(tmp_path)
    registry.enable(repo)
    assert registry.resolve(repo).bm25 is False

    r = registry.enable(repo, bm25=True)
    assert r.bm25 is True
    assert registry.resolve(repo).bm25 is True

    # persisted to disk, not just returned in-memory
    reg = registry.load()
    fam = reg["repos"][repoident.repo_id(repo)]
    assert fam["bm25"] is True


def test_gc_reaps_dead_paths(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    registry.enable(repo)
    rid = repoident.repo_id(repo)
    reg = registry.load()
    # simulate: path deleted and marked dead 8 days ago
    fam = next(iter(reg["repos"].values()))
    fam["worktrees"][rid]["path"] = str(tmp_path / "gone")
    fam["worktrees"][rid]["dead_since"] = "2026-06-01T00:00:00+00:00"
    registry.save(reg)
    reaped = registry.gc(days=7)
    assert reaped == [rid]


# ---- search settings (step 11; spec 5.5) -------------------------------------
def test_resolve_defaults_when_search_is_absent(tmp_path):
    repo = make_repo(tmp_path)
    assert registry.resolve(repo).bm25_weight == 1.0     # not enabled
    assert registry.resolve(tmp_path).bm25_weight == 1.0  # not a repo
    r = registry.enable(repo)
    assert (r.bm25, r.bm25_weight) == (False, 1.0)
    assert "search" not in registry.load()["repos"][r.family_id]


def test_set_search_settings_round_trip(tmp_path):
    repo = make_repo(tmp_path)
    other = make_repo(tmp_path, name="other")
    r = registry.enable(repo)
    registry.enable(other, bm25=True)
    other_before = dict(registry.load()["repos"][repoident.repo_id(other)])
    tuned = {"at": "2026-12-20T10:00:00Z", "queries": 84,
             "mrr_before": 0.52, "mrr_after": 0.61,
             "previous": {"bm25": False, "bm25_weight": 1.0}}
    registry.set_search_settings(repo, True, 2, tuned)
    fam = registry.load()["repos"][r.family_id]
    assert fam["bm25"] is True
    assert fam["search"] == {"bm25_weight": 2.0, "tuned": tuned}
    assert isinstance(fam["search"]["bm25_weight"], float)
    assert set(fam) == {"main_path", "enabled_at", "bm25", "worktrees",
                        "search"}
    r2 = registry.resolve(repo)
    assert (r2.bm25, r2.bm25_weight, r2.registered) == (True, 2.0, True)
    # a worktree of the family resolves to the same settings
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", cwd=repo)
    rw = registry.resolve(wt)
    assert (rw.bm25, rw.bm25_weight) == (True, 2.0)
    # tuned=None removes `search`: the weight is the default again
    registry.set_search_settings(wt, False, 1.0, None)
    fam = registry.load()["repos"][r.family_id]
    assert "search" not in fam and fam["bm25"] is False
    assert registry.resolve(repo).bm25_weight == 1.0
    # the other family was never touched
    assert registry.load()["repos"][repoident.repo_id(other)] == other_before
    # enable after tuning keeps the settings
    registry.set_search_settings(repo, True, 0.5, tuned)
    registry.enable(repo)
    r3 = registry.resolve(repo)
    assert (r3.bm25, r3.bm25_weight) == (True, 0.5)


def test_set_search_settings_needs_an_enabled_family(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(registry.NotEnabledError):
        registry.set_search_settings(repo, True, 1.0, {})
    assert registry.load() == {"repos": {}}


@pytest.mark.parametrize("search", [
    None, "zq", [], {}, {"bm25_weight": "2.0"}, {"bm25_weight": None},
    {"bm25_weight": 0}, {"bm25_weight": -1.5}, {"bm25_weight": True},
    {"bm25_weight": float("nan")}, {"bm25_weight": float("inf")},
    {"bm25_weight": 1e308}, {"bm25_weight": 100.5}, {"bm25_weight": 101},
    {"bm25_weight": 10 ** 400}, {"bm25_weight": -10 ** 400},
    {"bm25_weight": 5e-324}, {"bm25_weight": 0.009},
    {"bm25_weight": [2.0]}])
def test_resolve_ignores_an_unusable_weight(tmp_path, search):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    reg = registry.load()
    reg["repos"][r.family_id]["search"] = search
    registry.save(reg)
    assert registry.resolve(repo).bm25_weight == 1.0


def test_valid_weight_is_a_real_number_from_one_hundredth_to_100():
    for w, want in ((2, 2.0), (0.5, 0.5), (100, 100.0), (0.01, 0.01)):
        got = registry.valid_weight(w)
        assert got == want and isinstance(got, float)
    for w in (0, -1, 0.0099, 1e-9, 5e-324, 100.0001, 10 ** 400,
              float("nan"), float("inf"),
              float("-inf"), True, False, None, "1.0", [1.0], {}):
        assert registry.valid_weight(w) is None, w


@pytest.mark.parametrize("bm25", ["yes", 1, None, ["x"], {"a": 1}, 0, "zq"])
def test_resolve_takes_only_a_real_true_for_bm25(tmp_path, bm25):
    """The indexer, search and tune all read `Resolved.bm25`: a truthy
    value that is not `true` must not build a corpus that no search uses."""
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    reg = registry.load()
    reg["repos"][r.family_id]["bm25"] = bm25
    registry.save(reg)
    assert registry.resolve(repo).bm25 is False


def test_previous_is_read_from_the_entry_under_the_lock(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.enable(repo, bm25=True)
    # the caller's own idea of `previous` is not used
    stale = {"at": "t", "previous": {"bm25": False, "bm25_weight": 7.0}}
    assert registry.set_search_settings(repo, False, 1.0, stale) == {
        "bm25": True, "bm25_weight": 1.0, "kept": False}
    fam = registry.load()["repos"][r.family_id]
    assert fam["search"]["tuned"] == {
        "at": "t", "previous": {"bm25": True, "bm25_weight": 1.0}}
    assert stale["previous"]["bm25_weight"] == 7.0      # not modified
    # a second write keeps the first `previous`
    assert registry.set_search_settings(repo, True, 2.0, {"at": "u"}) == {
        "bm25": False, "bm25_weight": 1.0, "kept": True}
    fam = registry.load()["repos"][r.family_id]
    assert fam["search"]["tuned"]["previous"] == {"bm25": True,
                                                  "bm25_weight": 1.0}


def test_reset_search_settings(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    before = paths.registry_path().read_bytes()
    assert registry.reset_search_settings(repo) is None
    assert paths.registry_path().read_bytes() == before
    registry.set_search_settings(repo, True, 2.0, {"at": "t"})
    assert registry.reset_search_settings(repo) == {
        "bm25": True, "bm25_weight": 2.0, "restored": False,
        "readable": True}
    fam = registry.load()["repos"][r.family_id]
    assert "search" not in fam and fam["bm25"] is False
    # saved values that cannot be read: `bm25` stays, `search` goes
    reg = registry.load()
    reg["repos"][r.family_id].update(bm25=True, search={
        "bm25_weight": 10 ** 400, "tuned": {"previous": "zq"}})
    registry.save(reg)
    assert registry.reset_search_settings(repo) == {
        "bm25": True, "bm25_weight": 1.0, "restored": True,
        "readable": False}
    assert "search" not in registry.load()["repos"][r.family_id]
    with pytest.raises(registry.NotEnabledError):
        registry.reset_search_settings(make_repo(tmp_path, name="plain"))


def test_worktree_paths_lists_the_registered_worktrees_that_exist(tmp_path):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    wt = tmp_path / "wt"
    _git("worktree", "add", str(wt), "-b", "feat", cwd=repo)
    registry.register_worktree(wt)
    assert registry.worktree_paths(r.family_id) == [
        str(repoident.repo_root(repo)), str(repoident.repo_root(wt))]
    import shutil
    shutil.rmtree(wt)
    assert registry.worktree_paths(r.family_id) == [
        str(repoident.repo_root(repo))]
    assert registry.worktree_paths("f" * 16) == []
    reg = registry.load()
    reg["repos"][r.family_id]["worktrees"] = "zq"
    registry.save(reg)
    assert registry.worktree_paths(r.family_id) == []
