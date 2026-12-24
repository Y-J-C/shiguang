from http.client import HTTPConnection
import json
from threading import Thread

from shiguang_engine.api.server import LocalServer
from shiguang_engine.contracts import CaptureState
from shiguang_engine.mcp_config import CaptureConfig, load_service_config
from shiguang_engine.storage.database import Storage


class GameCapture:
    def __init__(self, *, paused=False):
        self.state = CaptureState("stopped")
        self.mode = {"enabled": True, "apps": ["cs2"], "paused": False,
                     "pause_reason": None, "paused_app": None}
        self.pause_calls = []
        self.resume_calls = 0
        self.mode_calls = []
        if paused:
            self.state = CaptureState("running", paused=True, pause_reason="game", paused_app="cs2.exe")

    def start(self):
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")

    def pause(self, duration_minutes=None):
        self.pause_calls.append(duration_minutes)
        self.state = CaptureState("running", paused=True, pause_reason="manual", paused_app=None)
        self.mode.update(paused=True, pause_reason="manual", paused_app=None)
        return self.state

    def resume(self):
        self.resume_calls += 1
        self.state = CaptureState("running")
        self.mode.update(paused=False, pause_reason=None, paused_app=None)
        return self.state

    def game_mode(self):
        return {
            **self.mode,
            "paused": self.state.paused,
            "pause_reason": self.state.pause_reason,
            "paused_app": self.state.paused_app,
        }

    def set_game_mode(self, enabled, apps=()):
        self.mode_calls.append((enabled, tuple(apps)))
        self.mode["enabled"] = enabled
        self.mode["apps"] = list(apps)
        return self.game_mode()


def _request(server, method, path, body=None, **headers):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        request_headers = {"Authorization": f"Bearer {server.token}", **headers}
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        connection.request(method, path, json.dumps(body) if body is not None else None, request_headers)
        response = connection.getresponse()
        payload = response.read()
        if "application/json" in response.getheader("Content-Type", ""):
            payload = json.loads(payload)
        return response.status, payload
    finally:
        connection.close()


def test_capture_game_mode_get_put_persists_preserves_and_hot_updates(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    mcp_section = {"dataset": "shiguang-synthetic-v1", "window_hours": 24, "text": False}
    vision_section = {"endpoint": "http://172.29.17.33:18086/v1/chat/completions", "allow_remote": False}
    config_path.write_text(json.dumps({
        "mcp": mcp_section,
        "vision": vision_section,
        "capture": {
            "display_mode": "selected",
            "selected_displays": ["\\\\.\\DISPLAY2"],
            "enabled": True,
            "game_mode_enabled": True,
            "game_mode_apps": ["cs2"],
        },
    }), encoding="utf-8")
    capture = GameCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        capture_config=CaptureConfig(
            "selected", ("\\\\.\\DISPLAY2",), True, True, ("cs2",),
        ),
        service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            assert _request(server, "GET", "/v1/capture/game-mode", Authorization="")[0] == 401
            status, initial = _request(server, "GET", "/v1/capture/game-mode")
            assert status == 200 and initial == {
                "enabled": True, "apps": ["cs2"], "paused": False,
                "pause_reason": None, "paused_app": None,
            }

            status, updated = _request(server, "PUT", "/v1/capture/game-mode", {
                "enabled": True, "apps": ["cs2.exe", "Valorant.exe", "cs2.exe"],
            })
            assert status == 200 and updated["enabled"] is True
            assert updated["apps"] == ["cs2.exe", "Valorant.exe"]
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["mcp"] == mcp_section and saved["vision"] == vision_section
            assert saved["capture"] == {
                "display_mode": "selected",
                "selected_displays": ["\\\\.\\DISPLAY2"],
                "enabled": True,
                "game_mode_enabled": True,
                "game_mode_apps": ["cs2.exe", "Valorant.exe"],
            }
            assert load_service_config(config_path).capture.game_mode_apps == ("cs2.exe", "Valorant.exe")

            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            assert capture.mode_calls[-1] == (True, ("cs2.exe", "Valorant.exe"))
            status, updated = _request(server, "PUT", "/v1/capture/game-mode", {"enabled": False})
            assert status == 200 and updated == {
                "enabled": False, "apps": ["cs2.exe", "Valorant.exe"], "paused": False,
                "pause_reason": None, "paused_app": None,
            }
            assert capture.mode_calls[-1] == (False, ("cs2.exe", "Valorant.exe"))
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True
            assert saved["capture"]["game_mode_enabled"] is False

            for invalid in (
                {},
                {"enabled": "yes"},
                {"apps": "cs2.exe"},
                {"apps": [""]},
                {"apps": ["bad\0app"]},
                {"apps": [f"game-{index}" for index in range(101)]},
            ):
                assert _request(server, "PUT", "/v1/capture/game-mode", invalid)[0] == 400
        finally:
            server.shutdown()
            thread.join()


def test_capture_pause_resume_routes_keep_enabled_and_handle_empty_body(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    capture = GameCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        capture_config=CaptureConfig("all", (), False),
        service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            status, stopped = _request(server, "POST", "/v1/capture/pause", {"duration_minutes": 60})
            assert status == 200 and stopped["state"] == "stopped"
            assert capture.pause_calls == []

            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            status, paused = _request(server, "POST", "/v1/capture/pause", {"duration_minutes": 60})
            assert status == 200 and paused == {"state": "running", "paused": True,
                                               "pause_reason": "manual", "paused_app": None}
            assert capture.pause_calls == [60]
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            status, state = _request(server, "GET", "/v1/capture")
            assert status == 200 and state["paused"] is True and state["pause_reason"] == "manual"
            assert _request(server, "POST", "/v1/capture/pause")[0] == 200
            assert capture.pause_calls[-1] is None

            status, resumed = _request(server, "POST", "/v1/capture/resume")
            assert status == 200 and resumed == {"state": "running"}
            assert capture.resume_calls == 1
            assert _request(server, "POST", "/v1/capture/resume", {})[0] == 200
            assert capture.resume_calls == 2
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            for duration in (0, 1441, "60", True):
                assert _request(server, "POST", "/v1/capture/pause", {
                    "duration_minutes": duration,
                })[0] == 400
            assert _request(server, "POST", "/v1/capture/resume", {"extra": True})[0] == 400
        finally:
            server.shutdown()
            thread.join()


def test_capture_game_mode_payload_exposes_game_pause(tmp_path):
    capture = GameCapture(paused=True)
    server = LocalServer(Storage(tmp_path), capture_factory=lambda: capture)
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            # Start calls factory but preserves the fake's paused state for this assertion.
            server.capture = capture
            status, payload = _request(server, "GET", "/v1/capture")
            assert status == 200 and payload == {
                "state": "running", "paused": True,
                "pause_reason": "game", "paused_app": "cs2.exe",
            }
            status, mode = _request(server, "GET", "/v1/capture/game-mode")
            assert status == 200 and mode["paused"] is True
            assert mode["pause_reason"] == "game" and mode["paused_app"] == "cs2.exe"
        finally:
            server.shutdown()
            thread.join()
