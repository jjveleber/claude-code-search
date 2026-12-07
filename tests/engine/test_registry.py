import subprocess
import threading
from pathlib import Path
import pytest
from engine import registry, repoident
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
    {"bm25_weight": 0}, {"bm25_weight": -1.5}, {"bm25_weight": True}])
def test_resolve_ignores_an_unusable_weight(tmp_path, search):
    repo = make_repo(tmp_path)
    r = registry.enable(repo)
    reg = registry.load()
    reg["repos"][r.family_id]["search"] = search
    registry.save(reg)
    assert registry.resolve(repo).bm25_weight == 1.0
