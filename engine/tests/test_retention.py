import json
import sqlite3
from http.client import HTTPConnection
from threading import Thread

from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.contracts import Observation
from shiguang_engine.mcp_config import StoragePolicy, load_service_config, update_storage_policy
from shiguang_engine.storage.database import Storage
from shiguang_engine.storage.retention import DAY_MS, RetentionManager


def _record(storage, at_ms, text):
    return storage.record_frame(
        Image.new("RGB", (12, 8), "green"), session="session", display="display",
        start_ms=at_ms, text=text, status="done",
    )


def test_retention_expires_old_originals_and_preserves_searchable_text(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    old = _record(storage, 0, "old searchable synthetic sentence")
    recent = _record(storage, 8 * DAY_MS, "recent searchable synthetic sentence")
    old_relative = storage.get_observation(old).image
    old_path = tmp_path / old_relative
    recent_relative = storage.get_observation(recent).image
    manager = RetentionManager(
        storage, policy=StoragePolicy(image_retention_days=7), clock=lambda: 10 * DAY_MS,
    )
    result = manager.run()
    assert result["expired"] == 1
    assert not old_path.exists()
    assert (tmp_path / recent_relative).exists()
    old_record = storage.get_observation(old)
    assert old_record.image is None and old_record.media_state == "expired"
    assert old_record.text == "old searchable synthetic sentence"
    assert storage.get_observation(recent).image == recent_relative
    assert [hit.frame.id for hit in storage.search_observations("old searchable").items] == [old]
    assets = {asset["relative_path"]: asset for asset in storage.media_assets()}
    assert assets[old_relative]["state"] == "expired"
    assert assets[recent_relative]["state"] == "available"
    assert any(asset["state"] == "expired" for asset in assets.values())
    assert any(asset["state"] == "available" for asset in assets.values())


def test_retention_missing_file_is_idempotent_and_keeps_text(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifier = _record(storage, 0, "missing file text remains")
    relative = storage.get_observation(identifier).image
    (tmp_path / relative).unlink()
    manager = RetentionManager(storage, policy=StoragePolicy(image_retention_days=0))
    assert manager.run()["expired"] == 1
    assert manager.run()["expired"] == 0
    record = storage.get_observation(identifier)
    assert record.image is None and record.media_state == "expired"
    assert storage.search_observations("missing file text").items[0].frame.id == identifier


def test_retention_scans_legacy_plaintext_and_removes_legacy_thumbnails(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    relative = "frames/2020/01/01/legacy.jpg"
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    Image.new("RGB", (20, 12), "purple").save(source, "JPEG")
    identifier = storage.add_observation(Observation(
        None, "session", "display", relative, 0, 1, 20, 12,
        status="done", text="legacy plaintext searchable text",
    ))
    thumbnail = tmp_path / "thumbnails" / "legacy-cache.jpg"
    thumbnail.parent.mkdir(parents=True)
    thumbnail.write_bytes(b"legacy thumbnail cache")
    manager = RetentionManager(storage, policy=StoragePolicy(image_retention_days=0))
    before = manager.stats()
    assert before["available_originals"] == 1
    assert before["originals_bytes"] == source.stat().st_size
    assert manager.run()["expired"] == 1
    assert not source.exists() and not thumbnail.exists()
    record = storage.get_observation(identifier)
    assert record.image is None and record.media_state == "expired"
    assert storage.search_observations("legacy plaintext searchable").items[0].frame.id == identifier


def test_retention_excess_cleanup_stops_at_ninety_percent_and_keeps_newest(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifiers = [_record(storage, index * 1000, f"retained text {index}") for index in range(8)]
    forty_megabytes = 40 * 1024 * 1024
    with storage.write() as connection:
        connection.execute("UPDATE media_assets SET bytes=? WHERE state='available'", (forty_megabytes,))
    manager = RetentionManager(
        storage, policy=StoragePolicy(image_retention_days=7, max_media_mb=256),
        clock=lambda: 2000,
    )
    manager.run()
    states = {}
    for identifier in identifiers:
        record = storage.get_observation(identifier)
        states[identifier] = (record.media_state, record.image is not None)
    assert [states[identifier] for identifier in identifiers[:3]] == [("expired", False)] * 3
    assert all(states[identifier] == ("available", True) for identifier in identifiers[3:])
    assert all(storage.get_observation(identifier).image is not None for identifier in identifiers[3:])
    assert storage.search_observations("retained text 0").items[0].frame.id == identifiers[0]
    assert storage.search_observations("retained text 7").items[0].frame.id == identifiers[7]


def test_retention_write_threshold_triggers_a_new_check(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifier = _record(storage, 0, "threshold text")
    relative = storage.get_observation(identifier).image
    manager = RetentionManager(
        storage, policy=StoragePolicy(image_retention_days=0), write_check_count=2,
    )
    manager.note_media_written(relative, 1)
    assert (tmp_path / relative).exists()
    manager.note_media_written(relative, 1)
    assert not (tmp_path / relative).exists()
    assert storage.get_observation(identifier).media_state == "expired"


def test_storage_policy_defaults_and_service_config_roundtrip(tmp_path):
    config_path = tmp_path / "service-config.json"
    config_path.write_text(json.dumps({"capture": {"enabled": True}}), encoding="utf-8")
    assert load_service_config(config_path).storage is None
    updated = update_storage_policy(config_path, image_retention_days=3, max_media_mb=5120)
    assert updated == StoragePolicy(3, 5120)
    loaded = load_service_config(config_path)
    assert loaded.storage == updated
    assert loaded.capture.enabled is True


def test_media_assets_table_is_added_idempotently_to_an_existing_v3_database(tmp_path):
    storage = Storage(tmp_path)
    with sqlite3.connect(storage.path) as connection:
        connection.execute("DROP TABLE media_assets")
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
    reopened = Storage(tmp_path)
    with sqlite3.connect(reopened.path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(media_assets)")}
        assert {"observation_id", "relative_path", "created_ms", "bytes", "key_id", "state"} <= columns
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(media_assets)")}
        assert "media_assets_state_created" in indexes
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6


def test_storage_api_stats_and_policy_immediately_cleanup(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifiers = [_record(storage, index, f"api retained text {index}") for index in range(2)]
    config_path = tmp_path / "service-config.json"
    with LocalServer(storage, service_config_path=config_path) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def request(method, path, payload=None):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    headers = {"Authorization": f"Bearer {server.token}"}
                    body = None
                    if payload is not None:
                        headers["Content-Type"] = "application/json"
                        body = json.dumps(payload)
                    connection.request(method, path, body, headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            status, before = request("GET", "/v1/storage/stats")
            assert status == 200
            assert before["available_originals"] == 2 and before["expired_originals"] == 0
            assert before["originals_bytes"] > 0 and before["database_bytes"] > 0
            assert before["image_retention_days"] == 7 and before["max_media_mb"] == 10240

            status, after = request("PUT", "/v1/storage/policy", {"image_retention_days": 0})
            assert status == 200
            assert after["available_originals"] == 0 and after["expired_originals"] == 2
            assert after["originals_bytes"] == 0
            assert request("GET", "/v1/storage/policy")[1] == after
            assert load_service_config(config_path).storage.image_retention_days == 0
            for identifier in identifiers:
                record = storage.get_observation(identifier)
                assert record.image is None and record.media_state == "expired"
                assert storage.search_observations(f"api retained text {identifier - 1}").items
        finally:
            server.shutdown()
            thread.join()


def test_start_retention_runs_initial_cleanup_asynchronously_without_blocking_startup(tmp_path):
    from threading import Event
    from time import monotonic

    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    entered = Event()
    release = Event()
    completed = Event()

    class SlowRetention(RetentionManager):
        def run(self, *, now_ms=None):
            entered.set()
            assert release.wait(timeout=5)
            result = super().run(now_ms=now_ms)
            completed.set()
            return result

    retention = SlowRetention(storage, interval=3600)
    with LocalServer(storage, retention_manager=retention) as server:
        started = monotonic()
        server.start_retention()
        elapsed = monotonic() - started
        assert elapsed < 1.0
        assert entered.wait(timeout=2)
        release.set()
        assert completed.wait(timeout=5)


def test_record_frame_releases_writer_lock_before_media_write_hook(tmp_path):
    from threading import Event

    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    acquired = Event()

    def hook(_relative, _size):
        def probe():
            with storage._writer:
                acquired.set()

        thread = Thread(target=probe)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()

    storage.media_write_hook = hook
    _record(storage, 1000, "lock order invariant")
    assert acquired.is_set()


def test_record_frame_and_background_retention_do_not_deadlock_or_block_capture(tmp_path):
    from threading import Event

    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    _record(storage, 0, "legacy frame")

    holding_retention_lock = Event()
    release_retention = Event()
    second_pass_done = Event()
    passes = 0

    class BlockingFirstPassRetention(RetentionManager):
        def run(self, *, now_ms=None):
            nonlocal passes
            with self._lock:
                passes += 1
                if passes == 1:
                    holding_retention_lock.set()
                    assert release_retention.wait(timeout=5)
                result = super().run(now_ms=now_ms)
                if passes >= 2:
                    second_pass_done.set()
                return result

    retention = BlockingFirstPassRetention(
        storage,
        policy=StoragePolicy(image_retention_days=7),
        clock=lambda: 10 * DAY_MS,
        interval=3600,
        write_check_count=2,
    )
    storage.media_write_hook = retention.note_media_written
    retention.start_background(run_immediately=True)
    try:
        assert holding_retention_lock.wait(timeout=2)
        recorded = []

        def capture_two_frames():
            recorded.append(_record(storage, 9 * DAY_MS, "first live frame"))
            recorded.append(_record(storage, 9 * DAY_MS + 1000, "second live frame"))

        writer = Thread(target=capture_two_frames)
        writer.start()
        writer.join(timeout=2)
        assert not writer.is_alive()
        assert len(recorded) == 2

        release_retention.set()
        assert second_pass_done.wait(timeout=5)
        assert storage.get_observation(recorded[0]).media_state == "available"
        assert storage.get_observation(recorded[1]).media_state == "available"
    finally:
        release_retention.set()
        retention.stop_background()


def test_stats_returns_immediately_from_sql_summary_without_blocking_on_background_retention(tmp_path, monkeypatch):
    from threading import Event
    from time import monotonic

    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    _record(storage, 1000, "first frame")
    _record(storage, 2000, "second frame")

    holding_lock = Event()
    release_lock = Event()

    class SlowCleanupRetention(RetentionManager):
        def run(self, *, now_ms=None):
            with self._lock:
                holding_lock.set()
                assert release_lock.wait(timeout=5)
                return {"expired": 0, "bytes_freed": 0, "expired_audit": 0}

    retention = SlowCleanupRetention(storage, interval=3600)
    retention.start_background(run_immediately=True)
    try:
        assert holding_lock.wait(timeout=2)
        monkeypatch.setattr(
            "shiguang_engine.storage.retention.safe_path",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("stats() must not stat files")),
        )
        started = monotonic()
        stats = retention.stats()
        elapsed = monotonic() - started
        assert elapsed < 0.5
        assert stats["available_originals"] == 2
        assert stats["expired_originals"] == 0
        assert stats["originals_bytes"] > 0
        assert stats["database_bytes"] > 0
    finally:
        release_lock.set()
        retention.stop_background()


def test_scan_legacy_skips_already_tracked_assets(tmp_path, monkeypatch):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    _record(storage, 1000, "already tracked")

    retention = RetentionManager(storage)
    assert retention.scan_legacy(force=True) == 0

    called = []
    monkeypatch.setattr(
        RetentionManager, "_key_id_from_path",
        staticmethod(lambda path: called.append(path) or None),
    )
    assert retention.scan_legacy(force=True) == 0
    assert called == []
