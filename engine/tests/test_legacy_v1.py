import hashlib
import sqlite3

import pytest
from PIL import Image

from shiguang_engine.storage import LegacyV1, Storage, migrate_v1
from shiguang_engine.storage.legacy_v1 import JSONL_NAMES


@pytest.fixture
def legacy(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    connection = sqlite3.connect(root / "context.sqlite3")
    connection.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA wal_autocheckpoint=0;
        CREATE TABLE sessions(id TEXT PRIMARY KEY, at_ms INTEGER, source TEXT, fps INTEGER);
        CREATE TABLE events(id INTEGER PRIMARY KEY, at_ms INTEGER, kind TEXT, detail TEXT);
        CREATE TABLE observations(
            id INTEGER PRIMARY KEY, session TEXT NOT NULL, display TEXT NOT NULL, image TEXT NOT NULL UNIQUE,
            start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
            status TEXT NOT NULL, attempts INTEGER NOT NULL, text TEXT NOT NULL, result TEXT NOT NULL,
            error TEXT NOT NULL, elapsed_ms REAL
        );
        PRAGMA user_version=1;
        INSERT INTO sessions VALUES ('session', 1, '{"screen": 0}', 2);
        INSERT INTO events VALUES (11, 3, 'foreground', ' { "window": "Editor" } ');
        INSERT INTO observations VALUES
            (21, 'session', 'display', 'day/images/session/image.png', 1, 2, 4, 4,
             'done', 1, '迁移测试 text', ' {"lines": []} ', '', 1.5),
            (22, 'missing', 'display', 'day/images/missing.png', 3, 2, 4, 4,
             'failed', 3, '', ' {} ', 'OCR failed', NULL);
    """)
    evidence = root / "day" / "images" / "session"
    evidence.mkdir(parents=True)
    Image.new("RGB", (4, 4)).save(evidence / "image.png")
    for name in JSONL_NAMES:
        (evidence / name).write_bytes(b'{"session":"session","at_ms":1}\r\n')
    try:
        yield root, connection
    finally:
        connection.close()


def _hashes(root):
    return {
        item.relative_to(root).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in root.rglob("*") if item.is_file()
    }


def test_active_wal_and_lossless_migration(legacy, tmp_path):
    root, source = legacy
    expected_rows = {
        table: source.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        for table in ("sessions", "events", "observations")
    }
    original = _hashes(root)
    assert "context.sqlite3-wal" in original and "context.sqlite3-shm" in original
    adapter = LegacyV1(root, workspace=tmp_path)
    with adapter.snapshot() as reader:
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("DELETE FROM events")
    assert adapter.get_observation(22)["error"] == "OCR failed"
    assert len(adapter.evidence_files()) == 6
    assert _hashes(root) == original
    target = tmp_path / "target"
    report = migrate_v1(root, target)
    assert report["missing_images"] == [22]
    assert report["anomalous_observations"] == [22]
    assert report["failed_observations"] == [22]
    assert report["orphan_observations"] == [[22, "missing"]]
    assert report["files"] == {path: digest for path, digest in original.items() if path.startswith("day/")}
    assert {path: digest for path, digest in _hashes(target).items() if path.startswith("day/")} == report["files"]
    store = Storage(target)
    with store.write() as destination:
        for table, old in expected_rows.items():
            new = [tuple(row) for row in destination.execute(f"SELECT * FROM {table} ORDER BY id")]
            expected = (
                [row + (None,) * 5 + ("content", "available", 0, 0) for row in old]
                if table == "observations" else old
            )
            assert new == expected
    assert store.check_fts_integrity()
    assert store.search_observations("迁移测").items[0].frame.id == 21
    frame = store.record_frame(Image.new("RGB", (3, 3)), session="session", display="display", start_ms=10)
    assert migrate_v1(root, target) == report
    assert store.get_observation(frame).start_ms == 10
    assert _hashes(root) == original


def test_failure_cleanup_and_existing_target(legacy, tmp_path, monkeypatch):
    root, _ = legacy
    original = _hashes(root)
    target = tmp_path / "target"

    def fail_validation(self):
        raise RuntimeError("injected FTS verification failure")

    with monkeypatch.context() as fault:
        fault.setattr(Storage, "check_fts_integrity", fail_validation)
        with pytest.raises(RuntimeError, match="injected"):
            migrate_v1(root, target)
    assert list(tmp_path.iterdir()) == [root]
    assert _hashes(root) == original
    target.mkdir()
    (target / "existing.txt").write_text("existing target")
    before = _hashes(target)
    with pytest.raises(FileExistsError):
        migrate_v1(root, target)
    assert _hashes(root) == original
    assert _hashes(target) == before


def test_without_wal_preserves_unsafe_reference_as_text(legacy, tmp_path):
    root, source = legacy
    with source:
        source.execute("UPDATE observations SET image = '../outside.png' WHERE id = 22")
    source.close()
    before = _hashes(root)
    assert "context.sqlite3-wal" not in before
    target = tmp_path / "target"
    assert migrate_v1(root, target)["invalid_image_paths"] == [22]
    store = Storage(target)
    assert store.get_observation(22).image == "../outside.png"
    assert store.orphan_frames() == []
    assert _hashes(root) == before


def test_legacy_timeline_projects_evidence_and_keeps_frames_separate(legacy, tmp_path):
    root, source = legacy
    with source:
        source.execute("INSERT INTO events VALUES (12, 4, 'gap', ?)", ('{"start_ms":4,"end_ms":6}',))
        source.execute("INSERT INTO events VALUES (13, 8, 'foreground', ?)",
                       ('{"start_ms":8,"end_ms":10,"app_name":"Browser"}',))
        source.execute("INSERT INTO events VALUES (14, 2, 'foreground', ?)",
                       ('{"start_ms":2,"end_ms":3,"app_name":"Editor"}',))
    evidence = root / "day" / "images" / "session"
    (evidence / "foreground-events.jsonl").write_bytes(
        b'{"start_ms":1,"end_ms":8,"app_name":"Editor","window_title":"Project"}\n'
        b'{"at_ms":10,"app_name":"unbounded point"}\n'
    )
    (evidence / "lifecycle.jsonl").write_bytes(b'{"session":"unresolved","kind":"start"}\n')
    (root / "unrelated.png").write_bytes(b"other product")
    adapter = LegacyV1(root, workspace=tmp_path)
    timeline = adapter.timeline(1, 11)
    expected = [(1, 4, "Editor"), (4, 6, None), (6, 8, "Editor"), (8, 10, "Browser"), (10, 11, None)]
    assert [(item.start_ms, item.end_ms, item.app_name) for item in timeline["segments"]] == expected
    assert [(item.start_ms, item.end_ms) for item in timeline["gaps"]] == [(4, 6), (10, 11)]
    assert [item["id"] for item in timeline["frames"]] == [21, 22]
    target = tmp_path / "nested" / "target"
    report = migrate_v1(root, target)
    assert report["evidence_sessions"]["day/images/session/foreground-events.jsonl"] == ["session"]
    assert report["evidence_sessions"]["day/images/session/lifecycle.jsonl"] == ["unresolved"]
    assert not (target / "unrelated.png").exists()
    segments = Storage(target).timeline(start_ms=1, end_ms=10).items
    assert [(item.start_ms, item.end_ms, item.app_name) for item in segments] == expected[:-1]
