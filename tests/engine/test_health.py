# tests/engine/test_health.py
"""Health check of `code-search insights` (spec 4.5): the ranges file, the
Wilson interval, the verdicts and how they are printed."""
import json
from pathlib import Path

import pytest

from engine import insights
from tests.engine.test_insights import A, many

ROOT = Path(__file__).resolve().parents[2]


def test_ranges_file_shape():
    ranges = json.loads((ROOT / "engine" / "health_ranges.json").read_text())
    assert ranges == insights.load_ranges()
    assert set(ranges) == {"release", "provisional", "source", "min_samples",
                           "measures"}
    assert isinstance(ranges["release"], str)
    assert ranges["provisional"] is True
    assert isinstance(ranges["source"], str) and ranges["source"]
    assert ranges["min_samples"] == 50
    assert set(ranges["measures"]) == {"hit_rate", "top_result_hit_rate",
                                       "miss_rate"}
    for name, r in ranges["measures"].items():
        assert set(r) == {"min", "max"}, name
        bounds = [b for b in r.values() if b is not None]
        assert bounds, name
        for b in bounds:
            assert isinstance(b, float) and 0 <= b <= 1, name


@pytest.mark.parametrize("k,n,low,high", [
    # reference values: Wilson score interval, z = 1.96
    (50, 100, 0.4038, 0.5962),
    (0, 50, 0.0, 0.0713),
    (50, 50, 0.9287, 1.0),
    (15, 60, 0.1578, 0.3723),
    (1, 10, 0.0179, 0.4042),
])
def test_wilson_against_known_values(k, n, low, high):
    got = insights.wilson(k, n)
    assert got[0] == pytest.approx(low, abs=5e-4)
    assert got[1] == pytest.approx(high, abs=5e-4)


PROVISIONAL = ("Health check (expected ranges are provisional: they come "
               "from a small\n  benchmark, not from real use)")


def ranges(lo=0.40, hi=None, min_samples=50, provisional=False):
    return {"provisional": provisional, "min_samples": min_samples,
            "measures": {
        "hit_rate": {"min": lo, "max": hi},
        "top_result_hit_rate": {"min": 0.15, "max": None},
        "miss_rate": {"min": None, "max": 0.40}}}


def searches(n, hits, misses=0):
    """n scored searches: `hits` hits at rank 1, `misses` misses, the rest
    unopened."""
    def one_ep(log, at, i):
        log.search(at + 10, "some words here", A)
        if i < hits:
            log.read(at + 12, "a.py")
        elif i < hits + misses:
            log.edit(at + 500, "elsewhere.py")
    return many(n, one_ep).events


def measure(report, name):
    return next(m for m in report["health"]["measures"] if m["name"] == name)


def test_verdict_ok():
    rep = insights.build_report(searches(100, 58, 31), ranges())
    hit = measure(rep, "hit_rate")
    assert (hit["value"], hit["n"], hit["verdict"]) == (0.58, 100, "ok")
    assert (hit["min"], hit["max"]) == (0.4, None)
    assert hit["low"] == pytest.approx(0.4821, abs=5e-4)
    assert hit["high"] == pytest.approx(0.6720, abs=5e-4)
    assert measure(rep, "miss_rate")["verdict"] == "ok"
    assert measure(rep, "top_result_hit_rate")["verdict"] == "ok"
    assert (rep["health"]["in_range"], rep["health"]["judged"]) == (3, 3)
    text = insights.render_text(rep)
    assert "Health check\n" in text and "provisional" not in text
    assert "Working as expected: 3 of 3 measures in range" in text
    assert "  hit rate               58%   expected at least 40%   ok" in text
    assert "  miss rate              31%   expected at most 40%    ok" in text


def test_verdict_borderline_when_the_interval_still_reaches_the_bound():
    # 35 of 100: below 40%, but the interval (26.4%, 44.7%) contains it
    rep = insights.build_report(searches(100, 35), ranges())
    hit = measure(rep, "hit_rate")
    assert hit["verdict"] == "borderline"
    assert hit["low"] < 0.40 < hit["high"]
    # borderline stays visible and is not counted as in range
    assert (rep["health"]["in_range"], rep["health"]["judged"]) == (2, 3)
    assert "expected at least 40%   borderline" in insights.render_text(rep)


def test_verdict_out_of_range_low():
    # 20 of 100: the whole interval (13.3%, 28.9%) is under 40%
    rep = insights.build_report(searches(100, 20), ranges())
    hit = measure(rep, "hit_rate")
    assert hit["verdict"] == "OUT OF RANGE (low)" and hit["high"] < 0.40
    assert (rep["health"]["in_range"], rep["health"]["judged"]) == (2, 3)
    text = insights.render_text(rep)
    assert "Working as expected: 2 of 3 measures in range" in text
    assert "  hit rate               20%   expected at least 40%   " \
           "OUT OF RANGE (low)" in text


def test_verdict_out_of_range_high_and_borderline_for_a_maximum():
    rep = insights.build_report(searches(100, 20, 60), ranges())
    miss = measure(rep, "miss_rate")
    assert miss["verdict"] == "OUT OF RANGE (high)" and miss["low"] > 0.40
    assert "expected at most 40%    OUT OF RANGE (high)" \
        in insights.render_text(rep)
    rep = insights.build_report(searches(100, 20, 45), ranges())
    assert measure(rep, "miss_rate")["verdict"] == "borderline"


def test_verdict_with_both_bounds():
    rep = insights.build_report(searches(100, 90), ranges(0.40, 0.70))
    hit = measure(rep, "hit_rate")
    assert hit["verdict"] == "OUT OF RANGE (high)"
    assert "expected 40% to 70%" in insights.render_text(rep)


def test_not_enough_data_below_min_samples():
    rep = insights.build_report(searches(49, 49), ranges())
    for name in ("hit_rate", "top_result_hit_rate", "miss_rate"):
        m = measure(rep, name)
        assert m["verdict"] == "not enough data" and m["n"] == 49
        assert m["value"] is None and m["low"] is None and m["high"] is None
    assert (rep["health"]["in_range"], rep["health"]["judged"]) == (0, 0)
    text = insights.render_text(rep)
    assert "Not enough data yet: 49 scored searches, 50 needed" in text
    assert "  hit rate                     not enough data (49 of 50)" in text
    assert "Working as expected" not in text
    assert "OUT OF RANGE" not in text
    # one more search and every measure is judged
    rep = insights.build_report(searches(50, 50), ranges())
    assert rep["health"]["judged"] == 3
    assert measure(rep, "miss_rate")["value"] == 0.0


def test_shipped_ranges_judge_at_fifty_searches():
    assert insights.build_report(
        searches(49, 49), insights.load_ranges())["health"]["judged"] == 0
    assert insights.build_report(
        searches(50, 50), insights.load_ranges())["health"]["judged"] == 3


def test_skip_rate_is_printed_with_no_verdict():
    def one_ep(log, at, i):
        if i < 35:
            log.read(at + 5, "a.py")
        else:
            log.search(at + 10, "some words here", A)
            log.read(at + 12, "a.py")
    rep = insights.build_report(many(100, one_ep).events, ranges())
    skip = rep["health"]["measures"][3]
    assert skip == {"name": "skip_rate", "value": 0.35, "n": 100,
                    "low": None, "high": None, "min": None, "max": None,
                    "verdict": "no_verdict", "concentrates": []}
    # it is the fourth entry and is never counted
    assert rep["health"]["judged"] == 3 and rep["health"]["in_range"] == 3
    assert "  skip rate              35%   no expected range yet" \
        in insights.render_text(rep)


def test_provisional_note_and_bias_sentence_are_always_printed():
    for events in ([], searches(3, 1), searches(100, 58, 31)):
        text = insights.render_text(insights.build_report(
            events, ranges(provisional=True)))
        assert PROVISIONAL in text
        assert ("Note: hit rate counts opening a returned file, even a "
                "wrong one. Misses and unopened\n  results include answers "
                "read straight from the search output.") in text
    text = insights.render_text(insights.build_report([], ranges()))
    assert "provisional" not in text and "Health check\n" in text


def test_a_provisional_range_never_says_out_of_range():
    """The shipped ranges are seeded from a 16-prompt benchmark: until they
    come from real use, a value outside one gets a verdict of its own."""
    for events in (searches(100, 20), searches(100, 20, 60)):
        final = insights.build_report(events, ranges())
        prov = insights.build_report(events, ranges(provisional=True))
        assert any(m["verdict"].startswith("OUT OF RANGE")
                   for m in final["health"]["measures"])
        for a, b in zip(final["health"]["measures"],
                        prov["health"]["measures"]):
            assert b["verdict"] == (
                "outside_provisional" if a["verdict"].startswith(
                    "OUT OF RANGE") else a["verdict"])
        text = insights.render_text(prov)
        assert "OUT OF RANGE" not in text and PROVISIONAL in text
        assert "Working as expected" not in text
        assert "outside provisional range" in text
        assert "outside_provisional" not in text
    # and the shipped file is provisional
    rep = insights.build_report(searches(100, 20, 60), insights.load_ranges())
    assert "OUT OF RANGE" not in insights.render_text(rep)
    assert [m["verdict"] for m in rep["health"]["measures"][:3]] == [
        "outside_provisional", "ok", "outside_provisional"]
    assert rep["health"]["in_range"] == 1
    assert "Provisional ranges: 1 of 3 measures inside" in \
        insights.render_text(rep)


def test_seeding_source_says_what_was_scored():
    source = insights.load_ranges()["source"]
    assert "returned chunks only" in source and "placeholder" in source
    assert "13 of 16" in source and "5 of 16" in source
    assert "59b8ade" in source and "bf18f73" not in source


BAD_RANGES = [
    {},
    [],
    {"provisional": True, "min_samples": 50},
    {"provisional": True, "min_samples": 50, "measures": {}},
    {"provisional": True, "min_samples": 50, "measures": []},
    dict(ranges(), provisional="yes"),
    dict(ranges(), min_samples=-5),
    dict(ranges(), min_samples=0),
    dict(ranges(), min_samples=1.5),
    dict(ranges(), min_samples=True),
    dict(ranges(), min_samples="50"),
    ranges(lo=None),                    # no bound at all
    ranges(lo="x", hi=7),
    ranges(lo="0.4"),
    ranges(lo=True),
    ranges(lo=1.5),
    ranges(lo=-0.1),
    ranges(lo=0.4, hi=7),
    ranges(lo=0.7, hi=0.4),             # min above max
    ranges(lo=float("nan")),
    {"provisional": True, "min_samples": 50, "measures": {
        "hit_rate": {"min": 0.4, "max": None},
        "top_result_hit_rate": {"min": 0.15, "max": None}}},   # one missing
    {"provisional": True, "min_samples": 50, "measures": {
        "hit_rate": 0.4, "top_result_hit_rate": {"min": 0.15},
        "miss_rate": {"max": 0.4}}},
]


@pytest.mark.parametrize("bad", BAD_RANGES, ids=range(len(BAD_RANGES)))
def test_load_ranges_refuses_a_file_it_cannot_judge_with(tmp_path, bad):
    path = tmp_path / "ranges.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        insights.load_ranges(path)
    path.write_text(json.dumps(ranges()))
    assert insights.load_ranges(path) == ranges()


@pytest.mark.parametrize("bad", [
    {"measures": {}}, {"measures": {"hit_rate": {"min": "x", "max": 7}}},
    {"min_samples": -5, "measures": []}, {}])
def test_a_measure_with_no_bound_is_never_ok(bad):
    """build_report itself, handed ranges that load_ranges would refuse:
    no bound means no verdict, and nothing is counted as in range."""
    rep = insights.build_report(searches(60, 60), bad)
    assert (rep["health"]["in_range"], rep["health"]["judged"]) == (0, 0)
    assert rep["health"]["min_samples"] == 50
    for m in rep["health"]["measures"]:
        assert m["verdict"] == "no_verdict"
    text = insights.render_text(rep)
    assert "Working as expected" not in text and "  ok\n" not in text
    assert "  hit rate              100%   no expected range yet" in text


def test_unclear_episodes_are_never_failures():
    """The plan's hard constraint: ambiguous episodes are unclear. They are
    not retrieval failures and do not move any judged measure."""
    def one_ep(log, at, i):
        log.search(at + 10, "some words here", A)
        if i < 60:
            log.read(at + 12, "a.py")
    rep = insights.build_report(many(100, one_ep).events, ranges())
    assert rep["counts"]["labels"]["unclear"] == 40
    assert rep["counts"]["labels"]["retrieval_failure"] == 0
    assert measure(rep, "miss_rate")["value"] == 0.0
    assert "Unclear episodes: 40. Review locally with: code-search " \
           "insights --episodes" in insights.render_text(rep)

# ---- second review round ------------------------------------------------------
def test_all_misses_with_provisional_ranges_is_not_working_as_expected():
    """60 scored searches, every one a miss: no measure is counted as in
    range and the summary is the provisional sentence."""
    rep = insights.build_report(searches(60, 0, 60), ranges(provisional=True))
    health = rep["health"]
    assert (health["in_range"], health["judged"]) == (0, 3)
    assert [m["verdict"] for m in health["measures"][:3]] == [
        "outside_provisional"] * 3
    text = insights.render_text(rep)
    assert "Provisional ranges: 0 of 3 measures inside" in text
    assert "Working as expected" not in text and "borderline" not in text
    assert text.count("outside provisional range") == 3
    assert "OUT OF RANGE" not in text
    # the shipped file gives the same
    text = insights.render_text(insights.build_report(
        searches(60, 0, 60), insights.load_ranges()))
    assert "Provisional ranges: 0 of 3 measures inside" in text
    assert "Working as expected" not in text


def test_provisional_summary_when_every_measure_is_inside():
    rep = insights.build_report(searches(60, 60), ranges(provisional=True))
    text = insights.render_text(rep)
    assert "Provisional ranges: 3 of 3 measures inside" in text
    assert "Working as expected" not in text


def test_borderline_is_not_counted_as_in_range():
    """Binding ranges: 36 of 100 hits against a minimum of 40% is
    borderline. It stays visible and is not counted."""
    rep = insights.build_report(searches(100, 36), ranges())
    assert measure(rep, "hit_rate")["verdict"] == "borderline"
    ok = sum(m["verdict"] == "ok" for m in rep["health"]["measures"])
    assert rep["health"]["in_range"] == ok < rep["health"]["judged"]
    assert "outside_provisional" in insights.VERDICTS
