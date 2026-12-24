from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
import time
from zoneinfo import ZoneInfo

from PIL import Image
import pytest

from shiguang_engine.api.server import LocalServer
from shiguang_engine.contracts import CaptureState
from shiguang_engine.mcp.agents import SERVICE
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import Scope, Tools, iso
from shiguang_engine.mcp_config import CaptureConfig, McpConfig, load_service_config
from shiguang_engine.privacy.personal_terms import PersonalTermStore
from shiguang_engine.storage.database import Storage
from shiguang_engine.storage.maintenance import MaintenanceManager

HOUR_MS = 3_600_000
BASE = int(datetime(2026, 12, 23, 4, 0, tzinfo=UTC).timestamp() * 1000)


class Vault:
    def __init__(self):
        self.data = {}
        self.offline = False

    def get(self, service, account):
        if self.offline:
            raise OSError("vault unavailable")
        return self.data.get((service, account))

    def set(self, service, account, value):
        if self.offline:
            raise OSError("vault unavailable")
        self.data[(service, account)] = value

    def delete(self, service, account):
        if self.offline:
            raise OSError("vault unavailable")
        self.data.pop((service, account), None)


class Protector:
    def protect(self, data):
        return b"X" + data

    def unprotect(self, data):
        return data[1:]


class Capture:
    def __init__(self):
        self.state = CaptureState("running")
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1
        self.state = CaptureState("running")
        return "synthetic-session"

    def stop(self, *, timeout=None):
        self.stopped += 1
        self.state = CaptureState("stopped")
        return True


def _service(store, scope, *, vault=None, now=BASE):
    vault = vault or Vault()
    service = Service(
        Tools(store, clock=lambda: now), lambda: scope, vault=vault,
        token_provider=lambda: vault.get("Shiguang.MCP", "default"),
    )
    return service, vault


def _record(store, at, canary):
    return store.record_frame(
        Image.new("RGB", (8, 8)), session="synthetic", display="fixture",
        start_ms=at, end_ms=at + 500, app_name="Editor", window_title="Window " + canary,
        status="done", ui_text="UI " + canary, text="OCR " + canary,
    )


def _db_count(store, table):
    with closing(store._connect(read=True)) as connection:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def _column(store, query):
    with closing(store._connect(read=True)) as connection:
        return [row[0] for row in connection.execute(query)]


def _request(port, token, method, path, payload=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        headers = {"Authorization": "Bearer " + token}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else {}


def test_last_hour_precise_half_open_purge_preserves_outside_and_authorization(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - HOUR_MS, "test", 1)
    start = BASE - HOUR_MS
    before = _record(store, start - 2_000, "before")
    at_start = _record(store, start, "at-start")
    inside = _record(store, BASE - 60_000, "inside")
    after = _record(store, BASE, "after")
    before_image = store.get_observation(before).image
    inside_image = store.get_observation(inside).image
    after_image = store.get_observation(after).image
    store.add_event(start - 1_000, "outside-before", "{}")
    store.add_event(start, "inside-start", "{}")
    store.add_event(BASE, "outside-after", "{}")
    scope = Scope("shiguang-synthetic-v1", hours=24, text=True)
    service, vault = _service(store, scope)
    agent = service.agents.create({"display_name": "Muse", "preset": "excerpts"})
    config_path = tmp_path / "service.json"
    with LocalServer(
        store, mcp=service,
        mcp_config=McpConfig(scope, vault_token=True, enabled=False, agent_mode=True),
        capture_config=CaptureConfig(enabled=False),
        service_config_path=config_path, maintenance_clock=lambda: BASE,
    ) as server:
        preview = server.maintenance.preview("last_hour", timezone="UTC", now_ms=BASE)
        assert preview["start_ms"] == start and preview["end_ms"] == BASE
        assert preview["observations"] == 2 and preview["media_files"] == 2
        assert preview["events"] == 1 and preview["active_agents"] == 1
        assert "保留所有 AI 助手授权" in preview["authorization_impact"]

        result = server.maintenance.purge("last_hour", timezone="UTC", cutoff_ms=BASE)
        assert result["status"] == "completed" and result["partial"] is False
        assert result["observations_deleted"] == 2 and result["media_files_deleted"] == 2
        assert result["events_deleted"] == 1

        remaining = _column(store, "SELECT id FROM observations ORDER BY id")
        assert remaining == [before, after]
        assert store.search_observations("inside").items == []
        assert store.search_observations("before").items[0].frame.id == before
        assert store.search_observations("after").items[0].frame.id == after
        assert not (tmp_path / inside_image).exists()
        assert (tmp_path / before_image).exists() and (tmp_path / after_image).exists()
        assert len(service.agents.list()) == 1 and service.agents.list()[0]["status"] == "active"
        assert vault.data


def test_today_uses_local_midnight_to_confirmation_boundary(tmp_path):
    zone = ZoneInfo("Asia/Shanghai")
    cutoff = int(datetime(2026, 12, 23, 15, 0, tzinfo=zone).timestamp() * 1000)
    midnight = int(datetime(2026, 12, 23, 0, 0, tzinfo=zone).timestamp() * 1000)
    store = Storage(tmp_path)
    store.add_session("synthetic", cutoff - 86_400_000, "test", 1)
    yesterday = _record(store, midnight - 1_000, "yesterday")
    at_midnight = _record(store, midnight, "today-start")
    today = _record(store, cutoff - 1_000, "today")
    at_cutoff = _record(store, cutoff, "after-cutoff")
    scope = Scope("shiguang-synthetic-v1", hours=24, text=True)
    service, _vault = _service(store, scope, now=cutoff)
    service.agents.create({"display_name": "Muse", "preset": "excerpts"})
    with LocalServer(
        store, mcp=service,
        mcp_config=McpConfig(scope, vault_token=True, enabled=False, agent_mode=True),
        capture_config=CaptureConfig(enabled=False),
        maintenance_clock=lambda: cutoff,
    ) as server:
        preview = server.maintenance.preview("today", timezone="Asia/Shanghai", now_ms=cutoff)
        assert preview["start_ms"] == midnight and preview["end_ms"] == cutoff
        assert preview["observations"] == 2
        result = server.maintenance.purge("today", timezone="Asia/Shanghai", cutoff_ms=cutoff)
        assert result["status"] == "completed" and result["observations_deleted"] == 2
        remaining = _column(store, "SELECT id FROM observations ORDER BY id")
        assert remaining == [yesterday, at_cutoff]
        assert store.get_observation(at_midnight) is None and store.get_observation(today) is None
        assert _db_count(store, "agent_grants") == 1


def test_all_purge_rebuilds_empty_database_and_invalidates_access(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - 60_000, "test", 1)
    now = int(time.time() * 1000)
    first = _record(store, now - 3_000, "CanaryAlpha")
    second = _record(store, now - 2_000, "CanaryBeta")
    store.add_event(now - 2_500, "synthetic-event", "{}")
    (tmp_path / "thumbnails").mkdir()
    (tmp_path / "thumbnails" / "cache.jpg").write_bytes(b"thumbnail-canary")
    (tmp_path / "lifecycle.jsonl").write_text('{"canary":"CanaryLegacy"}\n', encoding="utf-8")
    (tmp_path / "migration-v1.json").write_text(json.dumps({
        "files": {"lifecycle.jsonl": "digest"},
    }), encoding="utf-8")
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "legacy.png").write_bytes(b"legacy-canary")

    terms = PersonalTermStore(tmp_path, protector=Protector())
    terms.add("CanaryPersonalTerm")
    assert terms.path.exists()

    scope = Scope(
        "shiguang-synthetic-v1", hours=24, text=True, allow_titles=True,
        allow_uia=True, allow_ocr=True, allow_ocr_lines=False, allow_visual=False,
    )
    service, vault = _service(store, scope, now=now)
    vault.set(SERVICE, "default", "old-legacy-token")
    service.agents.migrate(scope, enabled=True)
    agent = service.agents.create({"display_name": "Muse", "preset": "excerpts"})
    service.set_enabled(True)
    grant = service.authenticate(agent["token"].encode())
    dispatch = service.dispatch({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "timeline",
            "arguments": {"start": iso(now - 60_000), "end": iso(now), "limit": 1},
        },
    }, grant)["result"]
    assert dispatch["isError"] is False
    payload = json.loads(dispatch["content"][0]["text"])
    old_cursor = payload["next_cursor"]
    assert old_cursor
    assert _db_count(store, "access_audit") >= 1

    capture = Capture()
    config_path = tmp_path / "service-config.json"
    mcp_config = McpConfig(scope, vault_token=True, enabled=True, agent_mode=True)
    with LocalServer(
        store, mcp=service, mcp_config=mcp_config,
        capture_factory=lambda: capture,
        capture_config=CaptureConfig(enabled=True),
        service_config_path=config_path,
        personal_terms=terms,
    ) as server:
        server.capture_state("start", persist=False)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, preview = _request(
                server.server_port, server.token, "POST",
                "/v1/storage/purge/preview", {"scope": "all", "timezone": "UTC"},
            )
            assert status == 200
            assert preview["observations"] == 2 and preview["media_files"] == 2
            assert preview["active_agents"] == 2
            assert "吊销所有 AI 助手授权" in preview["authorization_impact"]

            status, result = _request(
                server.server_port, server.token, "POST",
                "/v1/storage/purge", {
                    "scope": "all", "timezone": "UTC", "cutoff_ms": preview["cutoff_ms"],
                },
            )
            assert status == 200
            assert result["status"] == "completed" and result["verified_empty"] is True
            assert result["observations"] == 0 and result["media_files"] == 0
            assert result["thumbnail_files"] == 0 and result["searchable_records"] == 0
            assert result["active_agents"] == 0 and result["audit_records"] == 0
            assert result["capture_enabled"] is False and result["mcp_enabled"] is False
            assert result["verification"]["verified_empty"] is True
            assert capture.stopped >= 1 and capture.state.state == "stopped"

            for table in ("observations", "media_assets", "agent_grants", "access_audit", "events"):
                assert _db_count(store, table) == 0
            assert store.search_observations("CanaryAlpha").items == []
            assert not (tmp_path / "frames").exists() or not any((tmp_path / "frames").rglob("*"))
            assert not (tmp_path / "thumbnails" / "cache.jpg").exists()
            assert not terms.path.exists()
            assert not (tmp_path / "migration-v1.json").exists()
            assert not (tmp_path / "lifecycle.jsonl").exists()
            assert not (tmp_path / "images" / "legacy.png").exists()
            saved = load_service_config(config_path)
            assert saved.capture.enabled is False and saved.mcp.enabled is False
            assert vault.data == {}
            with pytest.raises(PermissionError):
                service.authenticate(agent["token"].encode())
            with pytest.raises(ValueError):
                service.tools._page([], "timeline", 1, old_cursor, lambda: None)
            canary_bytes = b"Canary"
            for path in tmp_path.rglob("*"):
                if path.is_file():
                    assert canary_bytes not in path.read_bytes(), path
        finally:
            server.shutdown()
            thread.join()


def test_all_purge_partial_on_credential_failure_and_retry_completes(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - 60_000, "test", 1)
    _record(store, BASE - 2_000, "partial-credential")
    scope = Scope("shiguang-synthetic-v1", hours=24, text=True)
    service, vault = _service(store, scope)
    agent = service.agents.create({"display_name": "Muse"})
    config_path = tmp_path / "service.json"
    with LocalServer(
        store, mcp=service,
        mcp_config=McpConfig(scope, vault_token=True, enabled=False, agent_mode=True),
        service_config_path=config_path, maintenance_clock=lambda: BASE,
    ) as server:
        vault.offline = True
        result = server.maintenance.purge("all", timezone="UTC", cutoff_ms=BASE)
        assert result["status"] == "partial" and result["partial"] is True
        assert result["verified_empty"] is False and result["credential_failures"] >= 1
        assert result["observations"] == 1 and result["active_agents"] == 0
        assert _db_count(store, "observations") == 1

        vault.offline = False
        result = server.maintenance.purge("all", timezone="UTC", cutoff_ms=BASE)
        assert result["status"] == "completed" and result["verified_empty"] is True
        assert result["observations"] == 0 and result["media_files"] == 0
        assert vault.data == {}
        assert _db_count(store, "agent_grants") == 0


def test_all_purge_partial_on_file_lock_and_retry_cleans_leftover(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - 60_000, "test", 1)
    _record(store, BASE - 2_000, "partial-file")
    scope = Scope("shiguang-synthetic-v1", hours=24, text=True)
    service, _vault = _service(store, scope)
    service.agents.create({"display_name": "Muse"})
    with LocalServer(
        store, mcp=service,
        mcp_config=McpConfig(scope, vault_token=True, enabled=False, agent_mode=True),
        maintenance_clock=lambda: BASE,
    ) as server:
        original_delete = server.maintenance._delete_paths

        def locked_delete(paths):
            paths = sorted(set(Path(item) for item in paths))
            target = next((path for path in paths if path.suffix.lower() in {".jpg", ".png", ".sgimg"}), None)
            kept = [path for path in paths if path != target]
            deleted, freed, pending = original_delete(kept)
            if target is not None:
                pending = [*pending, target.name]
            return deleted, freed, pending

        server.maintenance._delete_paths = locked_delete
        result = server.maintenance.purge("all", timezone="UTC", cutoff_ms=BASE)
        assert result["status"] == "partial" and result["verified_empty"] is False
        assert result["pending_files"] >= 1 and result["media_files"] >= 1
        assert result["observations"] == 0

        server.maintenance._delete_paths = original_delete
        result = server.maintenance.purge("all", timezone="UTC", cutoff_ms=BASE)
        assert result["status"] == "completed" and result["verified_empty"] is True
        assert result["media_files"] == 0


def test_running_all_purge_recovers_on_startup_without_restarting_capture(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - 60_000, "test", 1)
    _record(store, BASE - 2_000, "recovery")
    scope = Scope("shiguang-synthetic-v1", hours=24, text=True)
    service, vault = _service(store, scope)
    service.agents.create({"display_name": "Muse"})
    with store.write() as connection:
        connection.execute(
            """INSERT INTO maintenance_jobs(
                   job_id, kind, state, scope, timezone, cutoff_ms, phase, started_ms
               ) VALUES ('interrupted-all', 'purge', 'running', 'all', 'UTC', ?, 'rebuilding', ?)""",
            (BASE, BASE),
        )
    config_path = tmp_path / "service.json"

    def forbidden_capture():
        raise AssertionError("capture must not restart after a recovered full wipe")

    with LocalServer(
        store, mcp=service,
        mcp_config=McpConfig(scope, vault_token=True, enabled=False, agent_mode=True),
        capture_factory=forbidden_capture,
        capture_config=CaptureConfig(enabled=False),
        service_config_path=config_path, maintenance_clock=lambda: BASE,
    ) as server:
        assert server.capture is None
        assert server.maintenance_recovery
        recovered = server.maintenance_recovery[0]
        assert recovered["scope"] == "all"
        assert recovered["status"] == "completed" and recovered["verified_empty"] is True
        assert _db_count(store, "observations") == 0
        assert _db_count(store, "media_assets") == 0
        assert vault.data == {}
        with closing(store._connect(read=True)) as connection:
            job = connection.execute(
                "SELECT state, phase, error_code FROM maintenance_jobs WHERE job_id='interrupted-all'"
            ).fetchone()
        assert job["state"] == "completed" and job["error_code"] is None
        saved = load_service_config(config_path)
        assert saved.capture.enabled is False and saved.mcp.enabled is False
