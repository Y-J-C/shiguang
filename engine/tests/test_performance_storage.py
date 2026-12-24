import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from PIL import Image

from shiguang_engine.storage import Storage


def test_connections_are_reused_and_apply_performance_pragmas(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", 0, "test", 1)
    store.record_frame(
        Image.new("RGB", (8, 8), "blue"), session="synthetic", display="display",
        start_ms=1, ui_text="before", text="before",
    )

    with closing(store._connect(read=True)) as first:
        read_handle = first._connection
        assert first.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert first.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert first.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert first.execute("PRAGMA cache_size").fetchone()[0] == -32768
        assert first.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert first.execute("PRAGMA mmap_size").fetchone()[0] >= 0
        assert first.execute("PRAGMA query_only").fetchone()[0] == 1
    with closing(store._connect(read=True)) as second:
        assert second._connection is read_handle

    with closing(store._connect()) as first_write:
        write_handle = first_write._connection
        assert first_write.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert first_write.execute("PRAGMA cache_size").fetchone()[0] == -32768
        assert first_write.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert first_write.execute("PRAGMA query_only").fetchone()[0] == 0
    with closing(store._connect()) as second_write:
        assert second_write._connection is write_handle

    with closing(sqlite3.connect(store.path)) as connection:
        names = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='index'"
            )
        }
    assert {
        "events_kind_at", "events_at", "observations_session_display_start",
    } <= names
    store.close()


def test_maintenance_and_close_release_pooled_handles_for_windows_replacement(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", 0, "test", 1)
    with closing(store._connect(read=True)) as connection:
        old_read = connection._connection
        connection.execute("SELECT 1").fetchone()
    with closing(store._connect()) as connection:
        old_write = connection._connection
        connection.execute("SELECT 1").fetchone()

    store.rebuild_empty()

    with pytest.raises(sqlite3.ProgrammingError):
        old_read.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        old_write.execute("SELECT 1")
    with closing(store._connect(read=True)) as connection:
        assert connection._connection is not old_read
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6

    with closing(store._connect(read=True)) as connection:
        current = connection._connection
    store.close()
    with pytest.raises(sqlite3.ProgrammingError):
        current.execute("SELECT 1")
    with closing(store._connect(read=True)) as reopened:
        assert reopened.execute("SELECT 1").fetchone()[0] == 1


def test_concurrent_reads_writes_and_maintenance_complete_without_deadlock(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", 0, "test", 1)
    store.record_frame(
        Image.new("RGB", (8, 8), "blue"), session="synthetic", display="display",
        start_ms=1, end_ms=2, status="done",
    )

    def reader():
        observations = []
        for _ in range(30):
            observation = store.get_observation(1)
            assert observation is not None
            observations.append(observation.id)
        return observations

    def writer(offset):
        for index in range(20):
            store.add_event(offset + index, "frame_backend", "{}")
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        readers = [pool.submit(reader) for _ in range(2)]
        writers = [pool.submit(writer, 1000 * index) for index in range(2)]
        for _ in range(4):
            result = store.compact_storage(telemetry_before_ms=0)
            assert result["vacuumed"] is False
        assert all(future.result(timeout=15) for future in writers)
        assert all(len(future.result(timeout=15)) == 30 for future in readers)

    store.close()


def test_v5_database_upgrades_indexes_and_only_rewrites_fts_for_changed_text(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", 0, "test", 1)
    identifier = store.record_frame(
        Image.new("RGB", (8, 8), "blue"), session="synthetic", display="display",
        start_ms=1, end_ms=2, ui_text="unchanged", text="unchanged",
    )
    store.close()

    with sqlite3.connect(store.path) as connection:
        for index in ("events_kind_at", "events_at", "observations_session_display_start"):
            connection.execute(f"DROP INDEX IF EXISTS {index}")
        connection.execute("DROP TRIGGER IF EXISTS observations_update")
        connection.execute("""
            CREATE TRIGGER observations_update AFTER UPDATE ON observations BEGIN
                INSERT INTO observations_fts(observations_fts, rowid, app_name, window_title, ui_text, text)
                VALUES ('delete', old.id, old.app_name, old.window_title, old.ui_text, old.text);
                INSERT INTO observations_fts(rowid, app_name, window_title, ui_text, text)
                VALUES (new.id, new.app_name, new.window_title, new.ui_text, new.text);
            END
        """)
        connection.execute("PRAGMA user_version=5")

    upgraded = Storage(tmp_path)
    with sqlite3.connect(upgraded.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        indexes = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='index'"
            )
        }
        assert {
            "events_kind_at", "events_at", "observations_session_display_start",
        } <= indexes
        trigger = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' AND name='observations_update'"
        ).fetchone()[0]
        assert "AFTER UPDATE OF app_name, window_title, ui_text, text" in trigger
        assert "WHEN old.app_name IS NOT new.app_name" in trigger

        trace = []
        connection.set_trace_callback(trace.append)
        connection.execute(
            """UPDATE observations
               SET end_ms=end_ms+1, status='done', attempts=1,
                   media_state='not_saved', policy_revision=1
               WHERE id=?""",
            (identifier,),
        )
        connection.commit()
        assert not any(
            any(name in statement for name in (
                "observations_fts_data", "observations_fts_docsize", "observations_fts_idx",
            )) for statement in trace
        ), trace

        trace.clear()
        connection.execute("UPDATE observations SET ui_text='unchanged' WHERE id=?", (identifier,))
        connection.commit()
        assert not any(
            any(name in statement for name in (
                "observations_fts_data", "observations_fts_docsize", "observations_fts_idx",
            )) for statement in trace
        ), trace

        trace.clear()
        connection.execute("UPDATE observations SET ui_text='changed' WHERE id=?", (identifier,))
        connection.commit()
        assert any(
            any(name in statement for name in (
                "observations_fts_data", "observations_fts_docsize", "observations_fts_idx",
            )) for statement in trace
        ), trace
        assert connection.execute(
            "SELECT count(*) FROM observations_fts WHERE observations_fts MATCH 'changed'"
        ).fetchone()[0] == 1

    assert upgraded.check_fts_integrity()
    upgraded.close()


def test_compact_storage_prunes_old_telemetry_and_keeps_lifecycle_events(tmp_path):
    store = Storage(tmp_path)
    store.add_event(100, "frame_backend", "{}")
    store.add_event(200, "ocr_backend", "{}")
    store.add_event(300, "capture_started", "{}")
    store.add_event(900, "frame_backend", "{}")

    result = store.compact_storage(telemetry_before_ms=500, vacuum=True)

    assert result["events_deleted"] == 2
    assert result["fts_optimized"] is True
    assert result["vacuumed"] is True
    assert result["checkpointed"] is True
    with closing(store._connect(read=True)) as connection:
        rows = list(connection.execute("SELECT kind FROM events ORDER BY at_ms"))
    assert [row[0] for row in rows] == ["capture_started", "frame_backend"]
    with closing(store._connect(read=True)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    store.close()
