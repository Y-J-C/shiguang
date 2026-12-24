from http.client import HTTPConnection
import json
from threading import Thread

from shiguang_engine.api.server import LocalServer
from shiguang_engine.capture.grabber import Display
from shiguang_engine.contracts import CaptureState
from shiguang_engine.mcp_config import CaptureConfig, load_service_config
from shiguang_engine.storage.database import Storage


DISPLAY1 = "\\\\.\\DISPLAY1"
DISPLAY2 = "\\\\.\\DISPLAY2"
DISPLAY9 = "\\\\.\\DISPLAY9"


class FakeCapture:
    def __init__(self):
        self.state = CaptureState("stopped")
        self.filters = []

    def set_display_filter(self, display_mode, selected_displays=()):
        self.filters.append((display_mode, tuple(selected_displays)))

    def start(self):
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")


def _displays():
    return [
        Display(DISPLAY2, (1920, 0, 4480, 1440), primary=False, name="SKY2711"),
        Display(DISPLAY1, (0, 0, 1920, 1080), primary=True, name="DELL U2723QE"),
    ]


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


def test_capture_displays_get_put_auth_persistence_and_hot_update(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    mcp_section = {
        "dataset": "shiguang-synthetic-v1", "window_hours": 24, "text": False,
    }
    vision_section = {
        "endpoint": "http://172.29.17.33:18086/v1/chat/completions", "allow_remote": False,
    }
    config_path.write_text(json.dumps({
        "mcp": mcp_section,
        "vision": vision_section,
        "capture": {
            "display_mode": "selected",
            "selected_displays": [DISPLAY2, DISPLAY9],
        },
    }), encoding="utf-8")
    capture = FakeCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        capture_config=CaptureConfig("selected", (DISPLAY2, DISPLAY9)),
        display_enumerator=_displays, service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            assert _request(server, "GET", "/v1/capture/displays",
                            Authorization="")[0] == 401
            assert _request(server, "GET", "/v1/capture/displays", Host="outside.test")[0] == 403
            status, payload = _request(server, "GET", "/v1/capture/displays")
            assert status == 200
            assert payload["mode"] == "selected"
            assert payload["selected_displays"] == [DISPLAY2, DISPLAY9]
            first, second, missing = payload["displays"]
            assert first == {
                "id": DISPLAY1, "label": "屏幕 1", "name": "DELL U2723QE",
                "width": 1920, "height": 1080, "left": 0, "top": 0,
                "primary": True, "position": "主屏", "selected": False, "connected": True,
            }
            assert second == {
                "id": DISPLAY2, "label": "屏幕 2", "name": "SKY2711",
                "width": 2560, "height": 1440, "left": 1920, "top": 0,
                "primary": False, "position": "右侧", "selected": True, "connected": True,
            }
            assert missing == {
                "id": DISPLAY9, "label": "未连接屏幕", "name": "",
                "width": 0, "height": 0, "left": 0, "top": 0,
                "primary": False, "position": "未连接", "selected": True, "connected": False,
            }

            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            assert capture.filters == [("selected", (DISPLAY2, DISPLAY9))]
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True
            assert load_service_config(config_path).capture.enabled is True

            status, updated = _request(server, "PUT", "/v1/capture/displays", {
                "mode": "selected", "selected_displays": [DISPLAY1],
            })
            assert status == 200 and updated["mode"] == "selected"
            assert updated["selected_displays"] == [DISPLAY1]
            assert [item["selected"] for item in updated["displays"]] == [True, False]
            assert capture.filters[-1] == ("selected", (DISPLAY1,))
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert set(saved) == {"mcp", "vision", "capture"}
            assert saved["mcp"] == mcp_section and saved["vision"] == vision_section
            assert saved["capture"] == {
                "display_mode": "selected", "selected_displays": [DISPLAY1], "enabled": True,
                "game_mode_enabled": True, "game_mode_apps": [],
            }

            status, updated = _request(server, "PUT", "/v1/capture/displays", {"mode": "all"})
            assert status == 200 and updated["mode"] == "all"
            assert updated["selected_displays"] == [DISPLAY1]
            assert [item["selected"] for item in updated["displays"]] == [True, True]
            assert capture.filters[-1] == ("all", (DISPLAY1,))

            before = server.capture_config
            status, error = _request(server, "PUT", "/v1/capture/displays", {
                "mode": "selected", "selected_displays": [],
            })
            assert status == 400 and error["code"] == "invalid_request"
            assert server.capture_config == before
            assert _request(server, "PUT", "/v1/capture/displays", {"mode": "bad"})[0] == 400
            assert _request(server, "PUT", "/v1/capture/displays", {
                "mode": "all", "extra": True,
            })[0] == 400
        finally:
            server.shutdown()
            thread.join()


def test_capture_start_uses_latest_saved_filter_and_enumeration_failure_is_503(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    capture = FakeCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        display_enumerator=_displays, service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            status, updated = _request(server, "PUT", "/v1/capture/displays", {
                "mode": "selected", "selected_displays": [DISPLAY2],
            })
            assert status == 200 and updated["selected_displays"] == [DISPLAY2]
            assert capture.filters == []
            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            assert capture.filters == [("selected", (DISPLAY2,))]
        finally:
            server.shutdown()
            thread.join()

    failing = LocalServer(
        Storage(tmp_path / "failing"),
        display_enumerator=lambda: (_ for _ in ()).throw(OSError("injected")),
    )
    thread = Thread(target=failing.serve_forever)
    with failing:
        thread.start()
        try:
            assert _request(failing, "GET", "/v1/capture/displays")[0] == 503
        finally:
            failing.shutdown()
            thread.join()


def test_capture_start_stop_persistence_and_drain_does_not_overwrite_enabled(tmp_path):
    storage = Storage(tmp_path)
    config_path = tmp_path / "service-config.json"
    mcp_section = {
        "dataset": "shiguang-synthetic-v1", "window_hours": 24, "text": False,
        "enabled": True,
    }
    vision_section = {
        "endpoint": "http://172.29.17.33:18086/v1/chat/completions", "allow_remote": False,
    }
    config_path.write_text(json.dumps({
        "mcp": mcp_section,
        "vision": vision_section,
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": False},
    }), encoding="utf-8")
    capture = FakeCapture()
    server = LocalServer(
        storage, capture_factory=lambda: capture,
        capture_config=CaptureConfig("all", (), False),
        display_enumerator=_displays, service_config_path=config_path,
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True
            assert saved["mcp"] == mcp_section and saved["vision"] == vision_section

            status, payload = _request(server, "POST", "/v1/capture/stop?persist=false")
            assert status == 200 and payload["state"] == "stopped"
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            status, payload = _request(server, "POST", "/v1/capture/stop?persist=0")
            assert status == 200 and payload["state"] == "stopped"
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            for invalid in (
                "/v1/capture/stop?persist=maybe",
                "/v1/capture/stop?persist=",
                "/v1/capture/stop?persist=2",
                "/v1/capture/stop?persist=false&persist=false",
            ):
                assert _request(server, "POST", invalid)[0] == 400
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"]["enabled"] is True

            assert _request(server, "POST", "/v1/capture/start", {})[0] == 200
            status, payload = _request(server, "POST", "/v1/capture/stop")
            assert status == 200 and payload["state"] == "stopped"
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["capture"] == {
                "display_mode": "all", "selected_displays": [], "enabled": False,
                "game_mode_enabled": True, "game_mode_apps": [],
            }
            assert saved["mcp"] == mcp_section and saved["vision"] == vision_section
        finally:
            server.shutdown()
            thread.join()


def test_server_close_drains_capture_without_overwriting_enabled(tmp_path):
    config_path = tmp_path / "service-config.json"
    mcp_section = {"dataset": "shiguang-synthetic-v1", "window_hours": 24, "text": False}
    config_path.write_text(json.dumps({
        "mcp": mcp_section,
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": True},
    }), encoding="utf-8")
    capture = FakeCapture()
    server = LocalServer(
        Storage(tmp_path / "data"), capture_factory=lambda: capture,
        capture_config=CaptureConfig("all", (), True),
        display_enumerator=_displays, service_config_path=config_path,
    )
    server.capture_state("start", persist=False)
    assert capture.state.state == "running"

    server.server_close()

    assert capture.state.state == "stopped"
    assert server.capture_config == CaptureConfig("all", (), True)
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["capture"] == {
        "display_mode": "all", "selected_displays": [], "enabled": True,
    }
    assert saved["mcp"] == mcp_section


def test_capture_displays_numbers_left_to_right_when_primary_is_on_right(tmp_path):
    storage = Storage(tmp_path)
    server = LocalServer(
        storage,
        display_enumerator=lambda: [
            Display(DISPLAY1, (0, 0, 2560, 1440), primary=True, name="F27G30Q Pro"),
            Display(DISPLAY2, (-2560, 0, 0, 1600), primary=False, name=""),
        ],
    )
    thread = Thread(target=server.serve_forever)
    with server:
        thread.start()
        try:
            status, payload = _request(server, "GET", "/v1/capture/displays")
            assert status == 200
            first, second = payload["displays"]
            assert first == {
                "id": DISPLAY2, "label": "屏幕 1", "name": "",
                "width": 2560, "height": 1600, "left": -2560, "top": 0,
                "primary": False, "position": "左侧", "selected": True, "connected": True,
            }
            assert second == {
                "id": DISPLAY1, "label": "屏幕 2", "name": "F27G30Q Pro",
                "width": 2560, "height": 1440, "left": 0, "top": 0,
                "primary": True, "position": "主屏", "selected": True, "connected": True,
            }
        finally:
            server.shutdown()
            thread.join()
