from http.client import HTTPConnection
import json
from threading import Thread
from time import time_ns
from unittest.mock import Mock

from shiguang_engine.api.server import LocalServer
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.contracts import CaptureState
from shiguang_engine.mcp_config import CaptureConfig, load_service_config, save_capture_config
from shiguang_engine.storage.database import Storage


class RestoreCapture:
    def __init__(self):
        self.state = CaptureState("stopped")
        self.restored = []
        self.pause_calls = []
        self.resume_calls = 0

    def set_display_filter(self, *_args, **_kwargs):
        pass

    def set_game_mode(self, *_args, **_kwargs):
        pass

    def start(self):
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")

    def pause(self, duration_minutes=None):
        self.pause_calls.append(duration_minutes)
        self.state = CaptureState("running", paused=True, pause_reason="manual")
        return self.state

    def resume(self):
        self.resume_calls += 1
        self.state = CaptureState("running")
        return self.state

    def restore_manual_pause(self, until_ms=None):
        self.restored.append(until_ms)
        self.state = CaptureState("running", paused=True, pause_reason="manual")
        return True


class ManualScheduler:
    mode = "manual"

    def reset(self):
        pass

    def feed(self, _interaction):
        pass

    def due(self):
        return ()


def _request(server, method, path, body=None):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        headers = {"Authorization": f"Bearer {server.token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, json.loads(payload) if payload else None
    finally:
        connection.close()


def test_capture_config_manual_pause_is_optional_and_round_trips(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": True},
    }), encoding="utf-8")
    assert load_service_config(path).capture == CaptureConfig("all", (), True)

    save_capture_config(path, CaptureConfig(
        "all", (), True, manual_paused=True, manual_pause_until_ms=123456,
    ))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["capture"]["manual_paused"] is True
    assert saved["capture"]["manual_pause_until_ms"] == 123456
    assert load_service_config(path).capture == CaptureConfig(
        "all", (), True, manual_paused=True, manual_pause_until_ms=123456,
    )

    save_capture_config(path, CaptureConfig("all", (), True))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "manual_paused" not in saved["capture"]
    assert "manual_pause_until_ms" not in saved["capture"]


def test_api_pause_and_resume_persist_manual_state(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    capture = RestoreCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        capture_config=CaptureConfig("all", (), False),
        service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            before = time_ns() // 1_000_000
            status, paused = _request(server, "POST", "/v1/capture/pause", {"duration_minutes": 60})
            after = time_ns() // 1_000_000
            assert status == 200 and paused["paused"] is True
            assert paused["pause_reason"] == "manual"
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["manual_paused"] is True
            until = saved["capture"]["manual_pause_until_ms"]
            assert before + 3_600_000 <= until <= after + 3_600_000

            status, resumed = _request(server, "POST", "/v1/capture/resume")
            assert status == 200 and resumed.get("paused") is not True
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert "manual_paused" not in saved["capture"]

            assert _request(server, "POST", "/v1/capture/pause")[0] == 200
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["manual_paused"] is True
            assert saved["capture"]["manual_pause_until_ms"] is None
        finally:
            server.shutdown()
            thread.join()


def test_restore_capture_manual_pause_variants(tmp_path):
    now_ms = time_ns() // 1_000_000

    def run_case(until_ms):
        case_dir = tmp_path / f"case-{until_ms}"
        case_dir.mkdir()
        config_path = case_dir / "service-config.json"
        config_path.write_text(json.dumps({
            "capture": {
                "display_mode": "all",
                "selected_displays": [],
                "enabled": True,
                "game_mode_enabled": True,
                "game_mode_apps": [],
                "manual_paused": True,
                "manual_pause_until_ms": until_ms,
            },
        }), encoding="utf-8")
        capture = RestoreCapture()
        server = LocalServer(
            Storage(case_dir / "data"), capture_factory=lambda: capture,
            capture_config=load_service_config(config_path).capture,
            service_config_path=config_path,
        )
        with server:
            payload = server.restore_capture()
        return payload, capture, json.loads(config_path.read_text(encoding="utf-8"))

    future = now_ms + 3_600_000
    payload, capture, saved = run_case(future)
    assert capture.restored == [future]
    assert payload == {
        "state": "running", "paused": True,
        "pause_reason": "manual", "paused_app": None,
    }
    assert saved["capture"]["manual_paused"] is True

    payload, capture, saved = run_case(None)
    assert capture.restored == [None]
    assert payload["paused"] is True and payload["pause_reason"] == "manual"
    assert saved["capture"]["manual_paused"] is True

    payload, capture, saved = run_case(now_ms - 1_000)
    assert capture.restored == []
    assert payload == {"state": "running"}
    assert "manual_paused" not in saved["capture"]
    assert "manual_pause_until_ms" not in saved["capture"]


def test_pipeline_restore_manual_pause_sets_manual_state(tmp_path):
    pipeline = CapturePipeline(
        Storage(tmp_path), Mock(), Mock(), Mock(), Mock(),
        scheduler=ManualScheduler(), minimum_characters=5,
    )
    pipeline.start()
    try:
        now_ms = time_ns() // 1_000_000
        assert pipeline.restore_manual_pause(now_ms + 60_000, now_ms=now_ms) is True
        state = pipeline.state
        assert state.state == "running" and state.paused is True
        assert state.pause_reason == "manual"
        assert pipeline.restore_manual_pause(now_ms - 1_000, now_ms=now_ms) is False
    finally:
        assert pipeline.stop()
