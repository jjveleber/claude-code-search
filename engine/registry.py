"""Central registry of enabled repos/worktrees. Stdlib only."""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path

from engine import paths, repoident


class NotEnabledError(Exception):
    pass


@dataclass
class Resolved:
    family_id: str | None
    repo_id: str | None
    registered: bool
    family_enabled: bool
    main_path: str | None
    bm25: bool
    main_repo_id: str | None
    bm25_weight: float = 1.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load() -> dict:
    p = paths.registry_path()
    if not p.exists():
        return {"repos": {}}
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {"repos": {}}


@contextlib.contextmanager
def _locked():
    """Hold the registry file lock for a full read-modify-write transaction."""
    paths.ensure_home()
    lock = paths.registry_lock_path()
    with open(lock, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _write(reg: dict) -> None:
    """Write reg to disk. Caller must already hold the lock via _locked()."""
    tmp = paths.registry_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=2))
    os.replace(tmp, paths.registry_path())


def save(reg: dict) -> None:
    with _locked():
        _write(reg)


def resolve(worktree_root: Path) -> Resolved:
    root = repoident.repo_root(Path(worktree_root))
    if root is None:
        return Resolved(None, None, False, False, None, False, None)
    fam_root = repoident.family_root(root)
    fam_id = repoident.repo_id(fam_root)
    rid = repoident.repo_id(root)
    reg = load()
    fam = reg["repos"].get(fam_id)
    if fam is None:
        return Resolved(fam_id, rid, False, False, None, False, None)
    return Resolved(
        family_id=fam_id,
        repo_id=rid,
        registered=rid in fam["worktrees"],
        family_enabled=True,
        main_path=fam["main_path"],
        # the registry is a file anyone can edit: only a real boolean counts,
        # so the indexer, search and tune all see the same value
        bm25=fam.get("bm25") is True,
        main_repo_id=repoident.repo_id(Path(fam["main_path"])),
        bm25_weight=_bm25_weight(fam),
    )


MIN_BM25_WEIGHT = 0.01
MAX_BM25_WEIGHT = 100.0


def valid_weight(w) -> float | None:
    """`w` as a float when it is a usable BM25 fusion weight (a real number
    with 0.01 <= w <= 100, not a bool), else None. Never raises: NaN,
    infinity and an integer too large for a float are all refused. The
    lower bound keeps a weight printable without an exponent."""
    if isinstance(w, bool) or not isinstance(w, (int, float)):
        return None
    if not (MIN_BM25_WEIGHT <= w <= MAX_BM25_WEIGHT):
        return None
    w = float(w)
    return w if math.isfinite(w) else None


def _bm25_weight(fam: dict) -> float:
    """The family's BM25 fusion weight: `search.bm25_weight` when it is a
    valid weight, else the default 1.0."""
    search = fam.get("search")
    w = valid_weight(search.get("bm25_weight")
                     if isinstance(search, dict) else None)
    return 1.0 if w is None else w


def _saved_previous(fam: dict) -> dict | None:
    """The values saved by an earlier `tune --apply` (the state before
    tuning) as {bm25, bm25_weight}, or None when there are none or they are
    damaged: a value of the wrong type is never put back into use."""
    search = fam.get("search")
    tuned = search.get("tuned") if isinstance(search, dict) else None
    prev = tuned.get("previous") if isinstance(tuned, dict) else None
    if isinstance(prev, dict) and isinstance(prev.get("bm25"), bool):
        w = valid_weight(prev.get("bm25_weight"))
        if w is not None:
            return {"bm25": prev["bm25"], "bm25_weight": w}
    return None


def set_search_settings(worktree_root: Path, bm25: bool, bm25_weight: float,
                        tuned: dict | None) -> dict:
    """Store the search settings of the family of `worktree_root` (written by
    `code-search tune --apply`): the `bm25` flag, and `search` holding the
    fusion weight and the `tuned` record. `tuned=None` removes `search`, so
    the weight is the default again.

    `tuned["previous"]` is filled in here, under the registry lock, from the
    entry as it is loaded for this write: the `previous` of an earlier apply
    when there is a readable one (so `tune --reset` always leads back to the
    state before tuning), else the values this write replaces. Returns
    {bm25, bm25_weight, kept}: the replaced values, and whether an earlier
    `previous` was kept."""
    r = resolve(worktree_root)
    if not r.family_enabled:
        raise NotEnabledError(f"family not enabled for {worktree_root}")
    with _locked():
        reg = load()
        fam = reg["repos"][r.family_id]
        before = {"bm25": fam.get("bm25") is True,
                  "bm25_weight": _bm25_weight(fam)}
        earlier = _saved_previous(fam)
        fam["bm25"] = bool(bm25)
        if tuned is None:
            fam.pop("search", None)
        else:
            tuned = dict(tuned, previous=earlier or dict(before))
            fam["search"] = {"bm25_weight": float(bm25_weight),
                             "tuned": tuned}
        _write(reg)
    return dict(before, kept=earlier is not None)


def reset_search_settings(worktree_root: Path) -> dict | None:
    """Undo tuning for the family of `worktree_root` (`tune --reset`), in
    one transaction under the registry lock: put the saved `previous.bm25`
    back and remove `search`. Returns None when the entry has no `search`
    (nothing is written), else {bm25, bm25_weight, restored, readable}: the
    replaced values, the `bm25` now in force, and whether the saved values
    were readable (when not, `bm25` stays as it was)."""
    r = resolve(worktree_root)
    if not r.family_enabled:
        raise NotEnabledError(f"family not enabled for {worktree_root}")
    with _locked():
        reg = load()
        fam = reg["repos"][r.family_id]
        if "search" not in fam:
            return None
        before = {"bm25": fam.get("bm25") is True,
                  "bm25_weight": _bm25_weight(fam)}
        prev = _saved_previous(fam)
        fam["bm25"] = prev["bm25"] if prev else before["bm25"]
        del fam["search"]
        _write(reg)
    return dict(before, restored=fam["bm25"], readable=prev is not None)


def worktree_paths(family_id) -> list[str]:
    """The paths of the registered worktrees of a family that exist now."""
    fam = load().get("repos", {}).get(family_id)
    wts = fam.get("worktrees") if isinstance(fam, dict) else None
    out = []
    for wt in (wts.values() if isinstance(wts, dict) else ()):
        path = wt.get("path") if isinstance(wt, dict) else None
        if isinstance(path, str) and Path(path).is_dir():
            out.append(path)
    return out


def enable(worktree_root: Path, bm25: bool = False) -> Resolved:
    root = repoident.repo_root(Path(worktree_root))
    if root is None:
        raise NotEnabledError(f"not a git repository: {worktree_root}")
    fam_root = repoident.family_root(root)
    fam_id = repoident.repo_id(fam_root)
    rid = repoident.repo_id(root)
    with _locked():
        reg = load()
        existed = fam_id in reg["repos"]
        fam = reg["repos"].setdefault(fam_id, {
            "main_path": str(fam_root),
            "enabled_at": _now(),
            "bm25": bm25,
            "worktrees": {},
        })
        if existed:
            # bm25 is sticky-on: re-enabling with --bm25 must upgrade an
            # already-enabled family, never silently downgrade it.
            fam["bm25"] = fam.get("bm25", False) or bm25
        fam["worktrees"].setdefault(rid, {
            "path": str(root), "last_indexed": None,
            "auto_registered": False, "dead_since": None,
        })
        _write(reg)
    return resolve(root)


def register_worktree(worktree_root: Path) -> Resolved:
    r = resolve(worktree_root)
    if not r.family_enabled:
        raise NotEnabledError(f"family not enabled for {worktree_root}")
    if r.registered:
        return r
    root = repoident.repo_root(Path(worktree_root))
    with _locked():
        reg = load()
        reg["repos"][r.family_id]["worktrees"][r.repo_id] = {
            "path": str(root), "last_indexed": None,
            "auto_registered": True, "dead_since": None,
        }
        _write(reg)
    return resolve(root)


def disable(worktree_root: Path) -> list[str]:
    r = resolve(worktree_root)
    if not r.family_enabled:
        return []
    with _locked():
        reg = load()
        fam = reg["repos"].pop(r.family_id, None)
        if fam is None:
            return []
        _write(reg)
    return list(fam["worktrees"].keys())


def gc(days: int = 7) -> list[str]:
    reaped = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    with _locked():
        reg = load()
        for fam_id in list(reg["repos"]):
            fam = reg["repos"][fam_id]
            for rid in list(fam["worktrees"]):
                wt = fam["worktrees"][rid]
                if Path(wt["path"]).exists():
                    wt["dead_since"] = None
                    continue
                if wt["dead_since"] is None:
                    wt["dead_since"] = _now()
                elif datetime.fromisoformat(wt["dead_since"]) < cutoff:
                    del fam["worktrees"][rid]
                    reaped.append(rid)
            if not fam["worktrees"]:
                del reg["repos"][fam_id]
        _write(reg)
    return reaped
