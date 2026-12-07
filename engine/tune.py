# engine/tune.py
"""`code-search tune`: replay tuning (spec section 5). Stdlib only.

Logged searches and what Claude opened or edited after them form a private
benchmark for the repo of the current directory. Each candidate setting
(BM25 off; BM25 on with a fusion weight of 0.5, 1.0 or 2.0) is replayed
against today's index through the daemon, and a setting is proposed only
when it beats the current one by the evidence rule of spec 5.4. Nothing
changes without --apply. The output holds numbers and setting names only:
no query, no path, no repo name.
"""
from __future__ import annotations

import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from engine import insights

MIN_QUERIES = 50
MIN_SESSIONS = 10
MIN_MRR_GAIN = 0.03
BOOTSTRAP_N = 1000

WEIGHTS = (0.5, 1.0, 2.0)
N_RESULTS = 5
WARM_DEADLINE_S = 300.0       # like `search`: wait this long for warm-up
REQUEST_TIMEOUT_S = 120.0     # one replay request (the first may build BM25)
REPLAY_DEADLINE_S = 600.0     # all replays of one run together
MAX_DAYS = 3650
BM25_UNAVAILABLE = "bm25_unavailable"

INTERNAL_ERROR = "code-search tune: internal error, no result produced"

_T = {
    "head": "code-search tune: {n} queries from {s} sessions ({d} dropped: "
            "target no longer exists; {x} excluded: query holds <abs>)",
    "short": "code-search tune: not enough data: {n} of {min_n} queries, "
             "{s} of {min_s} sessions ({d} dropped: target no longer "
             "exists; {x} excluded: query holds <abs>)",
    "bias": "note: this benchmark is built from past results and favours "
            "the current settings",
    "today": "note: every setting was replayed against the index as it is "
             "today, not as it was when each search ran; files changed "
             "since then can move every row",
    "columns": ("setting", "MRR", "hit@5", "top1"),
    "off": "bm25 off",
    "on": "bm25 on, weight {w}",
    "current": " (current)",
    "winner": "   <- winner ({gain} MRR, 95% CI {lo} to {hi})",
    "bm25_unavailable": "  bm25 on: not evaluated (bm25 replay unavailable: "
                        "the index is too large to replay without a stored "
                        "corpus)",
    "count": "  result count: not evaluated",
    "fixed": "  chunk merging, chunk size: not tunable by replay in this "
             "release",
    "no_winner": "not enough evidence: no setting beats the current one by "
                 "{gain} MRR with a 95% interval above 0 and no lower hit@5",
    "unchanged": "Nothing changed.",
    "adopt": "Nothing changed. To adopt: code-search tune --apply",
    "no_change": "no change: current settings stay",
    "applied": "applied: bm25 {b0} -> {b1}, weight {w0} -> {w1}; previous "
               "values saved in the registry",
    "applied_again": "applied: bm25 {b0} -> {b1}, weight {w0} -> {w1}; the "
                     "values from before tuning stay saved in the registry",
    "undo": "To undo: code-search tune --reset",
    "reindex": "reindex queued: the BM25 corpus is built from the index, "
               "nothing is embedded again",
    "reindex_later": "the BM25 corpus is built at the next index run "
                     "(code-search reindex)",
    "reset": "reset: bm25 {b0} -> {b1}, weight {w0} -> {w1}; tuned settings "
             "removed from the registry",
    "reset_none": "code-search tune: nothing to reset, no tuned settings "
                  "for this repo",
    "no_daemon": "code-search tune: the search daemon is not running, so "
                 "nothing was replayed. Run a search in this repo, then try "
                 "again.",
    "not_ready": "code-search tune: replay failed, the index of this "
                 "directory is not ready. Run a search in this repo, then "
                 "try again.",
    "timeout": "code-search tune: replay stopped, the search daemon did not "
               "answer in time. Nothing changed.",
    "deadline": "code-search tune: replay stopped, it did not finish within "
                "{s} seconds. Nothing changed. Try a smaller --days.",
    "bad_answer": "code-search tune: replay failed, the search daemon gave "
                  "no usable answer. Nothing changed.",
    "days": "code-search tune: --days must be between 1 and {max}",
    "reset_unreadable": "reset: the saved values were unreadable; bm25 "
                        "stays {b0}, weight {w0} -> {w1}; tuned settings "
                        "removed from the registry",
    "not_repo": "not a git repository",
    "not_enabled": "code-search is not enabled for this repo.\n"
                   "Run: code-search enable",
    "state": ("on", "off"),
}


def _words(*texts):
    out = set()
    for text in texts:
        out.update(w for w in re.split(
            r"[^A-Za-z]+", re.sub(r"\{[a-z_0-9]*\}", " ", text)) if w)
    return out


# Every word the output of `tune` can contain (the vocabulary test).
ALLOWED_WORDS = frozenset(_words(
    INTERNAL_ERROR, *(t for v in _T.values()
                      for t in (v if isinstance(v, tuple) else (v,)))))


# ---- the benchmark (spec 5.2) ------------------------------------------------
def _exists(root: Path, rel) -> bool:
    if not isinstance(rel, str) or not rel:
        return False
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False
    return (root / p).is_file()


def build_benchmark(episodes, family_id, root):
    """(items, dropped, excluded). An item is one logged search to replay:
    {query, all_files, targets, episode, session_id}. `targets` is the first
    edit's path when the search precedes it, else the paths credited to the
    search. `dropped` counts searches whose targets are all gone from the
    working tree at `root`, `excluded` those whose stored query holds the
    `<abs>` mark (it is not the text that ran)."""
    root = Path(root)
    items, seen = [], set()
    dropped = excluded = 0
    for n, ep in enumerate(episodes):
        if ep["family_id"] != family_id:
            continue
        edit = ep["first_edit"]
        for s in ep["scored"]:
            rec = s["rec"]
            if rec["status"] != "ok" or not rec["query"].strip():
                continue
            if edit is not None and rec["_t"] < edit["_t"]:
                targets = {edit["path"]}
            else:
                targets = {path for _e, path, _edit in s["credits"]}
            targets = frozenset(p for p in targets if p)
            if not targets:
                continue
            if not any(_exists(root, p) for p in targets):
                dropped += 1
                continue
            if insights.ABS_MARK in rec["query"]:
                excluded += 1
                continue
            all_files = rec["settings"].get("all_files") is True
            key = (insights._norm(rec["query"]), all_files, targets)
            if key in seen:
                continue
            seen.add(key)
            items.append({"query": rec["query"], "all_files": all_files,
                          "targets": targets, "episode": n,
                          "session_id": ep["session_id"]})
    return items, dropped, excluded


# ---- replay and scoring (spec 5.3) -------------------------------------------
def score(config, items, replay):
    """Reciprocal rank per item for `config` = (bm25, bm25_weight), using
    `replay(query, all_files, use_bm25, bm25_weight)`, which returns the
    candidate list, BM25_UNAVAILABLE, or None. Returns the list of rr values,
    or BM25_UNAVAILABLE, or None when a replay failed."""
    bm25, weight = config
    rrs = []
    for it in items:
        cands = replay(it["query"], it["all_files"], bm25, weight)
        if not isinstance(cands, list):
            return BM25_UNAVAILABLE if cands == BM25_UNAVAILABLE else None
        rr = 0.0
        for c in cands:
            if not isinstance(c, dict) or c.get("returned") is not True:
                continue
            rank = c.get("rank")
            if isinstance(rank, int) and not isinstance(rank, bool) \
                    and rank > 0 and c.get("path") in it["targets"]:
                rr = max(rr, 1.0 / rank)
        rrs.append(rr)
    return rrs


def _row(config, rrs):
    n = len(rrs)
    return {"bm25": config[0], "weight": config[1], "rrs": rrs,
            "mrr": sum(rrs) / n, "hit": sum(1 for r in rrs if r > 0) / n,
            "top1": sum(1 for r in rrs if r == 1.0) / n,
            "current": False, "gain": None, "ci": None, "passes": False}


def bootstrap_ci(items, a, b):
    """95% interval (low, high) of mean(b) - mean(a), resampling episodes
    with replacement: each drawn episode brings all its items. `a` and `b`
    are rr lists in item order."""
    groups = {}
    for it, x, y in zip(items, a, b):
        groups.setdefault(it["episode"], []).append(y - x)
    groups = list(groups.values())
    rng = random.Random(0)
    diffs = []
    for _ in range(BOOTSTRAP_N):
        total, n = 0.0, 0
        for _g in groups:
            g = rng.choice(groups)
            total += sum(g)
            n += len(g)
        diffs.append(total / n)
    diffs.sort()
    return diffs[int(BOOTSTRAP_N * 0.025)], diffs[int(BOOTSTRAP_N * 0.975) - 1]


def choose(results):
    """The winning row, or None: among the challengers that pass the three
    conditions of spec 5.4, the largest MRR gain. Ties go to BM25 off, then
    to weight 1.0."""
    passing = [r for r in results if r["passes"]]
    if not passing:
        return None
    return min(passing, key=lambda r: (-r["gain"], r["bm25"],
                                       r["weight"] != 1.0, r["weight"]))


def evaluate(items, incumbent, replay):
    """Replay every configuration, the current one included. Returns
    {rows, winner, bm25_unavailable}, or None when replay failed.
    `incumbent` is the family's (bm25, bm25_weight)."""
    current = (True, float(incumbent[1])) if incumbent[0] else (False, 1.0)
    configs = [(False, 1.0)] + [(True, w) for w in WEIGHTS]
    if current not in configs:
        configs.append(current)
    rows = []
    unavailable = False
    for config in configs:
        rrs = score(config, items, replay)
        if rrs == BM25_UNAVAILABLE and config[0]:
            unavailable = True
            break
        if not isinstance(rrs, list):
            return None
        rows.append(_row(config, rrs))
    cur = next((r for r in rows
                if (r["bm25"], r["weight"]) == current), None)
    if cur is not None:
        cur["current"] = True
    if unavailable or cur is None:
        # BM25 could not be replayed: nothing can be compared, so the
        # incumbent stays
        return {"rows": rows, "winner": None, "bm25_unavailable": True}
    for r in rows:
        if r is cur:
            continue
        r["gain"] = r["mrr"] - cur["mrr"]
        r["ci"] = bootstrap_ci(items, cur["rrs"], r["rrs"])
        r["passes"] = (r["gain"] >= MIN_MRR_GAIN - 1e-9 and r["ci"][0] > 0
                       and r["hit"] >= cur["hit"])
    return {"rows": rows, "winner": choose(rows), "bm25_unavailable": False}


# ---- output (spec 5.5) -------------------------------------------------------
def _w(weight) -> str:
    s = "%g" % weight
    return s if "." in s or "e" in s else s + ".0"


def _state(bm25) -> str:
    return _T["state"][0 if bm25 else 1]


def _counts(key, bench):
    return _T[key].format(n=bench["queries"], s=bench["sessions"],
                          d=bench["dropped"], x=bench["excluded"],
                          min_n=MIN_QUERIES, min_s=MIN_SESSIONS)


def render(bench, result) -> str:
    """The proposal: counts, the two notes, one row per setting."""
    lines = [_counts("head", bench), _T["bias"], _T["today"], "",
             "  %-31s%-7s%-8s%s" % _T["columns"]]
    for r in result["rows"]:
        name = _T["on"].format(w=_w(r["weight"])) if r["bm25"] else _T["off"]
        if r["current"]:
            name += _T["current"]
        line = "  %-31s%-7s%-8s%s" % (name, "%.2f" % r["mrr"],
                                      "%.2f" % r["hit"], "%.2f" % r["top1"])
        if r is result["winner"]:
            line += _T["winner"].format(gain="%+.2f" % r["gain"],
                                        lo="%+.2f" % r["ci"][0],
                                        hi="%+.2f" % r["ci"][1])
        lines.append(line)
    if result["bm25_unavailable"]:
        lines.append(_T["bm25_unavailable"])
    lines += [_T["count"], _T["fixed"], ""]
    if result["winner"] is None:
        lines.append(_T["no_winner"].format(gain="%+.2f" % MIN_MRR_GAIN))
    return "\n".join(lines)


# ---- the command -------------------------------------------------------------
class DaemonReplay:
    """The replay callable for `score`, backed by the running daemon. One
    deadline covers the whole run, and the first request that fails ends it:
    every later call answers None at once. `failure` then says why, as a
    key of the fixed messages: not_ready, timeout, deadline, bad_answer."""

    def __init__(self, root):
        self.root = str(root)
        now = time.time()
        self.deadline = now + REPLAY_DEADLINE_S
        self.warm_until = now + WARM_DEADLINE_S
        self.failure = None

    def __call__(self, query, all_files, use_bm25, bm25_weight):
        from engine import client
        while self.failure is None:
            left = self.deadline - time.time()
            if left <= 0:
                self.failure = "deadline"
                break
            try:
                resp = client.request(
                    {"cmd": "replay", "repo": self.root, "query": query,
                     "n_results": N_RESULTS, "all_files": all_files,
                     "use_bm25": use_bm25, "bm25_weight": bm25_weight},
                    timeout=min(REQUEST_TIMEOUT_S, left))
            except client.DaemonUnavailable:
                self.failure = "timeout"
                break
            if not isinstance(resp, dict):
                self.failure = "bad_answer"
            elif resp.get("status") == "warming":
                if time.time() < self.warm_until:
                    time.sleep(2.0)
                    continue
                self.failure = "not_ready"
            elif resp.get("ok") is True:
                if isinstance(resp.get("candidates"), list):
                    return resp["candidates"]
                self.failure = "bad_answer"
            elif resp.get("status") == BM25_UNAVAILABLE:
                return BM25_UNAVAILABLE
            else:
                self.failure = "not_ready"
        return None


def _daemon_replay(root):
    """A DaemonReplay, or None when no daemon answers. Never starts one."""
    from engine import client
    try:
        resp = client.request({"cmd": "ping"}, timeout=3.0)
        if not (isinstance(resp, dict) and resp.get("ok")):
            return None
    except client.DaemonUnavailable:
        return None
    return DaemonReplay(root)


def _queue_reindex(root) -> None:
    """BM25 was turned on: have the corpus file built, when a daemon runs."""
    from engine import client
    try:
        resp = client.request({"cmd": "reindex", "repo": str(root)},
                              timeout=10.0)
        ok = isinstance(resp, dict) and resp.get("ok") is True
    except client.DaemonUnavailable:
        ok = False
    print(_T["reindex"] if ok else _T["reindex_later"])


def _family(family_id) -> dict:
    from engine import registry
    fam = registry.load().get("repos", {}).get(family_id)
    return fam if isinstance(fam, dict) else {}


def _weight_ok(w) -> bool:
    return isinstance(w, (int, float)) and not isinstance(w, bool) \
        and 0 < w < float("inf")


def _previous(fam):
    """The values saved by an earlier --apply (the state before tuning) as
    {bm25, bm25_weight}, or None when there are none or they are damaged:
    a value of the wrong type is never put back into use."""
    search = fam.get("search")
    tuned = search.get("tuned") if isinstance(search, dict) else None
    prev = tuned.get("previous") if isinstance(tuned, dict) else None
    if isinstance(prev, dict) and isinstance(prev.get("bm25"), bool) \
            and _weight_ok(prev.get("bm25_weight")):
        return {"bm25": prev["bm25"],
                "bm25_weight": float(prev["bm25_weight"])}
    return None


def _apply(root, r, bench, result) -> None:
    from engine import registry
    win = result["winner"]
    cur = next(row for row in result["rows"] if row["current"])
    earlier = _previous(_family(r.family_id))
    tuned = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "queries": bench["queries"],
        "mrr_before": round(cur["mrr"], 4),
        "mrr_after": round(win["mrr"], 4),
        # an apply on top of an apply keeps the values from before tuning,
        # so --reset always leads back to them
        "previous": earlier or {"bm25": r.bm25,
                                "bm25_weight": r.bm25_weight},
    }
    registry.set_search_settings(root, win["bm25"], win["weight"], tuned)
    print(_T["applied_again" if earlier else "applied"].format(
        b0=_state(r.bm25), b1=_state(win["bm25"]),
        w0=_w(r.bm25_weight), w1=_w(win["weight"])))
    if win["bm25"] and not r.bm25:
        _queue_reindex(root)
    print(_T["undo"])


def _reset(root, r) -> int:
    from engine import registry
    fam = _family(r.family_id)
    if "search" not in fam:
        print(_T["reset_none"])
        return 0
    prev = _previous(fam)
    bm25 = prev["bm25"] if prev else r.bm25
    registry.set_search_settings(root, bm25, 1.0, None)
    print(_T["reset" if prev else "reset_unreadable"].format(
        b0=_state(r.bm25), b1=_state(bm25),
        w0=_w(r.bm25_weight), w1=_w(1.0)))
    if bm25 and not r.bm25:
        _queue_reindex(root)
    return 0


def _read_events(days):
    """The log's events. With no log there is nothing to read, and nothing
    is created: opening the log's lock file would create it."""
    from engine import paths, usagelog
    log = paths.usage_log_path()
    try:
        if not any(log.parent.glob(log.name + "*")):
            return []
    except OSError:
        return []
    return usagelog.read_events(days)[0]


def run(args) -> int:
    """Body of `code-search tune`. The caller wraps it: any exception
    becomes one fixed sentence, because a traceback could quote the log."""
    from engine import registry, repoident
    if not 1 <= args.days <= MAX_DAYS:
        print(_T["days"].format(max=MAX_DAYS), file=sys.stderr)
        return 2
    root = repoident.repo_root(Path.cwd())
    if root is None:
        print(_T["not_repo"], file=sys.stderr)
        return 1
    r = registry.resolve(root)
    if not r.family_enabled:
        print(_T["not_enabled"], file=sys.stderr)
        return 1
    # the registry is a file anyone can edit: only a real boolean counts
    r.bm25 = r.bm25 is True
    if args.reset:
        return _reset(root, r)
    events = _read_events(args.days)
    tasks = insights.join_searches(insights.build_tasks(events), events)
    episodes = insights.build_episodes(tasks)
    items, dropped, excluded = build_benchmark(episodes, r.family_id, root)
    bench = {"queries": len(items),
             "sessions": len({it["session_id"] for it in items}),
             "dropped": dropped, "excluded": excluded}
    if bench["queries"] < MIN_QUERIES or bench["sessions"] < MIN_SESSIONS:
        print(_counts("short", bench))
        print(_T["unchanged"])
        return 0
    replay = _daemon_replay(root)
    if replay is None:
        print(_T["no_daemon"], file=sys.stderr)
        return 1
    result = evaluate(items, (r.bm25, r.bm25_weight), replay)
    if result is None:
        why = getattr(replay, "failure", None) or "bad_answer"
        print(_T[why].format(s=int(REPLAY_DEADLINE_S)), file=sys.stderr)
        return 1
    print(render(bench, result))
    if result["winner"] is None:
        print(_T["no_change"] if args.apply else _T["unchanged"])
    elif args.apply:
        _apply(root, r, bench, result)
    else:
        print(_T["adopt"])
    return 0
