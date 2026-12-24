import sqlite3
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from shiguang_engine.contracts import Observation
from shiguang_engine.storage import Storage
from shiguang_engine.storage.media import safe_path


def test_search_and_timeline(tmp_path):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    first = Observation(1, "session", "display", "one.png", 1, 5, 2, 2,
                        app_name="Editor", window_title="Project", text='中文检索 Alpha %_\\ abc"def')
    store.add_observation(first)
    store.add_observation(replace(first, id=2, image="two.png", start_ms=5, end_ms=7, text="Alpha"))
    store.add_observation(replace(first, id=3, image="three.png", start_ms=8, end_ms=8,
                                  app_name="Other", text="A234"))
    for query in ["中文检", "中文", "中", "%", "_", "\\", "%_", 'abc"def']:
        assert [hit.frame.id for hit in store.search_observations(query).items] == [1]
    assert store.search_observations("ALPHA", literal=True, start_ms=5).items[0].frame.id == 2
    assert store.search_observations("alpha", end_ms=5, app_name="Other").items == []
    assert store.search_observations("editor").items[0].source == "app"
    assert store.search_observations("alpha", date="1970-01-01").items
    page = store.frames(limit=1)
    assert page.items[0].id == 1
    assert store.frames(cursor=page.next_cursor).items[0].id == 2
    with pytest.raises(ValueError):
        store.frames(app_name="Other", cursor=page.next_cursor)
    assert store.get_observation(1) == first
    assert [item.id for item in store.observation_context(2, neighbors=1)] == [1, 2, 3]
    segments = store.timeline(date="1970-01-01", timezone="UTC", limit=1)
    assert (segments.items[0].start_ms, segments.items[0].end_ms) == (1, 7)
    assert store.timeline(date="1970-01-01", timezone="UTC", cursor=segments.next_cursor).items[0].app_name == "Other"
    with store.write() as connection:
        connection.execute("UPDATE observations SET text = 'replaced' WHERE id = 1")
        connection.execute("DELETE FROM observations WHERE id = 2")
    assert store.search_observations("alpha").items == []
    assert store.search_observations("replaced").items[0].frame.id == 1
    assert store.check_fts_integrity()
    store.rebuild_fts()
    assert store.check_fts_integrity()


@pytest.mark.parametrize("change", [
    {"session": "orphan"}, {"width": 0}, {"width": "invalid"}, {"height": -1}, {"end_ms": -1},
    {"trigger_kind": "unknown"}, {"ocr_decision": "later"}, {"display": None},
])
def test_constraints(tmp_path, change):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    observation = Observation(1, "session", "display", "one.png", 0, 1, 2, 2)
    with pytest.raises(sqlite3.IntegrityError):
        store.add_observation(replace(observation, **change))
    with store.write() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] >= 1000


def test_serial_writes(tmp_path):
    store = Storage(tmp_path)
    other = Storage(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        identifiers = list(pool.map(
            lambda index: (store if index % 2 else other).add_event(index, "test", "{}"), range(50)
        ))
    assert sorted(identifiers) == list(range(1, 51))


def test_timeline_cursor_survives_insert_before_page_boundary(tmp_path):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    for at_ms in (10, 20, 30):
        store.add_observation(Observation(at_ms, "session", "display", f"{at_ms}.png", at_ms, at_ms + 1, 2, 2))
    first = store.timeline(start_ms=0, end_ms=40, limit=2)
    store.add_observation(Observation(15, "session", "display", "15.png", 15, 16, 2, 2))
    second = store.timeline(start_ms=0, end_ms=40, cursor=first.next_cursor)
    assert [segment.start_ms for segment in second.items] == [30]


def test_media(tmp_path, monkeypatch):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    image = Image.new("RGBA", (40, 20), "red")
    legacy = tmp_path / "legacy.png"
    image.save(legacy)
    identifier = store.record_frame(image, session="session", display="display", start_ms=0)
    relative = store.get_observation(identifier).image
    assert relative.startswith("frames/1970/01/01/") and relative.endswith(".sgimg")
    encrypted = (tmp_path / relative).read_bytes()
    assert encrypted.startswith(b"SGIMG1") and not encrypted.startswith(b"\xff\xd8\xff")
    assert all(
        not path.read_bytes().startswith(b"\xff\xd8\xff")
        for path in tmp_path.rglob("*") if path.is_file()
    )
    mime, body = store.media.original(relative)
    assert mime == "image/jpeg"
    with Image.open(BytesIO(body)) as frame:
        assert (frame.format, frame.size) == ("JPEG", (40, 20))
    for source in [relative, legacy.name]:
        mime, thumb = store.media.thumbnail(source, (10, 10))
        assert mime == "image/jpeg"
        with Image.open(BytesIO(thumb)) as thumbnail:
            assert thumbnail.size == (10, 5)
        assert ("image/jpeg", thumb) == store.media.thumbnail(source, (10, 10))
    assert store.media.original(legacy.name) == ("image/png", legacy.read_bytes())
    assert store.media.clear_thumbnails() == 0
    assert legacy.is_file()
    with pytest.raises(sqlite3.IntegrityError):
        store.record_frame(image, session="unknown", display="display", start_ms=0)
    assert len(store.orphan_frames()) == 1

    def fail_replace(*args):
        raise OSError("injected atomic publish failure")

    monkeypatch.setattr("shiguang_engine.storage.media.os.replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        store.record_frame(image, session="session", display="display", start_ms=0)
    assert len(store.orphan_frames()) == 1
    assert list(tmp_path.rglob("*.tmp")) == []


@pytest.mark.parametrize("relative", ["/absolute", "C:relative", "C:\\absolute", "../outside", "a\\..\\b",
                                     "\\\\server\\share", "file.jpg:stream", "NUL"])
def test_unsafe_paths(tmp_path, relative):
    with pytest.raises(ValueError):
        safe_path(tmp_path, relative)


def test_redirected_media(tmp_path):
    import os
    import subprocess

    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    redirect = root / "redirect"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(redirect), str(outside)],
                       check=True, capture_output=True)
    else:
        redirect.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        safe_path(root, str(Path("redirect") / "frame.png"))


def test_legacy_timeline_report_cache_invalidates_by_mtime_and_size(tmp_path):
    store = Storage(tmp_path)
    report = tmp_path / "migration-v1.json"
    report.write_text(json.dumps({
        "timeline_bounds": [0, 100],
        "timeline_evidence": [{
            "id": "legacy:0", "start_ms": 10, "end_ms": 20, "app_name": "One",
            "window_title": "Title", "state": "foreground",
        }],
        "legacy_frame_ids": [9],
    }), encoding="utf-8")
    first, frames = store.legacy_timeline(0, 100)
    assert any(item.app_name == "One" for item in first) and frames == {9}
    report.write_text(json.dumps({
        "timeline_bounds": [0, 100],
        "timeline_evidence": [{
            "id": "legacy:0", "start_ms": 10, "end_ms": 20, "app_name": "Two",
            "window_title": "Title", "state": "foreground",
        }],
        "legacy_frame_ids": [10],
    }), encoding="utf-8")
    second, frames = store.legacy_timeline(0, 100)
    assert any(item.app_name == "Two" for item in second) and frames == {10}
    report.unlink()
    assert store.legacy_timeline(0, 100) == ([], set())


def test_timeline_day_projects_lightweight_columns_and_merges_legacy(tmp_path, monkeypatch):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    first = Observation(1, "session", "display", "one.png", 10, 20, 2, 2,
                        app_name="Editor", window_title="Project", text="x" * 5000,
                        ui_text="y" * 5000, result='{"lines": []}')
    store.add_observation(first)
    store.add_observation(replace(first, id=2, image="two.png", start_ms=25, end_ms=35,
                                  app_name="Editor", window_title="Project"))
    store.add_observation(replace(first, id=3, image="three.png", start_ms=40, end_ms=50,
                                  app_name="Browser", window_title="Docs"))
    (tmp_path / "migration-v1.json").write_text(json.dumps({
        "timeline_bounds": [0, 60],
        "timeline_evidence": [{
            "id": "legacy:0", "start_ms": 0, "end_ms": 8, "app_name": "Legacy",
            "window_title": "Old", "state": "foreground",
        }],
        "legacy_frame_ids": [2],
    }), encoding="utf-8")
    statements = []
    original_connect = store._connect
    from contextlib import closing

    def traced_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store, "_connect", traced_connect)
    segments, frames = store.timeline_day(start_ms=0, end_ms=60)
    selects = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1
    assert "observations.text" not in selects[0] and "observations.ui_text" not in selects[0]
    assert "observations.result" not in selects[0]
    assert [frame.id for frame in frames] == [1, 2, 3]
    assert [(item.app_name, item.start_ms, item.end_ms) for item in segments] == [
        ("Legacy", 0, 8), (None, 8, 60), ("Editor", 10, 20), ("Browser", 40, 50),
    ]


def test_timeline_day_empty_and_large_synthetic_projection(tmp_path, monkeypatch):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    assert store.timeline_day(start_ms=0, end_ms=10) == ([], [])
    with store.write() as connection:
        rows = [
            (index, "session", "display", f"frame-{index}.png", index * 1000, index * 1000 + 900,
             1920, 1080, "done", 0, "O" * 4096, '{"lines": []}', "", None,
             "Editor", "Synthetic", "U" * 4096, "timer", "run")
            for index in range(1, 3001)
        ]
        connection.executemany("""
            INSERT INTO observations(
                id, session, display, image, start_ms, end_ms, width, height, status, attempts,
                text, result, error, elapsed_ms, app_name, window_title, ui_text, trigger_kind, ocr_decision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
    started = time.perf_counter()
    segments, frames = store.timeline_day(start_ms=0, end_ms=3_001_000)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert len(frames) == 3000
    assert len(segments) == 3000 and segments[0].end_ms == 1900
    assert elapsed_ms < 500


def test_frame_and_timeline_day_include_display(tmp_path):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    store.record_frame(
        Image.new("RGB", (20, 15)), session="session", display="\\\\.\\DISPLAY2",
        start_ms=10, end_ms=20, app_name="Editor", window_title="Project",
    )
    frame = store.frames(start_ms=0, end_ms=100).items[0]
    assert frame.display == "\\\\.\\DISPLAY2"
    _, frames = store.timeline_day(start_ms=0, end_ms=100)
    assert frames[0].display == "\\\\.\\DISPLAY2"


def test_list_queries_project_only_needed_columns(tmp_path, monkeypatch):
    store = Storage(tmp_path)
    store.add_session("session", 0, "{}", 1)
    for index in range(3):
        store.add_observation(Observation(
            index + 1, "session", "display", f"{index}.png", index * 10, index * 10 + 5, 2, 2,
            app_name="Editor", window_title="Title", text="large", ui_text="large",
        ))
    statements = []
    original_connect = store._connect

    def traced_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store, "_connect", traced_connect)
    store.frames(start_ms=0, end_ms=100)
    frame_sql = [item for item in statements if "FROM observations" in item][-1]
    assert "observations.*" not in frame_sql and "observations.text" not in frame_sql
    statements.clear()
    store.timeline(start_ms=0, end_ms=100)
    timeline_sql = [item for item in statements if "FROM observations" in item][-1]
    assert "observations.*" not in timeline_sql and "observations.ui_text" not in timeline_sql
    assert "observations.width" not in timeline_sql
