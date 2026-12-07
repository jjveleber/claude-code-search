"""Insights: turn the local usage log into findings about the tool, a health
check and an episode review. Stdlib only. Nothing here opens a network
connection or writes a file.

The default report (text and --json) is content-free by contract: it holds
numbers and labels from closed vocabularies, never a query, a path, a
pattern or an id. Only render_episodes shows content, for local use."""
from __future__ import annotations

import bisect
import json
import math
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

from engine.classify import LANG_MAP, classify_file

# ---- signal thresholds (spec 2.8) -------------------------------------------
MISS_WINDOW_S = 120       # same-term re-search or grep within this many seconds
RESEARCH_WINDOW_S = 30    # any re-search this fast counts, whatever its terms
TERM_MIN_LEN = 4          # shortest query token that counts as "the same term"
THRASH_MIN_CALLS = 3      # grep/glob/find calls with distinct patterns
GOOD_SKIP_MAX = 2         # locating calls before first edit in a clean skip
TOP_IGNORED_RANK = 3      # hit rank at or beyond this counts as "top result ignored"

# ---- join window (spec 2.4) -------------------------------------------------
JOIN_BEFORE_S = 5
JOIN_AFTER_S = 1
JOIN_DEFAULT_DURATION_S = 330

# ---- finding sample thresholds (spec 4.3) -----------------------------------
STYLE_MIN = 20            # scored searches per query style
STYLE_GAP = 0.15          # identifier minus natural-language miss rate
BM25_REPLAY_MIN = 10      # missed searches replayed with BM25 on
CONCENTRATE_MIN = 10      # misses with a resolution file
CONCENTRATE_SHARE = 0.25
CONCENTRATE_COUNT = 5
TOP_IGNORED_MIN = 20      # hits
UNDER_USE_MIN = 20        # episodes
EARLY_SHARE = 0.5
OVER_USE_MIN = 20         # scored searches
OUTCOME_MIN = 10          # episodes with an edit
REPLAY_CAP = 200          # replay queries per run, for each kind of replay
ABS_MARK = "<abs>"        # capture put this in place of a path term
REPLAY_TIMEOUT_S = 30.0   # one replay request
REPLAY_DEADLINE_S = 120.0  # all replay requests of one run
REPLAY_WARM_WAIT_S = 20.0  # one bounded wait for a warming daemon, per run
REPLAY_WARM_POLL_S = 2.0

# What a replay callable may return in place of a candidate list. None
# means the daemon gave no usable answer.
REPO_GONE = "repo_gone"   # no enabled, indexed worktree of the family is left
SKIPPED = "skipped"       # the daemon refused the text as a bad request
REPLAY_MAX_TEXT = 4096    # longest query the daemon's replay command takes
TIMEOUT = "timeout"       # the request timed out: no more are sent
WARMING = "warming"       # the daemon was still warming after the wait

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
OPEN_CMDS = ("cat", "head", "tail", "less", "sed", "awk")
SCORED_STATUS = ("ok", "no_results")
EVENT_TYPES = ("search", "session_start", "session_end", "prompt", "tool")

# ---- closed vocabularies (spec 4.4) -----------------------------------------
OUTCOMES = ("strong_hit", "hit", "miss", "unopened")
LABELS = ("good_use", "retrieval_failure", "over_use", "good_skip",
          "under_use", "unclear")
UNCLEAR_REASONS = ("search_unavailable", "unopened_no_edit", "thrash_no_edit",
                   "thrash_created_file", "thrash_not_confirmed",
                   "replay_unavailable", "replay_excluded", "replay_cap",
                   "repo_gone", "many_calls")
# thrash episodes that could not be checked for a reason that says nothing
# about the daemon: they leave the under-use denominator and are counted
LEFT_OUT_REASONS = ("replay_excluded", "replay_cap", "repo_gone")
OVER_USE_REASONS = ("named_file", "unopened")
REVIEW_LABELS = ("retrieval_failure", "under_use", "over_use", "unclear")
QUERY_STYLES = ("identifier", "natural-language")
FILE_TYPES = ("prod", "test", "doc", "generated")
SEARCH_STATUS = ("ok", "no_results", "empty", "index_error")
REPLAY_STOPS = ("timeout", "deadline", "warming")
LANGUAGES = tuple(sorted(set(LANG_MAP.values()) | {"unknown"}))
CONFIG_LANGS = ("unknown", "yaml", "toml", "json", "ini", "config")
MEASURES = ("hit_rate", "top_result_hit_rate", "miss_rate", "skip_rate")
JUDGED = MEASURES[:3]
VERDICTS = ("ok", "borderline", "OUT OF RANGE (low)", "OUT OF RANGE (high)",
            "outside_provisional", "not enough data", "no_verdict")
VERDICT_TEXT = {"outside_provisional": "outside provisional range"}
CAPTURE_STATUS = ("ok", "no data", "hooks not delivering",
                  "searches unattributed")
FINDING_IDS = ("miss_by_style", "miss_concentration", "top_ignored",
               "under_use", "over_use", "outcome", "requeried")
CAUSES = {
    "bm25": "semantic-only retrieval is weak on exact identifiers; "
            "BM25 may help",
    "scope": "default search scope excludes these; --all includes them",
    "config": "config and data files chunk and embed poorly",
    "language": "retrieval quality for this language",
    "ranking": "ranking: the right file is returned but not first; input "
               "for a future rerank",
    "protocol": "instructions: the Precision Protocol is not being followed",
    "protocol_session_start": "instructions: the Precision Protocol is not "
                              "being followed",
    "when_not_to_search": "instructions: say when not to search",
}
_VOCAB = frozenset(OUTCOMES + LABELS + UNCLEAR_REASONS + OVER_USE_REASONS
                   + QUERY_STYLES + FILE_TYPES + LANGUAGES + MEASURES
                   + VERDICTS + CAPTURE_STATUS + FINDING_IDS + REPLAY_STOPS
                   + tuple(CAUSES))

# ---- fixed sentences ---------------------------------------------------------
LOCAL_ONLY = ("LOCAL ONLY: this output contains queries and file paths from "
              "this machine. Do not copy it off this machine.")
INTERNAL_ERROR = "code-search insights: internal error, no report produced"
LOG_UNREADABLE = "code-search insights: usage log not readable"
MEASURE_NAMES = {"hit_rate": "hit rate",
                 "top_result_hit_rate": "top-result hit rate",
                 "miss_rate": "miss rate", "skip_rate": "skip rate"}
CAPTURE_TEXT = {
    "ok": "ok",
    "no data": "no usage recorded yet",
    "hooks not delivering": "searches are logged but no hook events arrived: "
                            "capture hooks are not running",
    "searches unattributed": "most searches could not be tied to a session",
}
_T = {
    "head": "code-search insights: {first} to {last}, {sessions} sessions, "
            "{searches} searches, {episodes} episodes",
    "head_empty": "code-search insights: no usage recorded yet",
    "window": "Window: the last {days} days, rolling. Dates are UTC.",
    "unregistered": "Includes {n} events from repos that are no longer in "
                    "the registry.",
    "health": "Health check",
    "health_prov": "Health check (expected ranges are provisional: they "
                   "come from a small\n  benchmark, not from real use)",
    "working": "Working as expected: {x} of {y} measures in range",
    "working_prov": "Provisional ranges: {x} of {y} measures inside",
    "not_enough": "Not enough data yet: {n} scored searches, {need} needed",
    "at_least": "expected at least {v}",
    "at_most": "expected at most {v}",
    "between": "expected {lo} to {hi}",
    "few": "not enough data ({n} of {need})",
    "no_range": "no expected range yet",
    "concentrate_under": "    misses concentrate in: {cats}",
    "bias": "Note: hit rate counts opening a returned file, even a wrong "
            "one. Misses and unopened\n  results include answers read "
            "straight from the search output.",
    "findings": "Findings",
    "no_findings": "Findings: none yet (not enough data)",
    "style": "Identifier queries: {a} miss rate (n={na})\n"
             "  vs natural-language queries: {b} (n={nb})",
    "bm25": "  replay with BM25 on: {k} of {n} missed targets are returned "
            "only with BM25.\n  Replay uses the current index, so this is "
            "an upper bound.",
    "concentrate": "Misses concentrate in: {cats}",
    "top": "Top result ignored, rank {rank} or lower opened instead: {v} of "
           "hits (n={n})",
    "under": "Under-use: {v} of episodes (n={n}).",
    "under_median": " Median {a} calls to first edit, vs {b} when search "
                    "was used.",
    "under_early": "  {v} start in the first 2 calls of a session.",
    "under_bound": "  Replay uses the current index, so this is an upper "
                   "bound.",
    "under_none": "Under-use: not evaluated (replay unavailable)",
    "under_excluded": "  {n} episodes left out: one of their calls cannot "
                      "be replayed as stored (a term was\n    removed at "
                      "capture, or it is empty or too long).",
    "under_cap": "  {n} episodes left out: the replay limit was reached "
                 "before them.",
    "under_gone": "  {n} episodes left out: their repo is no longer enabled "
                  "or has no index.",
    "early_cause": "  mostly at session start: check the session-start "
                   "injection",
    "over": "Likely over-use: {v} of searches. {a} prompt named a file, {b} "
            "results never opened.\n  {c} of all searches ran although the "
            "prompt named a file.",
    "outcome": "Calls to first edit: median {v} (n={n})",
    "cause": "  likely cause: {text}",
    "labels": "Episodes by label: {items}",
    "capture": "Capture check: {text} ({searches} searches, {attributed} "
               "attributed, {tools} tool events, {unavailable} episodes with "
               "search unavailable, {skipped} unreadable lines)",
    "replay_down": "replay: unavailable (daemon not running)",
    "replay_off": "replay: off (--no-replay)",
    "replay": "replay: {n} of {m} queries replayed",
    "replay_excluded": ", {k} excluded (not replayable as stored)",
    "replay_capped": ", {k} not sent (replay limit reached)",
    "replay_timeout": "replay: stopped after a request timed out; the rest "
                      "were not sent",
    "replay_deadline": "replay: stopped at the time limit; the rest were "
                       "not sent",
    "replay_warming": "replay: daemon warming (a replay makes an idle "
                      "daemon load its model), run again",
    "unclear": "Unclear episodes: {n}. Review locally with: code-search "
               "insights --episodes",
    "versions": "versions: schema {schema}, tool {tool}, commit {commits}, "
                "protocol {protocols}",
    "none": "none",
    "other": "other",
}
WHY = {
    "retrieval_failure": "searched, no returned file was opened or edited, "
                         "and a miss signal followed",
    "under_use": "no search, several grep or glob calls with changing "
                 "terms, and replaying one as a query returns the edited "
                 "file (current index, so an upper bound)",
    "named_file": "searched although the prompt named a file, and no "
                  "returned file was opened",
    "unopened": "searched, results never opened, no miss signal, then an "
                "edit",
    "search_unavailable": "a search was attempted but produced no usable "
                          "search record",
    "unopened_no_edit": "searched, results never opened, no miss signal, "
                        "no edit",
    "thrash_no_edit": "no search, several grep or glob calls with changing "
                      "terms, no edit",
    "thrash_created_file": "no search, several grep or glob calls with "
                           "changing terms, first edit created a new file",
    "thrash_not_confirmed": "no search, several grep or glob calls with "
                            "changing terms, replay did not return the "
                            "edited file",
    "replay_unavailable": "no search, several grep or glob calls with "
                          "changing terms, replay unavailable so under-use "
                          "could not be checked",
    "replay_excluded": "no search, several grep or glob calls with "
                       "changing terms, one of them cannot be replayed as "
                       "stored (a term was removed at capture, or it is "
                       "empty or too long), and no other call returned the "
                       "edited file",
    "replay_cap": "no search, several grep or glob calls with changing "
                  "terms, the replay limit was reached before under-use "
                  "could be checked",
    "repo_gone": "no search, several grep or glob calls with changing "
                 "terms, the repo is no longer enabled or has no index so "
                 "under-use could not be checked",
    "many_calls": "no search, more than 2 locating calls before the first "
                  "edit, no thrash",
}


def _words(*texts):
    out = set()
    for text in texts:
        out.update(w for w in re.split(r"[^A-Za-z]+",
                                       re.sub(r"\{[a-z_]*\}", " ", text)) if w)
    return out


# Every word the default text report can contain (spec 4.4, vocabulary test).
ALLOWED_WORDS = frozenset(_words(
    *_T.values(), *CAUSES.values(), *MEASURE_NAMES.values(),
    *VERDICT_TEXT.values(),
    *CAPTURE_TEXT.values(), *_VOCAB))

_COMMIT_RE = re.compile(r"[0-9a-f]{7,12}")
_PROTOCOL_RE = re.compile(r"[0-9a-f]{8}")
_VERSION_RE = re.compile(r"[0-9]{1,4}(\.[0-9]{1,4}){0,3}")
# 3 or 6 fraction digits: all that datetime.fromisoformat reads before 3.11
_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{3}|\.\d{6})?Z")


def _label(value, vocabulary):
    """The value if it is in the closed vocabulary, else "other"."""
    return value if isinstance(value, str) and value in vocabulary else "other"


# ---- reading events defensively ---------------------------------------------
def _str(v):
    return v if isinstance(v, str) else None


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return v if isinstance(v, list) else []


def _parse_ts(ts):
    if not isinstance(ts, str) or not _TS_RE.fullmatch(ts):
        return None
    try:
        return datetime.fromisoformat(ts[:-1] + "+00:00").timestamp()
    except ValueError:
        return None


class _Event(dict):
    """A cleaned event. A log line parses to a plain dict, never to this, so
    nothing in the log can pass for an event that was already cleaned."""


def _clean_event(ev):
    """One raw log event as a dict with known types, or None when it cannot
    be used. Unknown fields are ignored, missing ones get a neutral value."""
    if isinstance(ev, _Event):
        return ev
    if not isinstance(ev, dict):
        return None
    typ = ev.get("type")
    t = _parse_ts(ev.get("ts"))
    if t is None or not isinstance(typ, str) or typ not in EVENT_TYPES:
        return None
    out = _Event({"type": typ, "ts": ev["ts"], "_t": t,
                  "session_id": _str(ev.get("session_id")),
                  "repo_id": _str(ev.get("repo_id")) or "",
                  "family_id": _str(ev.get("family_id")) or "",
                  "build": _dict(ev.get("build"))})
    if typ == "search":
        settings = _dict(ev.get("settings"))
        cands = []
        for c in _list(ev.get("candidates")):
            c = _dict(c)
            rank, path = _int(c.get("rank")), _str(c.get("path"))
            if rank is None or path is None:
                continue
            dist = c.get("sem_dist")
            cands.append({
                "rank": rank, "returned": c.get("returned") is True,
                "path": path, "start_line": _int(c.get("start_line")),
                "end_line": _int(c.get("end_line")),
                "file_type": _str(c.get("file_type")) or "",
                "sem_dist": dist if isinstance(dist, float) else None})
        out.update(search_id=_str(ev.get("search_id")),
                   status=_str(ev.get("status")),
                   query=_str(ev.get("query")) or "", settings=settings,
                   use_bm25=settings.get("use_bm25") is True,
                   n_results=_int(settings.get("n_results")),
                   candidates=cands)
        return out
    if out["session_id"] is None:
        return None
    if typ == "prompt":
        named = ev.get("named_file")
        out.update(prompt_id=_str(ev.get("prompt_id")),
                   synthetic=ev.get("synthetic") is True,
                   named_file=named if isinstance(named, bool) else None)
    elif typ == "session_start":
        out["protocol_version"] = _str(ev.get("protocol_version"))
    elif typ == "tool":
        tool = _str(ev.get("tool"))
        if tool is None:
            return None
        bash = None
        if tool == "Bash":
            b = _dict(ev.get("bash"))
            segments = []
            for s in _list(b.get("segments")):
                s = _dict(s)
                if _str(s.get("type")) is None:
                    continue
                segments.append({
                    "type": s["type"], "cmd": _str(s.get("cmd")) or "",
                    "pattern": _str(s.get("pattern")),
                    "paths": [p for p in _list(s.get("paths"))
                              if isinstance(p, str)]})
            kind = b.get("kind")
            bash = {"kind": kind if kind in ("search", "locate") else "other",
                    "segments": segments}
        read, edit = _dict(ev.get("read")), _dict(ev.get("edit"))
        pattern = _dict(ev.get("grep")).get("pattern") if tool == "Grep" \
            else _dict(ev.get("glob")).get("pattern") if tool == "Glob" \
            else None
        out.update(prompt_id=_str(ev.get("prompt_id")),
                   actor=_str(ev.get("agent_id")) or "main",
                   tool=tool, ok=ev.get("ok") is True,
                   path=_str(ev.get("path")),
                   outside_repo=ev.get("outside_repo") is True,
                   duration_ms=_int(ev.get("duration_ms")),
                   offset=_int(read.get("offset")),
                   limit=_int(read.get("limit")),
                   pattern=_str(pattern),
                   start_line=_int(edit.get("start_line")),
                   end_line=_int(edit.get("end_line")),
                   created=edit.get("created") is True, bash=bash)
    return out


def _clean(events):
    """(clean events oldest first, number of unusable events)."""
    out, bad = [], 0
    for ev in events:
        c = _clean_event(ev)
        if c is None:
            bad += 1
        else:
            out.append(c)
    out.sort(key=lambda e: e["_t"])    # stable: equal stamps keep log order
    return out, bad


# ---- term definitions (spec 2.7) --------------------------------------------
def _segments(e, types):
    if e["bash"] is None:
        return []
    return [s for s in e["bash"]["segments"] if s["type"] in types]


def is_locating(e) -> bool:
    return e["tool"] in ("Read", "Grep", "Glob") or (
        e["bash"] is not None and e["bash"]["kind"] in ("search", "locate"))


def is_edit(e) -> bool:
    return e["ok"] and e["tool"] in EDIT_TOOLS and not e["outside_repo"] \
        and e["path"] is not None


def is_attempt(e) -> bool:
    return e["bash"] is not None and e["bash"]["kind"] == "search"


def _open_paths(e):
    if e["tool"] in ("Read", "Grep"):
        # a failed call showed nothing, so it is not an open
        return [e["path"]] if e["ok"] and e["path"] is not None else []
    paths = []
    for s in _segments(e, ("read",)):
        if s["cmd"] in OPEN_CMDS:
            paths.extend(s["paths"])
    return paths


def _patterns(e):
    """Patterns of a Grep or Glob call, or of a Bash call's grep and find
    segments. None when the event is none of those."""
    if e["tool"] in ("Grep", "Glob"):
        return [e["pattern"]] if e["pattern"] is not None else []
    segs = _segments(e, ("grep", "find"))
    if not segs:
        return None
    return [s["pattern"] for s in segs if s["pattern"] is not None]


def query_tokens(query: str) -> set:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", query)
    return {t for t in re.split(r"[^A-Za-z0-9]+", text.lower())
            if len(t) >= TERM_MIN_LEN}


def query_style(query: str) -> str:
    tokens = query.split()
    if len(tokens) <= 3 and any(
            re.search(r"[a-z][A-Z]", t) or "_" in t or "." in t or "::" in t
            or "(" in t for t in tokens):
        return "identifier"
    return "natural-language"


def _norm(s):
    return " ".join(s.lower().split())


# ---- tasks (spec 2.7) --------------------------------------------------------
def build_tasks(events) -> list:
    """Group hook events into tasks: one per user prompt of a session, plus
    one for the events before the session's first user prompt. Each task is
    a dict: session_id, prompt (the user prompt event or None), named_file,
    start, events (tool events, oldest first), searches (filled by
    join_searches). Tasks of one session are adjacent and in order."""
    clean, _bad = _clean(events)
    sessions = {}
    for e in clean:
        if e["type"] != "search":
            sessions.setdefault(e["session_id"], []).append(e)
    tasks = []
    for sid, evs in sessions.items():
        def new(prompt, start):
            return {"session_id": sid, "prompt": prompt,
                    "named_file": prompt["named_file"] if prompt else None,
                    "start": start, "events": [], "searches": []}
        prompts = [e for e in evs if e["type"] == "prompt"]
        user = [p for p in prompts if not p["synthetic"]]
        mine = [new(None, evs[0]["_t"])] + [new(p, p["_t"]) for p in user]
        starts = [p["_t"] for p in user]
        by_pid = {p["prompt_id"]: i for i, p in enumerate(prompts)
                  if p["prompt_id"] is not None}
        of_user = {id(p): i + 1 for i, p in enumerate(user)}
        for e in evs:
            if e["type"] != "tool":
                continue
            i = by_pid.get(e["prompt_id"]) if e["prompt_id"] else None
            if i is None:
                # no usable prompt id: the latest user prompt at or before it
                idx = bisect.bisect_right(starts, e["_t"])
            elif not prompts[i]["synthetic"]:
                idx = of_user[id(prompts[i])]
            else:
                # a synthetic prompt never starts a task
                idx = bisect.bisect_left(starts, prompts[i]["_t"])
            mine[idx]["events"].append(e)
        tasks.extend(mine)
    return tasks


# ---- joining search records to tasks (spec 2.4) ------------------------------
def join_searches(tasks, events) -> list:
    """Attribute search records: first to the search attempt (the Bash tool
    event) that produced them, then by the session id hint. Appends to each
    task's `searches` a dict {rec, actor, attempt, protocol} and returns the
    tasks. Records that fit nowhere are left out."""
    clean, _bad = _clean(events)
    searches = [e for e in clean if e["type"] == "search"]
    starts = {}                       # session -> session_start events
    for e in clean:
        if e["type"] == "session_start":
            starts.setdefault(e["session_id"], []).append(e)
    for tk in tasks:
        tk["searches"] = []
    by_repo = {}
    times = {}
    for si, s in enumerate(searches):
        by_repo.setdefault(s["repo_id"], []).append(si)
        times.setdefault(s["repo_id"], []).append(s["_t"])
    attempts = [(e, tk) for tk in tasks for e in tk["events"] if is_attempt(e)]
    pairs, free = [], []
    for ai, (a, _tk) in enumerate(attempts):
        free.append([None if s["pattern"] is None else _norm(s["pattern"])
                     for s in _segments(a, ("search",))])
        duration = JOIN_DEFAULT_DURATION_S if a["duration_ms"] is None \
            else a["duration_ms"] / 1000.0
        lo, hi = a["_t"] - duration - JOIN_BEFORE_S, a["_t"] + JOIN_AFTER_S
        mine = by_repo.get(a["repo_id"], [])       # oldest first
        first = bisect.bisect_left(times.get(a["repo_id"], []), lo)
        for k in range(first, len(mine)):
            si = mine[k]
            s = searches[si]
            if s["_t"] > hi:
                break
            if s["session_id"] is not None \
                    and s["session_id"] != a["session_id"]:
                continue
            pairs.append((abs(s["_t"] - a["_t"]), ai, si))
    pairs.sort()
    joined = {}                       # search index -> attempt index
    for exact in (True, False):       # same query first, then nearest in time
        for _dist, ai, si in pairs:
            if si in joined or not free[ai]:
                continue
            if exact:
                q = _norm(searches[si]["query"])
                if q not in free[ai]:
                    continue
                free[ai].remove(q)
            else:
                free[ai].pop()
            joined[si] = ai
    by_session = {}
    for tk in tasks:
        by_session.setdefault(tk["session_id"], []).append(tk)
    for si, s in enumerate(searches):
        if si in joined:
            a, tk = attempts[joined[si]]
            actor = a["actor"]
        elif s["session_id"] in by_session:
            # session id hint: placed by time, on the main thread
            mine = by_session[s["session_id"]]
            idx = bisect.bisect_right([t["start"] for t in mine[1:]], s["_t"])
            a, tk, actor = None, mine[idx], "main"
        else:
            continue
        protocol = None
        for st in starts.get(tk["session_id"], []):
            if st["_t"] <= s["_t"]:
                protocol = st["protocol_version"]
        tk["searches"].append({"rec": s, "actor": actor, "attempt": a,
                               "protocol": protocol})
    return tasks


# ---- replay ------------------------------------------------------------------
class Replay:
    """Wraps the replay callable `(repo_id, query, use_bm25) -> list of
    candidate dicts, or None when unavailable` with the limits of one run
    and the counts the report prints. With no callable every replay is
    unavailable. The callable may also return REPO_GONE, SKIPPED, TIMEOUT or
    WARMING.

    Limits: `cap` requests for each `kind` of replay ("thrash" for the
    under-use rule, "bm25" for the BM25 finding), so one cannot starve the
    other; `deadline_s` for all requests together; nothing is sent after the
    first TIMEOUT or WARMING.

    After a call that returned None, `last` says why: "unavailable" (no
    daemon, no usable answer, timeout, warming), "cap" (the cap or the
    deadline was reached, the request was not sent), "repo_gone", or
    "excluded" (the daemon refused the text: SKIPPED).

    `requested` counts what was sent: an item whose repo is gone was never
    sent, so it is not counted and does not use the budget."""

    def __init__(self, fn=None, cap=REPLAY_CAP, deadline_s=REPLAY_DEADLINE_S,
                 clock=time.monotonic):
        self.fn = fn
        self.cap = cap
        self.deadline_s = deadline_s
        self.requested = 0
        self.replayed = 0
        self.excluded = 0
        self.capped = 0           # distinct requests not sent: cap or deadline
        self.stopped = None       # None or one of REPLAY_STOPS
        self.last = None
        self._clock = clock
        self._start = None
        self._sent = {}
        self._cache = {}
        self._capped = set()
        self._excluded = set()

    def excludes(self, repo_id, query) -> bool:
        """True for stored text that is never replayed: it holds the
        `<abs>` mark (a term was replaced at capture, spec 2.6, so it is
        not the text that ran), or it is empty or longer than the daemon
        takes (`grep "" file` is stored as an empty pattern). Counted once
        per distinct text."""
        if ABS_MARK not in query and 0 < len(query) <= REPLAY_MAX_TEXT:
            return False
        self._excluded.add((repo_id, query))
        self.excluded = len(self._excluded)
        return True

    def __call__(self, repo_id, query, use_bm25, kind="thrash"):
        key = (repo_id, query, use_bm25)
        if key in self._cache:
            res, self.last = self._cache[key]
            return res
        if self.fn is None or self.stopped in ("timeout", "warming"):
            self.last = "unavailable"
            return None
        now = self._clock()
        if self._start is None:
            self._start = now
        if self.stopped is None and now - self._start > self.deadline_s:
            self.stopped = "deadline"
        if self.stopped == "deadline" or self._sent.get(kind, 0) >= self.cap:
            self._capped.add(key)
            self.capped = len(self._capped)
            self.last = "cap"
            return None
        self._sent[kind] = self._sent.get(kind, 0) + 1
        self.requested += 1
        try:
            res = self.fn(repo_id, query, use_bm25)
        except Exception:
            res = None
        why = "unavailable"
        if isinstance(res, list):
            res, why = [c for c in res if isinstance(c, dict)], None
            self.replayed += 1
        elif isinstance(res, str) and res == REPO_GONE:
            res, why = None, "repo_gone"
            self.requested -= 1          # nothing was sent for it
            self._sent[kind] -= 1
        elif isinstance(res, str) and res == SKIPPED:
            res, why = None, "excluded"
            self._excluded.add((repo_id, query))
            self.excluded = len(self._excluded)
        elif isinstance(res, str) and res in (TIMEOUT, WARMING):
            self.stopped, res = res, None
        else:
            res = None
        self._cache[key] = (res, why)
        self.last = why
        return res


def _returned_paths(candidates):
    return {c.get("path") for c in candidates if c.get("returned") is True}


# ---- episodes (spec 2.7, 2.8) ------------------------------------------------
def _overlap(lo, hi, cand):
    if cand["start_line"] is None or cand["end_line"] is None:
        return False
    return lo <= cand["end_line"] and (hi is None or hi >= cand["start_line"])


def _event_range(e):
    """(first line, last line or None for open-ended), or None."""
    if e["tool"] == "Read" and e["offset"] is not None:
        if e["limit"] is None:
            return e["offset"], None
        return e["offset"], e["offset"] + e["limit"] - 1
    if e["tool"] in EDIT_TOOLS and e["start_line"] is not None:
        return e["start_line"], e["end_line"] if e["end_line"] is not None \
            else e["start_line"]
    return None


def _score_searches(ep):
    """Outcome, hit rank and flags of every scored search of an episode."""
    events, scored = ep["events"], ep["scored"]
    touches = []                      # (time, path, event, is an edit)
    for e in events:
        if is_edit(e):
            touches.append((e["_t"], e["path"], e, True))
        else:
            touches.extend((e["_t"], p, e, False) for p in _open_paths(e))
    for s in scored:
        rec = s["rec"]
        s["returned"] = {}
        for c in rec["candidates"]:
            if c["returned"]:
                s["returned"].setdefault(c["path"], []).append(c)
        s["credits"] = []
        s["style"] = query_style(rec["query"])
        s["prompt_named_file"] = ep["named_file"] is True
    for t, path, e, edit in touches:
        # the most recent earlier scored search that returned this path ...
        owner = None
        for s in reversed(scored):
            if s["rec"]["_t"] < t and path in s["returned"]:
                owner = s
                break
        if owner is None:
            continue
        # ... unless the path was already known before that search
        t_s = owner["rec"]["_t"]
        if any(p == path and t2 < t_s for t2, p, _e, _x in touches):
            continue
        owner["credits"].append((e, path, edit))
    by_attempt = {}
    for s in ep["searches"]:
        if s["attempt"] is not None:
            by_attempt.setdefault(id(s["attempt"]), []).append(s)
    first_edit = ep["first_edit"]
    last_before_edit = None
    if first_edit is not None:
        for s in scored:
            if s["rec"]["_t"] < first_edit["_t"]:
                last_before_edit = s
    for s in scored:
        rec = s["rec"]
        t_s = rec["_t"]
        tokens = query_tokens(rec["query"])
        own = s["attempt"]
        # the actor's later calls; the search's own Bash call is not one
        later = [e for e in events if e["actor"] == s["actor"]
                 and e["_t"] > t_s and e is not own]

        def is_research(s2):
            rec2 = s2["rec"]
            dt = rec2["_t"] - t_s
            return rec2["status"] in SCORED_STATUS and 0 <= dt and (
                dt <= RESEARCH_WINDOW_S or (
                    dt <= MISS_WINDOW_S
                    and tokens & query_tokens(rec2["query"])))
        # What follows the search's own segment inside its own Bash call:
        # only that one segment is the search itself.
        own_later, own_patterns = [], []
        if own is not None:
            mine = by_attempt.get(id(own), [])
            own_later = mine[next(i for i, x in enumerate(mine)
                                  if x is s) + 1:]
            segs = own["bash"]["segments"]
            at = next((i for i, g in enumerate(segs) if g["type"] == "search"
                       and g["pattern"] is not None
                       and _norm(g["pattern"]) == _norm(rec["query"])), None)
            if at is not None:
                own_patterns = [g["pattern"] for g in segs[at + 1:]
                                if g["type"] in ("grep", "find")
                                and g["pattern"] is not None]
        # (a) re-search: the same actor's next locating call is a search
        if own_later:
            researched = is_research(own_later[0])
        else:
            nxt = next((e for e in later if is_locating(e)), None)
            researched = nxt is not None and is_attempt(nxt) and any(
                is_research(s2) for s2 in by_attempt.get(id(nxt), []))
        # (b) same-term grep
        same_term = any(tok in p.lower() for p in own_patterns
                        for tok in tokens)
        for e in later:
            if e["_t"] - t_s > MISS_WINDOW_S or e["tool"] == "Glob":
                continue
            for pattern in _patterns(e) or []:
                low = pattern.lower()
                if any(tok in low for tok in tokens):
                    same_term = True
        # (c) edited elsewhere
        elsewhere = s is last_before_edit \
            and first_edit["path"] not in s["returned"]
        s["hit_rank"] = s["rank_basis"] = None
        s["requeried"] = False
        if s["credits"]:
            strong = False
            best = None
            for e, path, edit in s["credits"]:
                cands = s["returned"][path]
                rng = _event_range(e)
                over = [c for c in cands if rng and _overlap(rng[0], rng[1], c)]
                if edit and over:
                    strong = True
                rank = min(c["rank"] for c in over or cands)
                if best is None or rank < best[0]:
                    best = (rank, "lines" if over else "file")
            s["hit_rank"], s["rank_basis"] = best
            s["outcome"] = "strong_hit" if strong else "hit"
            s["requeried"] = researched
        elif rec["status"] == "no_results" or researched or same_term \
                or elsewhere:
            s["outcome"] = "miss"
        else:
            s["outcome"] = "unopened"


def _make_episode(tasks):
    first = tasks[0]
    events = sorted((e for tk in tasks for e in tk["events"]),
                    key=lambda e: e["_t"])
    searches = sorted((s for tk in tasks for s in tk["searches"]),
                      key=lambda s: s["rec"]["_t"])
    scored = [s for s in searches if s["rec"]["status"] in SCORED_STATUS]
    edits = [e for e in events if is_edit(e)]
    first_edit = min(edits, key=lambda e: e["_t"]) if edits else None
    phase = [e for e in events
             if first_edit is None or e["_t"] < first_edit["_t"]]
    locating = [e for e in phase if is_locating(e)]
    segments = sum(len(_segments(e, ("search",)))
                   for e in events if is_attempt(e))
    ep = {
        "session_id": first["session_id"], "tasks": tasks,
        "named_file": first["named_file"], "events": events,
        "searches": searches, "scored": scored, "first_edit": first_edit,
        "start": events[0]["_t"], "ts": events[0]["ts"],
        "repo_id": events[0]["repo_id"], "family_id": events[0]["family_id"],
        "locating_calls": len(locating),
        "first_locating": next(e for e in events if is_locating(e)),
        "calls_to_first_edit": len(locating) if first_edit else None,
        # only records joined to an attempt answer for a search segment: a
        # record placed by the session hint does not stand in for a lost one
        "search_unavailable": segments > sum(
            s["attempt"] is not None for s in scored),
        "thrash": False, "thrash_patterns": [],
        "label": None, "reason": None,
    }
    _score_searches(ep)
    if not scored:
        calls, patterns = 0, []
        for e in phase:
            found = _patterns(e)
            if found is None:
                continue
            calls += 1
            for p in found:
                if p not in patterns:
                    patterns.append(p)
        if calls >= THRASH_MIN_CALLS and len(patterns) >= THRASH_MIN_CALLS:
            ep["thrash"], ep["thrash_patterns"] = True, patterns
    return ep


def _label_episode(ep):
    """Label and reason by the table of spec 2.8, first match wins. Returns
    False when only a replay can decide (rule 6)."""
    outcomes = [s["outcome"] for s in ep["scored"]]
    hit = any(o in ("hit", "strong_hit") for o in outcomes)
    edit = ep["first_edit"]
    if ep["search_unavailable"]:
        ep["label"], ep["reason"] = "unclear", "search_unavailable"
    elif outcomes and not hit and "miss" in outcomes:
        ep["label"] = "retrieval_failure"
    elif hit:
        ep["label"] = "good_use"
    elif outcomes and (edit is not None or ep["named_file"] is True):
        ep["label"] = "over_use"
        ep["reason"] = "named_file" if ep["named_file"] is True \
            else "unopened"
    elif outcomes:
        ep["label"], ep["reason"] = "unclear", "unopened_no_edit"
    elif ep["named_file"] is True or ep["locating_calls"] <= GOOD_SKIP_MAX:
        ep["label"] = "good_skip"
    elif not ep["thrash"]:
        ep["label"], ep["reason"] = "unclear", "many_calls"
    elif edit is None:
        ep["label"], ep["reason"] = "unclear", "thrash_no_edit"
    elif edit["created"]:
        ep["label"], ep["reason"] = "unclear", "thrash_created_file"
    else:
        return False
    return True


def _confirm_under_use(ep, replay):
    """Rule 6: replay the thrash patterns as queries with default settings.
    under_use when one returns the edited file."""
    edit = ep["first_edit"]
    whys = set()
    for pattern in ep["thrash_patterns"]:
        if replay.excludes(edit["repo_id"], pattern):
            whys.add("excluded")
            continue
        res = replay(edit["repo_id"], pattern, False)
        if res is None:
            whys.add(replay.last)
        elif edit["path"] in _returned_paths(res):
            ep["label"] = "under_use"
            return
    ep["label"] = "unclear"
    ep["reason"] = next((reason for why, reason in (
        ("unavailable", "replay_unavailable"), ("repo_gone", "repo_gone"),
        ("cap", "replay_cap"), ("excluded", "replay_excluded"))
        if why in whys), "thrash_not_confirmed")


def _edit_first(task) -> bool:
    for e in task["events"]:
        if is_edit(e):
            return True
        if is_locating(e):
            return False
    return False


def build_episodes(tasks, replay=None) -> list:
    """Episodes, oldest first: a task with a locating call, or two tasks
    joined by the merge rule. Each is a dict with its events, its searches
    (each with outcome, hit_rank, rank_basis, requeried, prompt_named_file),
    first_edit, calls_to_first_edit, search_unavailable, thrash, label and
    reason. `replay` is the replay callable (or a Replay); without it no
    episode can be confirmed as under_use."""
    if not isinstance(replay, Replay):
        replay = Replay(replay)
    episodes = []
    i = 0
    while i < len(tasks):
        t1 = tasks[i]
        i += 1
        if not any(is_locating(e) for e in t1["events"]):
            continue
        group = [t1]
        if not any(is_edit(e) for e in t1["events"]) and i < len(tasks) \
                and tasks[i]["session_id"] == t1["session_id"] \
                and _edit_first(tasks[i]):
            group.append(tasks[i])    # merge rule: at most two tasks
            i += 1
        episodes.append(_make_episode(group))
    pending = [ep for ep in episodes if not _label_episode(ep)]
    for ep in sorted(pending, key=lambda ep: ep["start"], reverse=True):
        _confirm_under_use(ep, replay)   # most recent first, under the cap
    episodes.sort(key=lambda ep: ep["start"])
    return episodes


# ---- health check (spec 4.5) -------------------------------------------------
def load_ranges(path=None) -> dict:
    """The ranges file, checked. ValueError when it cannot be trusted: a
    range with a missing or mistyped bound would call every value fine."""
    path = path or Path(__file__).with_name("health_ranges.json")
    ranges = json.loads(Path(path).read_text())
    if not isinstance(ranges, dict) \
            or not isinstance(ranges.get("provisional"), bool) \
            or _int(ranges.get("min_samples")) is None \
            or ranges["min_samples"] < 1 \
            or not isinstance(ranges.get("measures"), dict):
        raise ValueError("health ranges")
    for name in JUDGED:
        r = ranges["measures"].get(name)
        if not isinstance(r, dict):
            raise ValueError("health ranges")
        lo, hi = r.get("min"), r.get("max")
        if (lo is None and hi is None) \
                or (lo is not None and _bound(lo) is None) \
                or (hi is not None and _bound(hi) is None) \
                or (lo is not None and hi is not None and lo > hi):
            raise ValueError("health ranges")
    return ranges


def wilson(k, n):
    """Wilson 95% interval (low, high) for k successes out of n."""
    z = 1.96
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) \
        / (1 + z * z / n)
    return centre - half, centre + half


def _bound(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and 0 <= v <= 1:
        return float(v)
    return None


def _verdict(k, n, lo, hi, min_samples, provisional=False):
    """(value, low, high, verdict) of one judged measure. With no bound
    there is nothing to judge against: never "ok". A provisional range
    never says OUT OF RANGE: a value outside it is "outside_provisional",
    a verdict of its own that is never counted as in range."""
    if n < min_samples or n == 0:
        return None, None, None, "not enough data"
    p = k / n
    low, high = wilson(k, n)
    if lo is None and hi is None:
        verdict = "no_verdict"
    elif (lo is None or p >= lo) and (hi is None or p <= hi):
        verdict = "ok"
    elif provisional:
        verdict = "outside_provisional"
    elif lo is not None and high < lo:
        verdict = "OUT OF RANGE (low)"
    elif hi is not None and low > hi:
        verdict = "OUT OF RANGE (high)"
    else:
        verdict = "borderline"
    return p, low, high, verdict


# ---- the report ---------------------------------------------------------------
def _ratio(k, n):
    return round(k / n, 4) if n else None


def _median(values):
    return statistics.median(values) if values else None


def _resolution(path):
    """(lang, file_type) labels of a resolution file. The path stops here."""
    lang = LANG_MAP.get(Path(path).suffix.lower(), "unknown")
    return (_label(lang, LANGUAGES), _label(classify_file(path), FILE_TYPES))


def _seal(node, hex_re=None):
    """Last line of defence for the content contract: every string left in
    a report is a vocabulary label, a date or a version. A hex id passes
    only where one belongs: a short commit under `build_commits`, a
    protocol version under `protocols`."""
    if isinstance(node, dict):
        return {_seal_str(k): _seal(v, _HEX_UNDER.get(k))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_seal(v, hex_re) for v in node]
    if isinstance(node, str):
        return _seal_str(node, hex_re)
    if node is None or isinstance(node, (bool, int, float)):
        return node
    return "other"


_HEX_UNDER = {"build_commits": _COMMIT_RE, "protocols": _PROTOCOL_RE}


_KEYS = frozenset((
    "window", "first", "last", "days", "counts", "sessions", "searches",
    "searches_attributed", "scored_searches", "episodes",
    "search_unavailable_episodes", "tool_events", "skipped_lines", "labels",
    "unclear_reasons", "health", "provisional", "in_range", "judged",
    "min_samples", "measures", "name", "value", "n", "low", "high", "min",
    "max", "verdict", "concentrates", "findings", "id", "values", "label",
    "likely_cause_id", "capture_check", "status", "replay", "available",
    "replayed", "requested", "excluded", "disabled", "versions",
    "schema", "capped", "stopped", "repo_gone", "unregistered_events",
    "build_version", "build_commits", "protocols",
    "identifier_n", "natural_language_n", "identifier_miss_rate",
    "natural_language_miss_rate", "bm25_replayed", "bm25_added",
    "categories", "share", "rank", "rate", "evaluated", "under_use_episodes",
    "median_calls_without_search", "median_calls_with_search", "early_share",
    "named_file_rate", "unopened_rate", "prompt_named_file_share",
    "median_calls"))


def _seal_str(s, hex_re=None):
    if s in _VOCAB or s in _KEYS or (hex_re and hex_re.fullmatch(s)) \
            or _VERSION_RE.fullmatch(s) \
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return "other"


def build_report(events, ranges, replay=None, skipped=0, days=None,
                 replay_off=False, known_repos=None) -> dict:
    """The content-free report (the `--json` object) from raw events.
    `replay` is a callable `(repo_id, query, use_bm25) -> list of candidate
    dicts, or None when unavailable` (see Replay). `skipped` is the
    unreadable line count of usagelog.read_events. `known_repos` is the set
    of repo ids in the registry: events of other repos are still used, and
    counted so the report can say so."""
    clean, bad = _clean(events)
    if not isinstance(replay, Replay):
        replay = Replay(replay)
    tasks = join_searches(build_tasks(clean), clean)
    episodes = build_episodes(tasks, replay)

    searches = [e for e in clean if e["type"] == "search"]
    tools = [e for e in clean if e["type"] == "tool"]
    attributed = sum(len(tk["searches"]) for tk in tasks)
    scored = [s for ep in episodes for s in ep["scored"]]
    n_s = len(scored)
    judged_eps = [ep for ep in episodes if not ep["search_unavailable"]]
    n_e = len(judged_eps)
    hits = [s for s in scored if s["outcome"] in ("hit", "strong_hit")]
    misses = [s for s in scored if s["outcome"] == "miss"]
    labels = {name: 0 for name in LABELS}
    reasons = {name: 0 for name in UNCLEAR_REASONS}
    for ep in episodes:
        labels[ep["label"]] += 1
        if ep["label"] == "unclear":
            reasons[ep["reason"]] += 1
    skips = [ep for ep in judged_eps if not ep["scored"]]

    # findings that need replay: missed searches with a resolution file
    ep_of = {id(s): ep for ep in episodes for s in ep["scored"]}
    resolved = [(s, ep_of[id(s)]["first_edit"]["path"]) for s in misses
                if ep_of[id(s)]["first_edit"] is not None]
    # Each query runs twice, without and with BM25: only a target that BM25
    # adds counts, since today's index may return it either way.
    bm25_replayed = bm25_added = 0
    for s, target in sorted(resolved, key=lambda x: x[0]["rec"]["_t"],
                            reverse=True):
        rid, query = s["rec"]["repo_id"], s["rec"]["query"]
        if replay.excludes(rid, query):
            continue
        plain = replay(rid, query, False, kind="bm25")
        with_bm25 = None if plain is None \
            else replay(rid, query, True, kind="bm25")
        if with_bm25 is not None:
            bm25_replayed += 1
            bm25_added += target in _returned_paths(with_bm25) \
                and target not in _returned_paths(plain)

    findings = []
    # where misses concentrate
    cats = {}
    for _s, target in resolved:
        for cat in set(_resolution(target)):
            cats[cat] = cats.get(cat, 0) + 1
    concentrates = []
    if len(resolved) >= CONCENTRATE_MIN:
        top = sorted(((n, c) for c, n in cats.items()
                      if n >= CONCENTRATE_COUNT
                      and n / len(resolved) >= CONCENTRATE_SHARE),
                     key=lambda x: (-x[0], x[1]))[:3]
        concentrates = [{"label": c, "share": _ratio(n, len(resolved))}
                        for n, c in top]

    # miss rate by query style
    by_style = {st: [s for s in scored if s["style"] == st]
                for st in QUERY_STYLES}
    ident, natural = by_style["identifier"], by_style["natural-language"]
    if len(ident) >= STYLE_MIN and len(natural) >= STYLE_MIN:
        a = sum(s["outcome"] == "miss" for s in ident) / len(ident)
        b = sum(s["outcome"] == "miss" for s in natural) / len(natural)
        values = {"identifier_miss_rate": round(a, 4),
                  "identifier_n": len(ident),
                  "natural_language_miss_rate": round(b, 4),
                  "natural_language_n": len(natural)}
        if bm25_replayed >= BM25_REPLAY_MIN:
            values.update(bm25_replayed=bm25_replayed,
                          bm25_added=bm25_added)
        findings.append({"id": "miss_by_style", "values": values,
                         "likely_cause_id":
                             "bm25" if a - b >= STYLE_GAP else None})
    if concentrates:
        # The largest category decides. `prod` and `test` say where the
        # file lives, not why it was missed: they are passed over.
        cause = next(("scope" if c["label"] in ("doc", "generated")
                      else "config" if c["label"] in CONFIG_LANGS
                      else "language" for c in concentrates
                      if c["label"] not in ("prod", "test")), None)
        findings.append({"id": "miss_concentration",
                         "values": {"n": len(resolved),
                                    "categories": concentrates},
                         "likely_cause_id": cause})
    if len(hits) >= TOP_IGNORED_MIN:
        ignored = sum(s["hit_rank"] >= TOP_IGNORED_RANK for s in hits)
        findings.append({"id": "top_ignored",
                         "values": {"share": _ratio(ignored, len(hits)),
                                    "n": len(hits),
                                    "rank": TOP_IGNORED_RANK},
                         "likely_cause_id": "ranking"})
    # Under-use is not computable when the daemon gave no answer for a
    # thrash episode. Episodes that could not be checked for another reason
    # (LEFT_OUT_REASONS) leave the denominator and are counted.
    computable = reasons["replay_unavailable"] == 0
    under = [ep for ep in judged_eps if ep["label"] == "under_use"]
    left_out = {r: sum(ep["label"] == "unclear" and ep["reason"] == r
                       for ep in judged_eps) for r in LEFT_OUT_REASONS}
    under_n = n_e - sum(left_out.values())
    if not computable:
        findings.append({"id": "under_use", "values": {"evaluated": False},
                         "likely_cause_id": None})
    elif under_n >= UNDER_USE_MIN:
        session_tools = {}
        for e in tools:
            session_tools.setdefault(e["session_id"], []).append(e)
        early = sum(any(ep["first_locating"] is e for e in
                        session_tools.get(ep["session_id"], [])[:2])
                    for ep in under)
        early_share = _ratio(early, len(under))
        findings.append({
            "id": "under_use",
            "values": {
                "evaluated": True, "rate": _ratio(len(under), under_n),
                "n": under_n, "excluded": left_out["replay_excluded"],
                "capped": left_out["replay_cap"],
                "repo_gone": left_out["repo_gone"],
                "under_use_episodes": len(under),
                "median_calls_without_search": _median(
                    [ep["calls_to_first_edit"] for ep in judged_eps
                     if ep["first_edit"] and not ep["scored"]]),
                "median_calls_with_search": _median(
                    [ep["calls_to_first_edit"] for ep in judged_eps
                     if ep["first_edit"] and ep["scored"]]),
                "early_share": early_share},
            "likely_cause_id": None if not under else
            "protocol_session_start" if early_share >= EARLY_SHARE
            else "protocol"})
    if n_s >= OVER_USE_MIN:
        over = {r: sum(len(ep["scored"]) for ep in episodes
                       if ep["label"] == "over_use" and ep["reason"] == r)
                for r in OVER_USE_REASONS}
        total = sum(over.values())
        findings.append({
            "id": "over_use",
            "values": {"rate": _ratio(total, n_s), "n": n_s,
                       "named_file_rate": _ratio(over["named_file"], n_s),
                       "unopened_rate": _ratio(over["unopened"], n_s),
                       "prompt_named_file_share": _ratio(
                           sum(s["prompt_named_file"] for s in scored), n_s)},
            "likely_cause_id": "when_not_to_search" if total else None})
    with_edit = [ep["calls_to_first_edit"] for ep in episodes
                 if ep["first_edit"] is not None]
    if len(with_edit) >= OUTCOME_MIN:
        findings.append({"id": "outcome",
                         "values": {"median_calls": _median(with_edit),
                                    "n": len(with_edit)},
                         "likely_cause_id": None})
    if hits:
        findings.append({"id": "requeried",
                         "values": {"share": _ratio(
                             sum(s["requeried"] for s in hits), len(hits)),
                             "n": len(hits)},
                         "likely_cause_id": None})

    # health check
    min_samples = _int(ranges.get("min_samples")) or 50
    if min_samples < 1:
        min_samples = 50
    provisional = ranges.get("provisional") is not False
    range_of = _dict(ranges.get("measures"))
    counts_of = {"hit_rate": len(hits),
                 "top_result_hit_rate": sum(s["hit_rank"] == 1 for s in hits),
                 "miss_rate": len(misses)}
    measures = []
    for name in JUDGED:
        r = _dict(range_of.get(name))
        lo, hi = _bound(r.get("min")), _bound(r.get("max"))
        value, low, high, verdict = _verdict(counts_of[name], n_s, lo, hi,
                                             min_samples, provisional)
        measures.append({
            "name": name, "value": value and round(value, 4), "n": n_s,
            "low": low and round(low, 4), "high": high and round(high, 4),
            "min": lo, "max": hi, "verdict": verdict,
            "concentrates": [c["label"] for c in concentrates]
            if name == "miss_rate" and verdict.startswith("OUT") else []})
    measures.append({"name": "skip_rate", "value": _ratio(len(skips), n_e),
                     "n": n_e, "low": None, "high": None, "min": None,
                     "max": None, "verdict": "no_verdict",
                     "concentrates": []})
    judged = [m for m in measures[:3]
              if m["verdict"] not in ("not enough data", "no_verdict")]
    unregistered = 0 if known_repos is None else sum(
        bool(e["repo_id"]) and e["repo_id"] not in known_repos
        for e in clean)

    # capture check, first match wins
    if not clean:
        status = "no data"
    elif len(searches) >= 5 and not tools:
        status = "hooks not delivering"
    elif len(searches) >= 10 and attributed < 0.5 * len(searches):
        status = "searches unattributed"
    else:
        status = "ok"

    builds = [e["build"] for e in clean if e["build"]]
    version = next((_str(b.get("version")) for b in reversed(builds)
                    if _str(b.get("version"))), None)
    report = {
        "window": {"first": clean[0]["ts"][:10] if clean else None,
                   "last": clean[-1]["ts"][:10] if clean else None,
                   "days": _int(days)},
        "counts": {
            "sessions": len({e["session_id"] for e in clean
                             if e["type"] != "search"}),
            "searches": len(searches), "searches_attributed": attributed,
            "scored_searches": n_s, "episodes": len(episodes),
            "search_unavailable_episodes": len(episodes) - n_e,
            "tool_events": len(tools),
            "skipped_lines": (_int(skipped) or 0) + bad,
            "unregistered_events": unregistered,
            "labels": labels, "unclear_reasons": reasons},
        "health": {"provisional": provisional,
                   "in_range": sum(m["verdict"] == "ok" for m in judged),
                   "judged": len(judged), "min_samples": min_samples,
                   "measures": measures},
        "findings": findings,
        "capture_check": {"status": status},
        "replay": {"available": replay.fn is not None,
                   "replayed": replay.replayed,
                   "requested": replay.requested,
                   "excluded": replay.excluded,
                   "capped": replay.capped,
                   "stopped": replay.stopped,
                   "disabled": bool(replay_off)},
        "versions": {
            "schema": 2,
            "build_version": version if version
            and _VERSION_RE.fullmatch(version) else None,
            "build_commits": sorted({
                b["commit"] for b in builds
                if isinstance(b.get("commit"), str)
                and _COMMIT_RE.fullmatch(b["commit"])}),
            "protocols": sorted({
                e["protocol_version"] for e in clean
                if e["type"] == "session_start"
                and e["protocol_version"] is not None
                and _PROTOCOL_RE.fullmatch(e["protocol_version"])})},
    }
    return _seal(report)


# ---- rendering ------------------------------------------------------------------
def render_json(report) -> str:
    return json.dumps(_seal(report), indent=2)


def _pct(v):
    return "--" if v is None else "%d%%" % round(v * 100)


def _num(v):
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return "{:,}".format(v) if isinstance(v, int) else "%.1f" % v


def render_text(report) -> str:
    report = _seal(report)
    counts, health = report["counts"], report["health"]
    out = []
    if report["window"]["first"] is None:
        out.append(_T["head_empty"])
    else:
        out.append(_T["head"].format(
            first=report["window"]["first"], last=report["window"]["last"],
            sessions=_num(counts["sessions"]),
            searches=_num(counts["searches"]),
            episodes=_num(counts["episodes"])))
    if report["window"]["days"] is not None:
        out.append(_T["window"].format(days=_num(report["window"]["days"])))
    if counts["unregistered_events"]:
        out.append(_T["unregistered"].format(
            n=_num(counts["unregistered_events"])))
    out.append("")
    out.append(_T["health_prov" if health["provisional"] else "health"])
    if health["judged"]:
        out.append(_T["working_prov" if health["provisional"]
                      else "working"].format(x=health["in_range"],
                                             y=health["judged"]))
    else:
        out.append(_T["not_enough"].format(
            n=_num(counts["scored_searches"]), need=health["min_samples"]))
    for m in health["measures"]:
        name = MEASURE_NAMES.get(m["name"], _T["other"])
        if m["verdict"] not in VERDICTS or m["verdict"] == "no_verdict" \
                or (m["verdict"] != "not enough data"
                    and m["min"] is None and m["max"] is None):
            out.append("  %-21s %4s   %s" % (name, _pct(m["value"]),
                                             _T["no_range"]))
            continue
        if m["verdict"] == "not enough data":
            out.append("  %-21s        %s" % (name, _T["few"].format(
                n=m["n"], need=health["min_samples"])))
            continue
        if m["min"] is not None and m["max"] is not None:
            expected = _T["between"].format(lo=_pct(m["min"]),
                                            hi=_pct(m["max"]))
        elif m["min"] is not None:
            expected = _T["at_least"].format(v=_pct(m["min"]))
        else:
            expected = _T["at_most"].format(v=_pct(m["max"]))
        out.append("  %-21s %4s   %-22s  %s" % (
            name, _pct(m["value"]), expected,
            VERDICT_TEXT.get(m["verdict"], m["verdict"])))
        if m["concentrates"]:
            out.append(_T["concentrate_under"].format(
                cats=", ".join(m["concentrates"])))
    out.append(_T["bias"])
    out.append("")

    lines = []
    for f in report["findings"]:
        v, body = f["values"], []
        if f["id"] == "miss_by_style":
            body.append(_T["style"].format(
                a=_pct(v["identifier_miss_rate"]), na=v["identifier_n"],
                b=_pct(v["natural_language_miss_rate"]),
                nb=v["natural_language_n"]))
            if "bm25_replayed" in v:
                body.append(_T["bm25"].format(k=v["bm25_added"],
                                              n=v["bm25_replayed"]))
        elif f["id"] == "miss_concentration":
            body.append(_T["concentrate"].format(cats=", ".join(
                "%s (%s)" % (c["label"], _pct(c["share"]))
                for c in v["categories"])))
        elif f["id"] == "top_ignored":
            body.append(_T["top"].format(rank=v["rank"], v=_pct(v["share"]),
                                         n=v["n"]))
        elif f["id"] == "under_use" and not v["evaluated"]:
            body.append(_T["under_none"])
        elif f["id"] == "under_use":
            line = _T["under"].format(v=_pct(v["rate"]), n=v["n"])
            a, b = v["median_calls_without_search"], \
                v["median_calls_with_search"]
            if a is not None and b is not None:
                line += _T["under_median"].format(a=_num(a), b=_num(b))
            body.append(line)
            if v["early_share"] is not None:
                body.append(_T["under_early"].format(v=_pct(v["early_share"])))
            body.append(_T["under_bound"])
            for key, template in (("excluded", "under_excluded"),
                                  ("capped", "under_cap"),
                                  ("repo_gone", "under_gone")):
                if v[key]:
                    body.append(_T[template].format(n=_num(v[key])))
        elif f["id"] == "over_use":
            body.append(_T["over"].format(
                v=_pct(v["rate"]), a=_pct(v["named_file_rate"]),
                b=_pct(v["unopened_rate"]),
                c=_pct(v["prompt_named_file_share"])))
        elif f["id"] == "outcome":
            body.append(_T["outcome"].format(v=_num(v["median_calls"]),
                                             n=v["n"]))
        else:
            continue                  # json only (requeried)
        if f["likely_cause_id"] in CAUSES:
            body.append(_T["cause"].format(text=CAUSES[f["likely_cause_id"]]))
            if f["likely_cause_id"] == "protocol_session_start":
                body.append(_T["early_cause"])
        lines.extend(body)
    out.extend([_T["findings"]] + lines if lines else [_T["no_findings"]])
    out.append("")

    shown = ["%s %s" % (name, _num(n)) for name, n in counts["labels"].items()
             if n]
    if shown:
        out.append(_T["labels"].format(items=", ".join(shown)))
    out.append(_T["capture"].format(
        text=CAPTURE_TEXT.get(report["capture_check"]["status"], _T["other"]),
        searches=_num(counts["searches"]),
        attributed=_num(counts["searches_attributed"]),
        tools=_num(counts["tool_events"]),
        unavailable=_num(counts["search_unavailable_episodes"]),
        skipped=_num(counts["skipped_lines"])))
    replay = report["replay"]
    if replay["disabled"]:
        out.append(_T["replay_off"])
    elif not replay["available"]:
        out.append(_T["replay_down"])
    else:
        line = _T["replay"].format(n=replay["replayed"],
                                   m=replay["requested"])
        if replay["excluded"]:
            line += _T["replay_excluded"].format(k=_num(replay["excluded"]))
        if replay["capped"]:
            line += _T["replay_capped"].format(k=_num(replay["capped"]))
        out.append(line)
        if replay["stopped"] in REPLAY_STOPS:
            out.append(_T["replay_" + replay["stopped"]])
    if counts["labels"].get("unclear"):
        out.append(_T["unclear"].format(n=_num(counts["labels"]["unclear"])))
    ver = report["versions"]
    out.append(_T["versions"].format(
        schema=ver["schema"], tool=ver["build_version"] or _T["none"],
        commits=", ".join(ver["build_commits"]) or _T["none"],
        protocols=", ".join(ver["protocols"]) or _T["none"]))
    return "\n".join(out)


# ---- episode review (spec 4.8): the one view with content ------------------------
def _q(s):
    """Quoted for a terminal: no raw control characters from the log."""
    return json.dumps(s if isinstance(s, str) else "", ensure_ascii=True)


def _bare(s, limit):
    """A short log-derived token, unquoted: cut to `limit` characters, then
    escaped like _q, so it cannot hold a control character, a line break or
    anything outside ASCII."""
    return _q(s[:limit] if isinstance(s, str) else "")[1:-1]


def _known(value, vocabulary):
    return value if isinstance(value, str) and value in vocabulary \
        else "unknown"


def _clock(e):
    return e["ts"][11:19]


def render_episodes(episodes, limit=20, repo_paths=None) -> str:
    """Failed and unclear episodes in full local detail, most recent first.
    `repo_paths` maps family_id to the repo's main path (from the registry).
    The first and the last line say the output is for this machine only.
    Every string that comes from the log goes through _q, _bare or _known."""
    repo_paths = repo_paths or {}
    shown = sorted((ep for ep in episodes if ep["label"] in REVIEW_LABELS),
                   key=lambda ep: ep["start"], reverse=True)
    total = len(shown)
    shown = shown[:max(0, limit)]
    out = [LOCAL_ONLY]
    if not shown:
        out.append("no failed or unclear episodes")
    for n, ep in enumerate(shown, 1):
        why = ep["reason"] if ep["reason"] else ep["label"]
        title = ep["label"] + (" (%s)" % ep["reason"] if ep["reason"] else "")
        where = repo_paths.get(ep["family_id"])
        out.append("")
        out.append("episode %d of %d: %s   %s %s UTC   repo: %s   session %s"
                   % (n, total, title, ep["ts"][:10], ep["ts"][11:16],
                      "(not in registry)" if where is None else _q(where),
                      _bare(ep["session_id"], 8)))
        named = ep["named_file"]
        out.append("  prompt: named_file=%s" % (
            "unknown" if named is None else str(named).lower()))
        items = [(e["_t"], 0, e) for e in ep["events"]] \
            + [(s["rec"]["_t"], 1, s) for s in ep["searches"]]
        for _t, is_search, x in sorted(items, key=lambda i: i[:2]):
            if is_search:
                out.extend(_search_lines(x))
            else:
                out.append(_tool_line(x))
        out.append("  why this label: " + WHY.get(why, why))
    out.append("")
    out.append(LOCAL_ONLY)
    return "\n".join(out)


def _actor(name):
    return "main" if name == "main" else "agent:" + _bare(name, 4)


def _tool_line(e):
    detail = []
    if e["bash"] is not None:
        detail.append(e["bash"]["kind"])
        for s in e["bash"]["segments"]:
            part = "[" + _bare(s["cmd"], 40)
            if s["pattern"] is not None:
                part += " " + _q(s["pattern"])
            detail.append(" ".join([part] + [_q(p) for p in s["paths"]]) + "]")
    else:
        if e["pattern"] is not None:
            detail.append("pattern=" + _q(e["pattern"]))
        if e["path"] is not None:
            where = _q(e["path"])
            rng = _event_range(e)
            if rng:
                where += ":%d-%s" % (rng[0], "" if rng[1] is None else rng[1])
            detail.append(("path=" if e["pattern"] is not None else "")
                          + where)
        elif e["outside_repo"]:
            detail.append("(outside the repo)")
    if not e["ok"]:
        detail.append("FAILED")
    return "  %s  %-10s %-6s %s" % (_clock(e), _actor(e["actor"]),
                                    _bare(e["tool"], 12), "  ".join(detail))


def _search_lines(s):
    rec = s["rec"]
    head = "  %s  %-10s search %s  bm25=%s n=%s  status=%s" % (
        _clock(rec), _actor(s["actor"]), _q(rec["query"]),
        "on" if rec["use_bm25"] else "off", rec["n_results"],
        _known(rec["status"], SEARCH_STATUS))
    if "outcome" in s:
        head += "  outcome=%s" % s["outcome"]
        if s["hit_rank"] is not None:
            head += " hit_rank=%d (%s)" % (s["hit_rank"], s["rank_basis"])
    lines = [head]
    for c in rec["candidates"]:
        if not c["returned"]:
            continue
        lines.append("               %d  %s:%s-%s [%s]  dist=%s   returned" % (
            c["rank"], _q(c["path"]), c["start_line"], c["end_line"],
            _known(c["file_type"], FILE_TYPES),
            "n/a" if c["sem_dist"] is None else "%.2f" % c["sem_dist"]))
    rest = sum(not c["returned"] for c in rec["candidates"])
    if rest:
        lines.append("               ... %d more candidates not returned"
                     % rest)
    return lines


# ---- the command -------------------------------------------------------------------
def _registry_repos():
    """({repo_id: path}, {repo_id: family_id}, {family_id: [paths, the main
    path first]}, {family_id: main path}) from the registry."""
    from engine import registry
    where, family, paths_of, main = {}, {}, {}, {}
    for fam_id, fam in _dict(_dict(registry.load()).get("repos")).items():
        fam = _dict(fam)
        if isinstance(fam.get("main_path"), str):
            main[fam_id] = fam["main_path"]
        for rid, wt in _dict(fam.get("worktrees")).items():
            if isinstance(_dict(wt).get("path"), str):
                where[rid] = wt["path"]
                family[rid] = fam_id
                paths_of.setdefault(fam_id, []).append(wt["path"])
        paths_of.get(fam_id, []).sort(key=lambda p: p != main.get(fam_id))
    return where, family, paths_of, main


def _daemon_replay(family_of=None, sleep=time.sleep, clock=time.monotonic):
    """The replay callable backed by the running daemon, or None when no
    daemon answers. Never starts one. `family_of` maps the repo ids of the
    log to their family ids, so a query of a worktree that is gone can run
    on another live worktree of its family (stored paths are relative)."""
    from engine import client
    try:
        if not client.request({"cmd": "ping"}, timeout=3.0).get("ok"):
            return None
    except client.DaemonUnavailable:
        return None
    where, family, paths_of, _main = _registry_repos()
    family_of = dict(family_of or {})
    state = {"waited": False}

    def ask(path, query, use_bm25):
        """The daemon's answer as a dict, or TIMEOUT, or None."""
        start = clock()
        try:
            resp = client.request(
                {"cmd": "replay", "repo": path, "query": query,
                 "n_results": 5, "all_files": False, "use_bm25": use_bm25},
                timeout=REPLAY_TIMEOUT_S)
        except client.DaemonUnavailable:
            return TIMEOUT if clock() - start >= REPLAY_TIMEOUT_S - 1 \
                else None
        return resp if isinstance(resp, dict) else None

    def replay(repo_id, query, use_bm25):
        own = where.get(repo_id)
        fam = family.get(repo_id) or family_of.get(repo_id)
        tried = ([own] if own else []) + [
            p for p in paths_of.get(fam, []) if p != own]
        for path in tried:
            if not Path(path).exists():
                continue
            resp = ask(path, query, use_bm25)
            if isinstance(resp, dict) and resp.get("status") == "warming" \
                    and not state["waited"]:
                # one bounded wait per run, then the report says "run again"
                state["waited"] = True
                end = clock() + REPLAY_WARM_WAIT_S
                while clock() < end and isinstance(resp, dict) \
                        and resp.get("status") == "warming":
                    sleep(REPLAY_WARM_POLL_S)
                    resp = ask(path, query, use_bm25)
            if not isinstance(resp, dict):
                return resp               # None or TIMEOUT
            if resp.get("ok") is True:
                return resp.get("candidates")
            if resp.get("status") == "warming":
                return WARMING
            if resp.get("error") == "not enabled" \
                    or resp.get("status") == "empty":
                continue                  # try another worktree of the family
            if resp.get("error") == "bad request":
                return SKIPPED            # the text, not the daemon
            return None
        return REPO_GONE
    return replay


def _run(args) -> int:
    from engine import registry, repoident, usagelog
    if args.episodes and args.json:
        # the episode view has content: it stays a terminal view
        print("insights --episodes has no --json", file=sys.stderr)
        return 2
    try:
        events, skipped = usagelog.read_events(args.days)
    except usagelog.LogUnreadable:
        print(LOG_UNREADABLE, file=sys.stderr)
        return 1
    if args.repo:
        root = repoident.repo_root(Path.cwd())
        if root is None:
            print("not a git repository", file=sys.stderr)
            return 1
        family = registry.resolve(root).family_id
        events = [e for e in events if e.get("family_id") == family]
    replay = None
    if not args.no_replay:
        replay = _daemon_replay({
            e["repo_id"]: e["family_id"] for e in events
            if isinstance(e.get("repo_id"), str)
            and isinstance(e.get("family_id"), str)})
    where, _family, _paths_of, main = _registry_repos()
    if args.episodes:
        tasks = join_searches(build_tasks(events), events)
        episodes = build_episodes(tasks, replay)
        print(render_episodes(episodes, args.limit, main))
        return 0
    report = build_report(events, load_ranges(), replay, skipped=skipped,
                          days=args.days, replay_off=args.no_replay,
                          known_repos=set(where))
    print(render_json(report) if args.json else render_text(report))
    return 0


def run(args) -> int:
    """Body of `code-search insights`. Any exception becomes one fixed
    sentence, because a traceback could quote the log."""
    try:
        rc = _run(args)
    except Exception:
        print(INTERNAL_ERROR, file=sys.stderr)
        rc = 1
    if rc and getattr(args, "episodes", False):
        # the episode view names this rule on every run, failed ones too
        print(LOCAL_ONLY, file=sys.stderr)
    return rc
