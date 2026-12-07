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
import signal
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from engine import insights, registry

MIN_QUERIES = 50
MIN_SESSIONS = 20
MIN_MRR_GAIN = 0.03
MAX_SESSION_SHARE = 0.40      # of the items, from one session
BOOTSTRAP_N = 5000
ALPHA = 0.025                 # one-sided, shared by all challengers
MAX_ITEMS = 300               # the newest items are replayed, no more
MAX_QUERY_CHARS = insights.REPLAY_MAX_TEXT   # `replay` refuses a longer one

WEIGHTS = (0.5, 1.0, 2.0)
N_RESULTS = 5
WARM_DEADLINE_S = 300.0       # like `search`: wait this long for warm-up
REQUEST_TIMEOUT_S = 120.0     # one replay request (the first may build BM25)
REPLAY_DEADLINE_S = 600.0     # all replays of one run together
PROGRESS_EVERY_S = 10.0
MAX_DAYS = 3650
BM25_UNAVAILABLE = "bm25_unavailable"
SKIPPED = insights.SKIPPED    # the daemon refused this one query

INTERNAL_ERROR = "code-search tune: internal error, no result produced"

_T = {
    "head": "code-search tune: {n} queries from {s} sessions ({d} dropped: "
            "target no longer exists; {x} excluded: query not replayable as "
            "stored, or target created by the edit)",
    "short": "code-search tune: not enough data: {n} of {min_n} queries, "
             "{s} of {min_s} sessions ({d} dropped: target no longer "
             "exists; {x} excluded: query not replayable as stored, or "
             "target created by the edit)",
    "other": "  {m} searches left out: made under different settings",
    "capped": "  {c} older queries left out: only the newest {cap} are "
              "replayed",
    "skipped": "  {k} queries skipped: the search daemon refused them",
    "dominant": "not enough evidence: one session dominates",
    "bias": "note: every query here ran under the current settings: {h} "
            "are scored on a target those settings returned, which favours "
            "them; {e} on a target edited after a search that did not "
            "return it, which counts against them",
    "today": "note: every setting was replayed against the index as it is "
             "today, not as it was when each search ran; files changed "
             "since then can move a row, and not every setting by the same "
             "amount",
    "columns": ("setting", "MRR", "hit@5", "top1"),
    "off": "bm25 off",
    "on": "bm25 on, weight {w}",
    "current": " (current)",
    "winner": "   <- winner ({gain} MRR, interval {lo} to {hi}, adjusted "
              "for {n} settings)",
    "best_of": "note: the winner is the best of {n} settings compared with "
               "the current one; the interval is widened to allow for that",
    "bm25_unavailable": "  bm25 on: not evaluated (bm25 replay unavailable: "
                        "the index is too large to replay without a stored "
                        "corpus)",
    "count": "  result count: not evaluated",
    "fixed": "  chunk merging, chunk size: not tunable by replay in this "
             "release",
    "no_winner": "not enough evidence: no setting beats the current one by "
                 "{gain} MRR with an adjusted interval above 0, no lower "
                 "hit@5, and a gain that holds without the largest session",
    "not_compared": "nothing compared: keyword replay was not available",
    "unchanged": "Nothing changed.",
    "adopt": "Nothing changed. To adopt: code-search tune --apply",
    "no_change": "no change: current settings stay",
    "applied": "applied: bm25 {b0} -> {b1}, weight {w0} -> {w1}; previous "
               "values saved in the registry",
    "applied_again": "applied: bm25 {b0} -> {b1}, weight {w0} -> {w1}; the "
                     "values from before tuning stay saved in the registry",
    "undo": "To undo: code-search tune --reset",
    "reindex_on": "reindex queued (worktrees: {n}): the BM25 corpus is "
                  "built from the index; changed files are indexed as "
                  "usual",
    "reindex_off": "reindex queued (worktrees: {n}): the stored BM25 "
                   "corpus is removed; changed files are indexed as usual",
    "reindex_later": "reindex not queued (worktrees: {n}): it runs at the "
                     "next session start there, or run code-search "
                     "reindex",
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
    "progress": "code-search tune: replayed {i} of {n} queries",
    "interrupted": "code-search tune: interrupted. Nothing changed.",
    "interrupted_after": "code-search tune: interrupted. The change above "
                         "was already written to the registry.",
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


def _setting(incumbent):
    """(bm25, weight) in the one form settings are compared in."""
    return (True, float(incumbent[1])) if incumbent[0] else (False, 1.0)


def _logged_setting(settings):
    """The setting a logged search really ran under, as (bm25, weight).
    BM25 counts as on only when it was fused (`bm25_active` is true): asked
    for with no corpus is a semantic search, and a record that does not
    say counts as BM25 off. An unusable weight matches no setting."""
    if settings.get("bm25_active") is True:
        return (True, registry.valid_weight(settings.get("bm25_weight")))
    return (False, 1.0)


def build_benchmark(episodes, family_id, root, incumbent):
    """(items, counts). An item is one logged search to replay: {query,
    all_files, targets, episode, session_id, cluster, t, from_results}.
    `targets` is the first edit's path when the search precedes it, else the
    paths credited to the search. `from_results` says the logged search
    itself returned a target. An item is kept only when its search ran
    under `incumbent` = (bm25, bm25_weight): a target that was returned
    favours the setting that returned it, and a target that was not is in
    the log only because that setting missed, which favours the settings
    least like it. `cluster` is the session id, or a value of its own for a
    search without one.

    `counts`: `dropped` (every target is gone from the working tree at
    `root`), `excluded` (the stored query cannot be replayed: it holds the
    `<abs>` mark, is blank or is longer than the daemon accepts; or the
    target is a file the first edit created, which no search could have
    returned), `other` (left out: made under different settings), `capped`
    (older than the newest MAX_ITEMS)."""
    root = Path(root)
    current = _setting(incumbent)
    items, seen = [], set()
    counts = {"dropped": 0, "excluded": 0, "other": 0, "capped": 0}
    for n, ep in enumerate(episodes):
        if ep["family_id"] != family_id:
            continue
        edit = ep["first_edit"]
        for s in ep["scored"]:
            rec = s["rec"]
            if rec["status"] != "ok":
                continue
            created = False
            if edit is not None and rec["_t"] < edit["_t"]:
                targets = {edit["path"]}
                created = edit["created"] is True
            else:
                targets = {path for _e, path, _edit in s["credits"]}
            targets = frozenset(p for p in targets if p)
            if not targets:
                continue
            if not any(_exists(root, p) for p in targets):
                counts["dropped"] += 1
                continue
            query = rec["query"]
            if insights.ABS_MARK in query or not query.strip() \
                    or len(query) > MAX_QUERY_CHARS or created:
                counts["excluded"] += 1
                continue
            from_results = any(p in s["returned"] for p in targets)
            if _logged_setting(rec["settings"]) != current:
                counts["other"] += 1
                continue
            all_files = rec["settings"].get("all_files") is True
            key = (insights._norm(query), all_files, targets)
            if key in seen:
                continue
            seen.add(key)
            sid = ep["session_id"]
            items.append({"query": query, "all_files": all_files,
                          "targets": targets, "episode": n,
                          "session_id": sid, "t": rec["_t"],
                          "cluster": sid if sid is not None
                          else (len(items),),
                          "from_results": from_results})
    items.sort(key=lambda it: it["t"])
    counts["capped"] = max(0, len(items) - MAX_ITEMS)
    return items[counts["capped"]:], counts


def _clusters(items):
    """Item indexes by cluster (session), in first-seen order."""
    groups = {}
    for i, it in enumerate(items):
        groups.setdefault(it["cluster"], []).append(i)
    return list(groups.values())


def n_sessions(items) -> int:
    return len({it["session_id"] for it in items
                if it["session_id"] is not None})


def evidence_gap(items):
    """Why `items` cannot carry a proposal (spec 5.4, rule 1): "short" for
    too few queries or sessions, "dominant" when one session supplies more
    than MAX_SESSION_SHARE of them, else None."""
    if len(items) < MIN_QUERIES or n_sessions(items) < MIN_SESSIONS:
        return "short"
    if max(len(g) for g in _clusters(items)) \
            > MAX_SESSION_SHARE * len(items):
        return "dominant"
    return None


# ---- replay and scoring (spec 5.3) -------------------------------------------
def score(item, cands) -> float:
    """Reciprocal rank of the first returned candidate whose path is one of
    the item's targets, else 0."""
    rr = 0.0
    for c in cands:
        if not isinstance(c, dict) or c.get("returned") is not True:
            continue
        rank = c.get("rank")
        if isinstance(rank, int) and not isinstance(rank, bool) \
                and rank > 0 and c.get("path") in item["targets"]:
            rr = max(rr, 1.0 / rank)
    return rr


def _row(config, rrs):
    n = len(rrs)
    return {"bm25": config[0], "weight": config[1], "rrs": rrs,
            "mrr": sum(rrs) / n, "hit": sum(1 for r in rrs if r > 0) / n,
            "top1": sum(1 for r in rrs if r == 1.0) / n,
            "current": False, "gain": None, "ci": None, "passes": False}


def _widening(k, alpha) -> float:
    """How much wider than its percentiles a bootstrap interval over `k`
    clusters has to be to hold its level: a resample of k clusters spreads
    sqrt((k - 1) / k) too little, and the tail of a mean of k values
    follows Student's t with k - 1 degrees of freedom, not the normal
    curve (quantile by the Cornish-Fisher series). 1.12 for 20 sessions at
    the level of three challengers, 1.02 for 100."""
    if k < 2:
        return 1.0
    z = statistics.NormalDist().inv_cdf(1 - alpha)
    v = k - 1
    t = (z + (z ** 3 + z) / (4 * v)
         + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * v ** 2)
         + (3 * z ** 7 + 19 * z ** 5 + 17 * z ** 3 - 15 * z)
         / (384 * v ** 3))
    return (k / v) ** 0.5 * t / z


def bootstrap_ci(items, a, b, alpha=ALPHA):
    """Interval (low, high) of mean(b) - mean(a) at the one-sided level
    `alpha` on each side, resampling sessions with replacement: each drawn
    session brings all its items. The `alpha` and `1 - alpha` percentiles
    of the resampled difference are moved away from the observed one by
    `_widening`, because with few sessions the plain percentiles are too
    narrow. `a` and `b` are rr lists in item order. Seeded, so the same
    input gives the same interval."""
    sums, sizes = [], []
    for group in _clusters(items):
        sums.append(sum(b[i] - a[i] for i in group))
        sizes.append(len(group))
    k = len(sums)
    rng = random.Random(0)
    diffs = []
    for _ in range(BOOTSTRAP_N):
        draw = rng.choices(range(k), k=k)
        diffs.append(sum(map(sums.__getitem__, draw))
                     / sum(map(sizes.__getitem__, draw)))
    diffs.sort()
    cut = int(BOOTSTRAP_N * alpha)
    gain = sum(sums) / sum(sizes)
    wider = _widening(k, alpha)
    return (gain - wider * (gain - diffs[cut]),
            gain + wider * (diffs[BOOTSTRAP_N - 1 - cut] - gain))


def _gain_without_largest(items, a, b) -> float:
    """mean(b) - mean(a) over the items left when the session with the most
    items is removed (the first such session on a tie)."""
    groups = _clusters(items)
    largest = max(groups, key=len)
    rest = [i for g in groups if g is not largest for i in g]
    if not rest:
        return 0.0
    return sum(b[i] - a[i] for i in rest) / len(rest)


def choose(results):
    """The winning row, or None: among the challengers that pass the
    conditions of spec 5.4, the largest MRR gain. Ties go to BM25 off, then
    to weight 1.0."""
    passing = [r for r in results if r["passes"]]
    if not passing:
        return None
    return min(passing, key=lambda r: (-r["gain"], r["bm25"],
                                       r["weight"] != 1.0, r["weight"]))


def evaluate(items, incumbent, replay, progress=None):
    """Replay every configuration, the current one included, one item at a
    time: all settings of one query are asked for back to back, so they see
    the same index state. `replay(query, all_files, use_bm25, bm25_weight)`
    returns the candidate list, BM25_UNAVAILABLE, SKIPPED (this query was
    refused: the item is left out for every setting), or None.

    Returns {rows, winner, bm25_unavailable, items, skipped, challengers},
    or None when replay failed. `items` are the ones scored, `challengers`
    the number of settings compared with the current one. `incumbent` is
    the family's (bm25, bm25_weight)."""
    current = _setting(incumbent)
    configs = [(False, 1.0)] + [(True, w) for w in WEIGHTS]
    if current not in configs:
        configs.append(current)
    rrs = {config: [] for config in configs}
    kept, skipped, unavailable = [], 0, False
    for done, it in enumerate(items, 1):
        mine = {}
        for config in configs:
            if unavailable and config[0]:
                continue
            cands = replay(it["query"], it["all_files"], *config)
            if cands == BM25_UNAVAILABLE and config[0]:
                unavailable = True
                continue
            if cands == SKIPPED:
                mine = None
                break
            if not isinstance(cands, list):
                return None
            mine[config] = score(it, cands)
        if mine is None:
            skipped += 1
        else:
            kept.append(it)
            for config, rr in mine.items():
                rrs[config].append(rr)
        if progress is not None:
            progress(done, len(items))
    out = {"rows": [], "winner": None, "bm25_unavailable": unavailable,
           "items": kept, "skipped": skipped, "challengers": 0}
    if not kept:
        return out
    rows = out["rows"] = [_row(config, rrs[config]) for config in configs
                          if not (unavailable and config[0])]
    cur = next((r for r in rows
                if (r["bm25"], r["weight"]) == current), None)
    if cur is not None:
        cur["current"] = True
    if unavailable or cur is None:
        # BM25 could not be replayed: nothing can be compared, so the
        # incumbent stays
        out["bm25_unavailable"] = True
        return out
    challengers = [r for r in rows if r is not cur]
    out["challengers"] = len(challengers)
    # the best of several challengers is picked, so each is tested at the
    # shared level divided by their number (Bonferroni)
    alpha = ALPHA / len(challengers)
    for r in challengers:
        r["gain"] = r["mrr"] - cur["mrr"]
        if r["gain"] < MIN_MRR_GAIN - 1e-9 or r["hit"] < cur["hit"] \
                or _gain_without_largest(kept, cur["rrs"], r["rrs"]) <= 0:
            continue
        r["ci"] = bootstrap_ci(kept, cur["rrs"], r["rrs"], alpha)
        r["passes"] = r["ci"][0] > 0
    out["winner"] = choose(rows)
    return out


# ---- output (spec 5.5) -------------------------------------------------------
def _w(weight) -> str:
    s = "%g" % weight
    return s if "." in s or "e" in s else s + ".0"


def _state(bm25) -> str:
    return _T["state"][0 if bm25 else 1]


def _bench(items, counts, skipped=0) -> dict:
    hits = sum(1 for it in items if it["from_results"])
    return dict(counts, queries=len(items), sessions=n_sessions(items),
                skipped=skipped, from_results=hits, edited=len(items) - hits)


def _counts(key, bench):
    """The counts block: the head (or not-enough-data) line, then what was
    left out."""
    lines = [_T[key].format(n=bench["queries"], s=bench["sessions"],
                            d=bench["dropped"], x=bench["excluded"],
                            min_n=MIN_QUERIES, min_s=MIN_SESSIONS),
             _T["other"].format(m=bench["other"]),
             _T["capped"].format(c=bench["capped"], cap=MAX_ITEMS)]
    if bench["skipped"]:
        lines.append(_T["skipped"].format(k=bench["skipped"]))
    return "\n".join(lines)


def render_gap(gap, bench) -> str:
    """What is printed when the data cannot carry a proposal."""
    if gap == "short":
        return _counts("short", bench)
    return _counts("head", bench) + "\n" + _T["dominant"]


def render(bench, result) -> str:
    """The proposal: counts, the two notes, one row per setting."""
    lines = [_counts("head", bench),
             _T["bias"].format(h=bench["from_results"], e=bench["edited"]),
             _T["today"], "", "  %-31s%-7s%-8s%s" % _T["columns"]]
    for r in result["rows"]:
        name = _T["on"].format(w=_w(r["weight"])) if r["bm25"] else _T["off"]
        if r["current"]:
            name += _T["current"]
        line = "  %-31s%-7s%-8s%s" % (name, "%.2f" % r["mrr"],
                                      "%.2f" % r["hit"], "%.2f" % r["top1"])
        if r is result["winner"]:
            line += _T["winner"].format(gain="%+.2f" % r["gain"],
                                        lo="%+.2f" % r["ci"][0],
                                        hi="%+.2f" % r["ci"][1],
                                        n=result["challengers"])
        lines.append(line)
    if result["bm25_unavailable"]:
        lines.append(_T["bm25_unavailable"])
    lines += [_T["count"], _T["fixed"], ""]
    if result["bm25_unavailable"]:
        lines.append(_T["not_compared"])
    elif result["winner"] is None:
        lines.append(_T["no_winner"].format(gain="%+.2f" % MIN_MRR_GAIN))
    else:
        lines.append(_T["best_of"].format(n=result["challengers"]))
    return "\n".join(lines)


# ---- the command -------------------------------------------------------------
class DaemonReplay:
    """The replay callable for `evaluate`, backed by the running daemon. One
    deadline covers the whole run, and the first request that fails ends it:
    every later call answers None at once. `failure` then says why, as a
    key of the fixed messages: not_ready, timeout, deadline, bad_answer.
    A request the daemon refuses as `bad request` is no failure: that one
    query is SKIPPED."""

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
            elif resp.get("error") == "bad request":
                return SKIPPED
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


def _progress():
    """A callback for `evaluate` that prints a count on stderr, at most
    once every PROGRESS_EVERY_S seconds."""
    last = [time.time()]

    def tick(done, total):
        now = time.time()
        if done < total and now - last[0] >= PROGRESS_EVERY_S:
            last[0] = now
            print(_T["progress"].format(i=done, n=total), file=sys.stderr,
                  flush=True)
    return tick


def _queue_reindex(family_id, bm25) -> None:
    """The BM25 flag changed: ask the daemon for an index run in every
    registered worktree of the family, so each one's corpus file is built
    (flag on) or removed (flag off). The registry is already written, so
    nothing here may fail the command: what could not be queued is said."""
    queued = failed = 0
    try:
        from engine import client
        todo = registry.worktree_paths(family_id)
    except Exception:
        todo, failed = [], 1
    for n, path in enumerate(todo):
        try:
            resp = client.request({"cmd": "reindex", "repo": path},
                                  timeout=10.0)
        except Exception:         # no usable daemon: the rest fail too
            failed += len(todo) - n
            break
        if isinstance(resp, dict) and resp.get("ok") is True:
            queued += 1
        else:
            failed += 1
    if queued:
        print(_T["reindex_on" if bm25 else "reindex_off"].format(n=queued))
    if failed:
        print(_T["reindex_later"].format(n=failed))


def _write(state, fn, line):
    """Run the registry write `fn` with Ctrl-C ignored (it takes
    milliseconds), so an interrupt is always clearly before or after it.
    `line(result)` is the sentence that says what was written."""
    try:
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:            # not the main thread: nothing to hold back
        old = None
    try:
        result = fn()
        if result is not None:
            state["line"] = line(result)
    finally:
        if old is not None:
            signal.signal(signal.SIGINT, old)
    return result


def _say(state) -> None:
    print(state["line"])
    state["printed"] = True


def _apply(root, r, bench, result, state) -> None:
    win = result["winner"]
    cur = next(row for row in result["rows"] if row["current"])
    tuned = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "queries": bench["queries"],
        "mrr_before": round(cur["mrr"], 4),
        "mrr_after": round(win["mrr"], 4),
        # `previous` is added by the registry, under its lock
    }
    before = _write(
        state,
        lambda: registry.set_search_settings(root, win["bm25"],
                                             win["weight"], tuned),
        lambda b: _T["applied_again" if b["kept"] else "applied"].format(
            b0=_state(b["bm25"]), b1=_state(win["bm25"]),
            w0=_w(b["bm25_weight"]), w1=_w(win["weight"])))
    _say(state)
    if win["bm25"] != before["bm25"]:
        _queue_reindex(r.family_id, win["bm25"])
    print(_T["undo"])


def _reset(root, r, state) -> int:
    w1 = _w(1.0)
    before = _write(
        state, lambda: registry.reset_search_settings(root),
        lambda b: _T["reset" if b["readable"] else "reset_unreadable"].format(
            b0=_state(b["bm25"]), b1=_state(b["restored"]),
            w0=_w(b["bm25_weight"]), w1=w1))
    if before is None:
        print(_T["reset_none"])
        return 0
    _say(state)
    if before["restored"] != before["bm25"]:
        _queue_reindex(r.family_id, before["restored"])
    return 0


def run(args) -> int:
    """Body of `code-search tune`. The caller wraps it: any exception
    becomes one fixed sentence, because a traceback could quote the log.
    Ctrl-C ends it with a fixed sentence and exit status 130; the sentence
    says whether the registry had been written."""
    state = {"line": None, "printed": False}
    try:
        return _run(args, state)
    except KeyboardInterrupt:
        if state["line"] is None:
            print(_T["interrupted"], file=sys.stderr)
        else:
            if not state["printed"]:
                print(state["line"])
            print(_T["interrupted_after"], file=sys.stderr)
        return 130


def _run(args, state) -> int:
    from engine import repoident, usagelog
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
    if args.reset:
        return _reset(root, r, state)
    incumbent = (r.bm25, r.bm25_weight)
    events, _skipped = usagelog.read_events(args.days)
    tasks = insights.join_searches(insights.build_tasks(events), events)
    episodes = insights.build_episodes(tasks)
    items, counts = build_benchmark(episodes, r.family_id, root, incumbent)
    gap = evidence_gap(items)
    if gap is not None:
        print(render_gap(gap, _bench(items, counts)))
        print(_T["unchanged"])
        return 0
    replay = _daemon_replay(root)
    if replay is None:
        print(_T["no_daemon"], file=sys.stderr)
        return 1
    result = evaluate(items, incumbent, replay, _progress())
    if result is None:
        why = getattr(replay, "failure", None) or "bad_answer"
        print(_T[why].format(s=int(REPLAY_DEADLINE_S)), file=sys.stderr)
        return 1
    # the rule is checked again on what was really scored
    bench = _bench(result["items"], counts, result["skipped"])
    gap = evidence_gap(result["items"])
    if gap is not None:
        print(render_gap(gap, bench))
        print(_T["unchanged"])
        return 0
    print(render(bench, result))
    if result["winner"] is None:
        print(_T["no_change"] if args.apply else _T["unchanged"])
    elif args.apply:
        _apply(root, r, bench, result, state)
    else:
        print(_T["adopt"])
    return 0
