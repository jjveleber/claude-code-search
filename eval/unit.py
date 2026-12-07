import sys
import os
import json
import time
from datetime import datetime

from eval.report import capture_git_metadata, write_report

_EVAL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCHMARK_DIR = os.path.join(os.path.dirname(__file__), "benchmarks")
REPLAY_TIMEOUT = 120.0   # one replay request
WARM_DEADLINE = 600.0    # waiting for the model and the index


def ranked_files(candidates):
    """Ranked file paths from the daemon's replay candidates: paths of the
    returned chunks in rank order (relevance order, not the printed MATCH
    order), each file once. Candidates that a search would not have printed
    are left out: nobody can open a file that was never shown."""
    paths = []
    for c in sorted(candidates, key=lambda c: c["rank"]):
        if c.get("returned") is True and c["path"] not in paths:
            paths.append(c["path"])
    return paths


def replay(repo, query, top):
    """Ranked candidates for one query from the search daemon's `replay`
    command. The repo must be enabled (`code-search enable`). Waits while
    the model or the index is warming up."""
    if _EVAL_ROOT not in sys.path:
        sys.path.insert(0, _EVAL_ROOT)
    from engine import client
    if not client.ensure_daemon():
        print("Error: search daemon unavailable. Run: code-search setup", file=sys.stderr)
        sys.exit(1)
    deadline = time.time() + WARM_DEADLINE
    while True:
        resp = client.request(
            {"cmd": "replay", "repo": repo, "query": query, "n_results": top,
             "all_files": False, "use_bm25": False}, timeout=REPLAY_TIMEOUT)
        if resp.get("status") == "warming" and time.time() < deadline:
            time.sleep(2.0)
            continue
        if not resp.get("ok"):
            print(f"Error: replay failed for {repo}: {resp.get('status') or resp.get('error')}. "
                  f"Run 'code-search enable' in that repo and wait for its index.", file=sys.stderr)
            sys.exit(1)
        return resp["candidates"]


def score_entry(results, expected, acceptable, k):
    """Score a single benchmark entry against search results."""
    top_k = results[:k]

    # Recall: did any expected file appear in top-k?
    hit = any(f in top_k for f in expected)
    recall_at_k = 1.0 if hit else 0.0

    # MRR: reciprocal rank of first expected hit
    reciprocal_rank = 0.0
    for rank, path in enumerate(top_k, 1):
        if path in expected:
            reciprocal_rank = 1.0 / rank
            break

    # Precision: (expected hits + 0.5 * acceptable hits) / k
    expected_hits = sum(1 for p in top_k if p in expected)
    acceptable_hits = sum(1 for p in top_k if p in acceptable and p not in expected)
    precision_at_k = (expected_hits + 0.5 * acceptable_hits) / k if k > 0 else 0.0

    return {
        "hit": hit,
        "recall_at_k": recall_at_k,
        "reciprocal_rank": reciprocal_rank,
        "precision_at_k": precision_at_k,
    }


def aggregate_unit_metrics(task_results):
    """Aggregate per-task scores into summary metrics."""
    n = len(task_results)
    if n == 0:
        return {"hit_rate": 0.0, "recall_at_k": 0.0, "MRR": 0.0, "precision_at_k": 0.0}
    return {
        "hit_rate": sum(r["hit"] for r in task_results) / n,
        "recall_at_k": sum(r["recall_at_k"] for r in task_results) / n,
        "MRR": sum(r["reciprocal_rank"] for r in task_results) / n,
        "precision_at_k": sum(r["precision_at_k"] for r in task_results) / n,
    }


def load_benchmark(benchmark_file):
    with open(benchmark_file) as f:
        return json.load(f)


def run_unit_eval(benchmark_file, top=5, config=None, repo_path=None):
    """Run unit eval against all benchmark entries. Returns a report dict.
    Results come from the search daemon (`replay`), for repo_path or, when
    it is not given, for this repo."""
    entries = load_benchmark(benchmark_file)
    if config is None:
        config = {}

    full_config = {"chunk_size": 60, "overlap": 10, "top": top}
    full_config.update(config)

    repo = os.path.abspath(repo_path or _EVAL_ROOT)

    task_results = []
    for entry in entries:
        expected = entry.get("expected_search_targets") or entry.get("expected_files", [])
        acceptable = entry.get("acceptable_files", [])

        if not expected:
            print(f"  [skip] {entry['id']} — no expected_files or expected_search_targets", file=sys.stderr)
            continue

        paths = ranked_files(replay(repo, entry["prompt"], top))
        scores = score_entry(paths, expected, acceptable, k=top)

        task_result = {
            "id": entry["id"],
            "query": entry["prompt"],
            "results": [{"rank": i + 1, "path": p} for i, p in enumerate(paths)],
            **scores,
        }
        task_results.append(task_result)
        status = "✓" if scores["hit"] else "✗"
        print(f"  {status} {entry['id']}  MRR={scores['reciprocal_rank']:.2f}")

    summary = aggregate_unit_metrics(task_results)

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "mode": "unit",
        "git": capture_git_metadata(),
        "config": full_config,
        "tasks": task_results,
        "summary": summary,
    }
