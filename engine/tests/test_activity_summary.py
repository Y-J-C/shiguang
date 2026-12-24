import sqlite3

import pytest

from fixtures.activity import activity_store
from shiguang_engine.mcp.tools import HOUR_MS, Scope, Tools, _Interval, _anchor_score, _partition, iso

DATASET = "shiguang-synthetic-v1"


def summarize(store, *, text=True, end=8000, **options):
    return Tools(store).call("activity_summary", {"start": iso(0), "end": iso(end), **options},
                             Scope(DATASET, fixed=(0, end), text=text), lambda: None)


@pytest.mark.parametrize("scenario, foreground, unknown, gap", [
    ("FX-LOCAL", 5, 0, 3), ("FX-MIXED", 6, 1, 1), ("FX-DEGRADED", 1, 1, 6),
    ("FX-EDGE", 2, 1, 5), ("FX-LEGACY-ONLY", 4, 0, 4),
])
def test_synthetic_scenarios(tmp_path, scenario, foreground, unknown, gap):
    result = summarize(activity_store(tmp_path, scenario))
    coverage = result["coverage"]
    assert result["database_verified"] and result["no_data_reason"] is None
    assert "next_cursor" not in result
    assert (coverage["foreground_seconds"], coverage["unknown_seconds"], coverage["gap_seconds"]) == (
        foreground, unknown, gap,
    )
    assert coverage["window_seconds"] == coverage["covered_seconds"] + gap
    assert coverage["covered_seconds"] == foreground + unknown
    if scenario == "FX-MIXED":
        assert [segment["start"] for segment in result["segments"]] == [iso(0), iso(4000), iso(6000)]
        assert [anchor["id"] for anchor in result["anchors"]] == [2]
    if scenario == "FX-LEGACY-ONLY":
        assert result["anchors"] == []


@pytest.mark.parametrize("field, value", [
    ("max_segments", True), ("max_segments", 1.0), ("max_segments", 0), ("max_segments", 26),
    ("max_anchors", False), ("max_anchors", 2.0), ("max_anchors", 0), ("max_anchors", 21),
    ("cursor", ""),
])
def test_bounds(tmp_path, field, value):
    with pytest.raises((TypeError, ValueError)):
        summarize(activity_store(tmp_path, "FX-LOCAL"), **{field: value})


def test_excerpt_permission_and_selection(tmp_path, monkeypatch):
    store = activity_store(tmp_path, "FX-LOCAL")
    result = summarize(store, end=5000)
    assert result["coverage"]["state"] == "full"
    assert [segment["segment_id"] for segment in result["segments"]] == ["s1", "s2"]
    assert [anchor["anchor_id"] for anchor in result["anchors"]] == ["a1", "a2"]
    first, second = result["anchors"]
    assert (first["text_length"], first["text_excerpt"], first["text_truncated"]) == (321, "甲" * 320, True)
    assert (second["text_length"], second["text_excerpt"], second["text_truncated"]) == (None, None, False)
    assert summarize(store, max_segments=1)["segments"][0]["foreground_app"] == "Browser"
    assert summarize(store, max_anchors=1)["selection"]["anchors_truncated"]

    def unexpected(*args, **kwargs):
        pytest.fail("Text disabled must not fetch excerpts")

    monkeypatch.setattr(store, "observation_excerpts", unexpected)
    private = summarize(store, text=False)
    assert all(segment["title"] is None for segment in private["segments"])
    assert all(anchor["text_excerpt"] is None for anchor in private["anchors"])


def test_empty_clipped_and_unavailable(tmp_path, monkeypatch):
    store = activity_store(tmp_path, "FX-LOCAL")
    tools = Tools(store, clock=lambda: HOUR_MS + 6000)
    scope = Scope(DATASET, hours=1)
    result = tools.activity_summary(scope, lambda: None, start=iso(0), end=iso(9000))
    assert result["effective_start"] == iso(6000)
    assert result["coverage"]["state"] == "none" and result["no_data_reason"] == "no_observations"
    with pytest.raises(ValueError):
        tools.activity_summary(scope, lambda: None, start="1970-01-01T00:00:00", end=iso(9000))

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError

    monkeypatch.setattr(store, "_connect", unavailable)
    with pytest.raises(sqlite3.Error):
        summarize(store)


def test_partition_purity_clipping_merge_and_ranking():
    first = _Interval("a", 0, 3000, "Editor", "Draft")
    hidden = _Interval("b", 1000, 2000, "Browser", None)
    last = _Interval("c", 2000, 6000, "Editor", "Draft")
    first.frames = [{"id": 1, "at": iso(1000), "ocr_status": "pending"}]
    last.frames = [{"id": 3, "at": iso(3000), "ocr_status": "done"}]
    merged, = _partition([last, hidden, first], 500, 5000)
    assert (merged.identifier, merged.start, merged.end) == ("a", 500, 5000)
    assert merged.frames == first.frames + last.frames
    assert first.end == 3000 and len(first.frames) == 1
    assert _anchor_score(last.frames[0], 500, 5000) > _anchor_score(first.frames[0], 500, 5000)
