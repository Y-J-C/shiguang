import json
import sqlite3
from dataclasses import replace
from http.client import HTTPConnection
from threading import Thread

import pytest
from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.capture.foreground import Foreground
from shiguang_engine.capture.grabber import FallbackGrabber, Display
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.capture.uia import UIAEvidence
from shiguang_engine.contracts import Observation
from shiguang_engine.mcp_config import load_service_config
from shiguang_engine.privacy import AppRule, PrivacyConfig, PrivacyGuard
from shiguang_engine.privacy.personal_terms import PersonalTermStore
from shiguang_engine.storage import Storage
from shiguang_engine.storage.coverage import coverage_for_day


V2_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE sessions (
    id TEXT PRIMARY KEY NOT NULL, at_ms INTEGER NOT NULL, source TEXT NOT NULL, fps INTEGER NOT NULL
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE observations (
    id INTEGER PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    display TEXT NOT NULL, image TEXT NOT NULL UNIQUE,
    start_ms INTEGER NOT NULL CHECK (typeof(start_ms) = 'integer'),
    end_ms INTEGER NOT NULL CHECK (typeof(end_ms) = 'integer' AND end_ms >= start_ms),
    width INTEGER NOT NULL CHECK (typeof(width) = 'integer' AND width > 0),
    height INTEGER NOT NULL CHECK (typeof(height) = 'integer' AND height > 0),
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
    elapsed_ms REAL, app_name TEXT, window_title TEXT, ui_text TEXT,
    trigger_kind TEXT CHECK (trigger_kind IN ('window_change','click','input_idle','scroll_idle','idle','timer')),
    ocr_decision TEXT CHECK (ocr_decision IN ('run','skip'))
);
CREATE INDEX observations_start ON observations(start_ms, id);
CREATE INDEX observations_app_start ON observations(app_name, start_ms, id);
CREATE VIRTUAL TABLE observations_fts USING fts5(
    app_name, window_title, ui_text, text, content='observations', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER observations_insert AFTER INSERT ON observations BEGIN
    INSERT INTO observations_fts(rowid, app_name, window_title, ui_text, text)
    VALUES (new.id, new.app_name, new.window_title, new.ui_text, new.text);
END;
CREATE TRIGGER observations_delete AFTER DELETE ON observations BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, app_name, window_title, ui_text, text)
    VALUES ('delete', old.id, old.app_name, old.window_title, old.ui_text, old.text);
END;
CREATE TRIGGER observations_update AFTER UPDATE ON observations BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, app_name, window_title, ui_text, text)
    VALUES ('delete', old.id, old.app_name, old.window_title, old.ui_text, old.text);
    INSERT INTO observations_fts(rowid, app_name, window_title, ui_text, text)
    VALUES (new.id, new.app_name, new.window_title, new.ui_text, new.text);
END;
PRAGMA user_version=2;
"""


def _v2_store(root):
    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "context.sqlite3")
    connection.executescript(V2_SCHEMA)
    connection.execute("INSERT INTO sessions VALUES ('s', 0, 'test', 1)")
    connection.execute(
        """INSERT INTO observations(
               id, session, display, image, start_ms, end_ms, width, height, status, attempts,
               text, result, error, elapsed_ms, app_name, window_title, ui_text, trigger_kind, ocr_decision
           ) VALUES (1, 's', 'display', 'frames/legacy.jpg', 1000, 2000, 20, 15, 'done', 1,
               'legacy text 13800138000', '{"lines": []}', '', 12.5, 'Editor', 'Legacy title',
               'legacy uia', 'click', 'skip')"""
    )
    connection.execute(
        "INSERT INTO events(at_ms, kind, detail) VALUES (1000, 'capture_started', '{\"session\":\"s\"}')"
    )
    connection.commit()
    connection.close()
    (root / "frames").mkdir(exist_ok=True)
    Image.new("RGB", (20, 15)).save(root / "frames" / "legacy.jpg")


def test_v2_to_v3_migration_preserves_rows_fts_and_legacy_metadata(tmp_path):
    root = tmp_path / "data"
    _v2_store(root)
    store = Storage(root)
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        row = connection.execute("SELECT * FROM observations WHERE id=1").fetchone()
        assert row[3] == "frames/legacy.jpg" and row[10] == "legacy text 13800138000"
        assert row[-4:] == ("content", "available", 0, 0)
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    assert store.check_fts_integrity()
    assert store.search_observations("legacy").items[0].frame.id == 1
    record = store.get_observation(1)
    assert record.capture_level == "content" and record.media_state == "available"
    assert record.redaction_version == 0 and record.policy_revision == 0
    assert store.orphan_frames() == []


def test_imageless_observation_constraints_and_queries(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    usage = Observation(
        1, "s", "display", None, 1000, 2000, None, None,
        app_name="WeChat.exe", capture_level="usage", media_state="not_saved",
        redaction_version=1, policy_revision=2,
    )
    assert store.add_observation(usage) == 1
    assert store.get_observation(1) == usage
    title = Observation(
        2, "s", "display", None, 3000, 4000, None, None,
        app_name="Editor.exe", window_title="Title", capture_level="title",
        media_state="not_saved",
    )
    store.add_observation(title)
    with pytest.raises(ValueError):
        store.add_observation(replace(usage, id=3, width=10))
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO observations(session, display, image, start_ms, end_ms, width, height,
                       media_state) VALUES ('s', 'display', NULL, 5000, 6000, 10, NULL, 'not_saved')"""
            )
    frames = store.frames(start_ms=0, end_ms=5000).items
    assert [(frame.id, frame.width, frame.height, frame.capture_level) for frame in frames] == [
        (1, None, None, "usage"), (2, None, None, "title"),
    ]
    assert store.search_observations("WeChat").items[0].frame.id == 1
    assert store.timeline(start_ms=0, end_ms=5000).items[0].app_name == "WeChat.exe"
    _, day_frames = store.timeline_day(start_ms=0, end_ms=5000)
    assert [frame.capture_level for frame in day_frames] == ["usage", "title"]


def test_coverage_counts_anonymous_privacy_intervals_as_paused(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    store.record_frame(
        Image.new("RGB", (10, 10)), session="s", display="d",
        start_ms=1_000, end_ms=2_000, app_name="Editor",
    )
    store.add_event(1_000, "privacy_protected", json.dumps({
        "session": "s", "start_ms": 1_000, "reason": "privacy",
    }))
    store.add_event(3_000, "privacy_protected_end", json.dumps({
        "session": "s", "start_ms": 1_000, "end_ms": 3_000, "reason": "privacy",
    }))
    result = coverage_for_day(store, date="1970-01-01", timezone="UTC", now_ms=10_000)
    assert result["paused_sec"] == 2
    assert result["paused_privacy_sec"] == 2
    assert result["foreground_sec"] == 0
    assert result["elapsed_sec"] == 10
    assert result["gap_sec"] == 8
    assert result["foreground_sec"] + result["unknown_sec"] + result["paused_sec"] + result["gap_sec"] == 10


def _request(server, method, path, body=None):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        headers = {"Authorization": f"Bearer {server.token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        payload = response.read()
        content_type = response.getheader("Content-Type", "")
        return response.status, (json.loads(payload) if payload and "application/json" in content_type else payload)
    finally:
        connection.close()


def test_privacy_api_persists_revision_hot_reloads_and_manages_keywords_without_plaintext(tmp_path):
    from shiguang_engine.mcp_config import CaptureConfig

    store = Storage(tmp_path / "data")
    config_path = tmp_path / "service-config.json"
    captured = []

    class Capture:
        state = type("State", (), {"state": "running", "error": None, "paused": False,
                                   "pause_reason": None, "paused_app": None})()
        privacy = None

        def set_privacy_config(self, config, terms):
            self.privacy = (config, tuple(terms))
            captured.append((config, tuple(terms)))

        def start(self):
            pass

        def stop(self):
            pass

    capture = Capture()
    server = LocalServer(
        store, capture_factory=lambda: capture,
        capture_config=CaptureConfig("all", (), False),
        service_config_path=config_path,
        privacy_config=PrivacyConfig(),
        personal_terms=PersonalTermStore(tmp_path / "data"),
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            assert _request(server, "POST", "/v1/capture/start")[0] == 200
            status, payload = _request(server, "GET", "/v1/privacy/policy")
            assert status == 200 and payload["policy_revision"] == 0
            assert payload["personal_terms_count"] == 0
            assert payload["default_level"] == "content"

            status, updated = _request(server, "PUT", "/v1/privacy/policy", {
                "app_rules": [{"match": "WeChat", "level": "deny"}, {"match": "notes.exe", "level": "title"}],
                "default_level": "content",
            })
            assert status == 200
            assert updated["policy_revision"] == 1
            assert updated["app_rules"] == [
                {"match": "wechat.exe", "level": "deny"},
                {"match": "notes.exe", "level": "title"},
            ]
            saved = load_service_config(config_path)
            assert saved.privacy is not None
            assert saved.privacy.policy_revision == 1
            assert saved.privacy.app_rules[0].match == "wechat.exe"

            status, added = _request(server, "POST", "/v1/privacy/keywords", {"term": "my-secret-term"})
            assert status == 200 and added["added"] is True
            assert added["policy_revision"] == 2
            assert added["personal_terms_count"] == 1
            assert added["personal_terms"][0]["summary"] == "m***m"
            assert "my-secret-term" not in json.dumps(added, ensure_ascii=False)
            assert "my-secret-term" not in config_path.read_text(encoding="utf-8")
            keyword_id = added["personal_terms"][0]["id"]

            status, listed = _request(server, "GET", "/v1/privacy/keywords")
            assert status == 200 and listed["personal_terms_count"] == 1
            assert "my-secret-term" not in json.dumps(listed, ensure_ascii=False)

            status, removed = _request(server, "DELETE", f"/v1/privacy/keywords/{keyword_id}")
            assert status == 200 and removed["removed"] is True
            assert removed["personal_terms_count"] == 0
            assert removed["policy_revision"] == 3

            status, bad = _request(server, "PUT", "/v1/privacy/policy", {"app_rules": [{"match": "x.exe", "level": "unknown"}]})
            assert status == 400
            assert captured and captured[-1][0].policy_revision == 3
        finally:
            server.shutdown()
            thread.join()


def test_api_media_endpoints_return_404_for_imageless_observations(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    store.record_frame(
        None, session="s", display="d", start_ms=1000, app_name="WeChat.exe",
        capture_level="usage", media_state="not_saved",
    )
    with LocalServer(store) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            status, detail = _request(server, "GET", "/v1/frames/1")
            assert status == 200 and detail["capture_level"] == "usage"
            assert detail["media_state"] == "not_saved" and detail["width"] is None
            assert _request(server, "GET", "/v1/frames/1/image")[0] == 404
            assert _request(server, "GET", "/v1/frames/1/thumbnail")[0] == 404
        finally:
            server.shutdown()
            thread.join()
