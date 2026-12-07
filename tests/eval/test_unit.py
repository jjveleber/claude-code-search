import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import json

import eval.unit as unit
from eval.unit import ranked_files, score_entry, aggregate_unit_metrics, run_unit_eval


def _cand(rank, path, returned=True):
    return {"rank": rank, "path": path, "start_line": 1, "end_line": 9,
            "returned": returned, "file_type": "prod", "lang": "c"}


def test_ranked_files_are_returned_chunks_in_rank_order_without_repeats():
    candidates = [
        _cand(2, "llvm/lib/Target/X86/X86ISelLowering.cpp"),
        _cand(1, "llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp"),
        _cand(3, "llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp"),
        _cand(4, "other.cpp", returned=False),
    ]
    assert ranked_files(candidates) == [
        "llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp",
        "llvm/lib/Target/X86/X86ISelLowering.cpp",
    ]                    # other.cpp was a candidate that was never printed
    assert ranked_files([]) == []


def test_run_unit_eval_scores_the_daemons_replay(tmp_path, monkeypatch):
    from engine import client
    bench = tmp_path / "bench.json"
    bench.write_text(json.dumps([
        {"id": "t-1", "prompt": "find the GIL", "expected_files": [],
         "expected_search_targets": ["Python/ceval_gil.c"], "acceptable_files": []},
        {"id": "t-2", "prompt": "find the parser", "expected_files": ["Parser/parser.c"]},
        {"id": "t-3", "prompt": "no target", "expected_files": []},
    ]))
    requests = []
    answers = iter([
        {"ok": False, "status": "warming"},
        {"ok": True, "candidates": [_cand(1, "Python/pystate.c"), _cand(2, "Python/ceval_gil.c")]},
        {"ok": True, "candidates": [_cand(1, "Lib/ast.py")]},
    ])

    def fake_request(payload, timeout=30.0):
        requests.append((payload, timeout))
        return next(answers)

    monkeypatch.setattr(client, "ensure_daemon", lambda: True)
    monkeypatch.setattr(client, "request", fake_request)
    monkeypatch.setattr(unit.time, "sleep", lambda s: None)
    monkeypatch.setattr(unit, "capture_git_metadata", lambda: {})
    report = run_unit_eval(str(bench), top=5, repo_path=str(tmp_path))
    # a warming answer is retried; the entry with no target is skipped
    assert [r[0]["query"] for r in requests] == ["find the GIL", "find the GIL", "find the parser"]
    assert requests[0] == ({"cmd": "replay", "repo": str(tmp_path), "query": "find the GIL",
                            "n_results": 5, "all_files": False, "use_bm25": False}, 120.0)
    assert [t["id"] for t in report["tasks"]] == ["t-1", "t-2"]
    assert report["tasks"][0]["results"] == [{"rank": 1, "path": "Python/pystate.c"},
                                             {"rank": 2, "path": "Python/ceval_gil.c"}]
    assert report["tasks"][0]["reciprocal_rank"] == 0.5
    assert report["summary"]["hit_rate"] == 0.5 and report["summary"]["MRR"] == 0.25


def test_run_unit_eval_stops_when_the_repo_is_not_searchable(tmp_path, monkeypatch, capsys):
    from engine import client
    bench = tmp_path / "bench.json"
    bench.write_text(json.dumps([{"id": "t-1", "prompt": "q", "expected_files": ["a.c"]}]))
    monkeypatch.setattr(client, "ensure_daemon", lambda: True)
    monkeypatch.setattr(client, "request",
                        lambda payload, timeout=30.0: {"ok": False, "error": "not enabled"})
    with pytest.raises(SystemExit):
        run_unit_eval(str(bench), repo_path=str(tmp_path))
    assert "code-search enable" in capsys.readouterr().err


def test_score_entry_hit_at_rank_1():
    result = score_entry(
        results=["llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp", "other.cpp"],
        expected=["llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp"],
        acceptable=[],
        k=5,
    )
    assert result["hit"] is True
    assert result["recall_at_k"] == 1.0
    assert result["reciprocal_rank"] == 1.0
    assert result["precision_at_k"] == pytest.approx(1.0 / 5)


def test_score_entry_miss():
    result = score_entry(
        results=["other.cpp", "another.cpp"],
        expected=["llvm/lib/CodeGen/SelectionDAG/LegalizeVectorOps.cpp"],
        acceptable=[],
        k=5,
    )
    assert result["hit"] is False
    assert result["recall_at_k"] == 0.0
    assert result["reciprocal_rank"] == 0.0
    assert result["precision_at_k"] == 0.0


def test_score_entry_acceptable_partial_credit():
    result = score_entry(
        results=["acceptable.cpp"],
        expected=["expected.cpp"],
        acceptable=["acceptable.cpp"],
        k=5,
    )
    assert result["hit"] is False
    assert result["precision_at_k"] == pytest.approx(0.5 / 5)


def test_score_entry_hit_at_rank_3():
    result = score_entry(
        results=["a.cpp", "b.cpp", "llvm/target.cpp"],
        expected=["llvm/target.cpp"],
        acceptable=[],
        k=5,
    )
    assert result["hit"] is True
    assert result["reciprocal_rank"] == pytest.approx(1.0 / 3)


def test_aggregate_unit_metrics():
    task_results = [
        {"hit": True, "recall_at_k": 1.0, "reciprocal_rank": 1.0, "precision_at_k": 0.2},
        {"hit": False, "recall_at_k": 0.0, "reciprocal_rank": 0.0, "precision_at_k": 0.0},
    ]
    summary = aggregate_unit_metrics(task_results)
    assert summary["hit_rate"] == pytest.approx(0.5)
    assert summary["recall_at_k"] == pytest.approx(0.5)
    assert summary["MRR"] == pytest.approx(0.5)
    assert summary["precision_at_k"] == pytest.approx(0.1)
