from dataclasses import replace
import gzip
from http.client import HTTPConnection
import json
from io import BytesIO
from threading import Thread
from urllib.parse import urlencode
from unittest.mock import patch

from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.contracts import CaptureState
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import Scope, Tools
from shiguang_engine.storage.database import Storage


class Capture:
    state = CaptureState("stopped")

    def start(self):
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")


def test_loopback_api(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("synthetic", 1000, "test", 1)
    for timestamp in (1000, 1100):
        storage.record_frame(Image.new("RGB", (20, 15)), session="synthetic", display="test",
                             start_ms=timestamp, app_name="Synthetic editor", window_title="Synthetic title",
                             ui_text="Synthetic UIA", text="Synthetic OCR", trigger_kind="timer", ocr_decision="run")
    scopes = [None]
    mcp = Service(Tools(storage), lambda: scopes[0])
    with LocalServer(storage, capture_factory=Capture, mcp=mcp) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()

        def request(method, path, data=None, **headers):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                request_headers = {"Authorization": f"Bearer {server.token}", **headers}
                if data is not None:
                    request_headers["Content-Type"] = "application/json"
                conn.request(method, path, json.dumps(data) if data is not None else None, request_headers)
                response = conn.getresponse()
                body = response.read()
                if "application/json" in response.getheader("Content-Type", ""):
                    body = json.loads(body)
                return response.status, response.headers, body
            finally:
                conn.close()

        try:
            assert request("GET", "/v1/health", Authorization="")[0] == 401
            assert request("GET", "/v1/health", Host="example.test")[0] == 403
            assert request("GET", "/v1/health", Origin="https://example.test")[0] == 403
            for origin in ("http://127.0.0.1:5173", "http://localhost:5174", "http://tauri.localhost", "tauri://localhost"):
                status, headers, _ = request("OPTIONS", "/v1/frames/1", Authorization="", Origin=origin,
                                             **{"Access-Control-Request-Method": "GET",
                                                "Access-Control-Request-Headers": "authorization"})
                assert status == 204 and headers["Access-Control-Allow-Origin"] == origin
            assert request("OPTIONS", "/v1/frames/1", Origin="http://localhost.example.test")[0] == 403
            assert request("GET", "/v1/health")[2]["status"] == "ready"
            assert request("GET", "/v1/capture")[2]["state"] == "stopped"
            for _repeat in range(2):
                assert request("POST", "/v1/capture/start")[2]["state"] == "running"
            assert request("POST", "/v1/capture/stop")[2]["state"] == "stopped"
            assert len(request("GET", "/v1/timeline?date=1970-01-01&timezone=UTC")[2]["items"]) == 2
            frames = request("GET", "/v1/frames?start_ms=0&end_ms=1100")[2]["items"]
            assert len(frames) == 1
            detail_path = f"/v1/frames/{frames[0]['id']}"
            assert request("GET", detail_path, Authorization="")[0] == 401
            assert request("GET", detail_path, Host="outside.test")[0] == 403
            assert request("GET", detail_path, Origin="null")[0] == 403
            status, headers, detail = request("GET", detail_path, Origin="tauri://localhost")
            assert status == 200 and headers["Access-Control-Allow-Origin"] == "tauri://localhost"
            assert detail == {**frames[0], "ui_text": "Synthetic UIA", "ocr_text": "Synthetic OCR",
                              "trigger_kind": "timer", "ocr_decision": "run", "error": "",
                              "redaction_version": 0, "policy_revision": 0}
            assert request("GET", "/v1/frames/999")[0] == 404
            status, headers, image = request("GET", f"/v1/frames/{frames[0]['id']}/thumbnail")
            assert status == 200 and headers["Cache-Control"] == "no-store" and image.startswith(b"\xff\xd8")
            assert request("GET", "/v1/frames/999/thumbnail")[0] == 404
            original = detail_path + "/image"
            assert request("GET", original, Authorization="")[0] == 401
            assert request("GET", original, Host="outside.test")[0] == 403
            assert request("GET", original, Origin="null")[0] == 403
            assert request("GET", "/v1/frames/999/image")[0] == 404
            status, headers, image = request("GET", original)
            assert status == 200 and headers["Content-Type"] == "image/jpeg"
            assert headers["Cache-Control"] == "no-store"
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert Image.open(BytesIO(image)).size == (20, 15)
            record = storage.get_observation(frames[0]["id"])
            png = tmp_path / "synthetic.png"
            Image.new("RGB", (640, 360)).save(png)
            (tmp_path / "invalid.jpg").write_bytes(b"invalid")
            for path, expected in (("synthetic.png", 200), ("missing.png", 404),
                                   ("../outside.png", 400), ("invalid.jpg", 404)):
                with patch.object(storage, "get_observation", return_value=replace(record, image=path)):
                    status, headers, content = request("GET", original)
                    assert status == expected
                    if status == 200:
                        assert headers["Content-Type"] == "image/png"
                        assert content == png.read_bytes()
            first_page = request("GET", "/v1/search?query=Synthetic&limit=1")[2]
            assert first_page["items"][0]["source"] == "app"
            cursor = first_page["next_cursor"]
            assert len(request("GET", "/v1/search?" + urlencode({"query": "Synthetic", "cursor": cursor}))[2]["items"]) == 1
            assert request("GET", "/v1/search?" + urlencode({"query": "editor", "cursor": cursor}))[0] == 400
            assert request("POST", "/v1/agent/question", {"question": "hi"})[0] == 404
            assert request("GET", "/v1/memory/status")[0] == 404
            assert request("GET", "/v1/goals")[0] == 404
            assert request("GET", "/v1/mcp")[2] == {"enabled": False, "url": None}
            assert request("PUT", "/v1/mcp", {"enabled": True})[0] == 403
            scopes[0] = Scope("shiguang-synthetic-v1", fixed=(0, 2000))
            assert request("PUT", "/v1/mcp", {"enabled": True})[2]["enabled"] is True
            assert request("PUT", "/v1/mcp", {"enabled": False})[2] == {"enabled": False, "url": None}
        finally:
            server.shutdown()
            thread.join()


def test_timeline_day_gzip_cors_and_keep_alive(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("synthetic", 0, "test", 1)
    for timestamp in (0, 1000):
        storage.record_frame(
            Image.new("RGB", (20, 15)), session="synthetic", display="test",
            start_ms=timestamp, app_name="Synthetic editor", window_title="Synthetic title",
            text="OCR " + "x" * 2000, ui_text="UIA " + "y" * 2000,
        )
    for index in range(2, 10):
        storage.record_frame(
            Image.new("RGB", (20, 15)), session="synthetic", display="test",
            start_ms=index * 1000, app_name="Synthetic editor", window_title="Synthetic title",
        )
    with LocalServer(storage) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            auth = {"Authorization": f"Bearer {server.token}"}
            conn.request("OPTIONS", "/v1/timeline/day", headers={
                "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            })
            preflight = conn.getresponse()
            preflight.read()
            assert preflight.status == 204
            assert preflight.getheader("Access-Control-Max-Age") == "600"
            assert preflight.getheader("Content-Length") == "0"

            conn.request("GET", "/v1/timeline/day?date=1970-01-01&timezone=UTC", headers=auth)
            plain = conn.getresponse()
            plain_body = plain.read()
            plain_json = json.loads(plain_body)
            assert plain.status == 200
            assert plain.getheader("Content-Length") == str(len(plain_body))
            assert len(plain_json["frames"]) == 10 and len(plain_json["segments"]) == 10
            assert "ocr_text" not in plain_json["frames"][0]

            conn.request("GET", "/v1/timeline/day?date=1970-01-01&timezone=UTC",
                         headers={**auth, "Accept-Encoding": "gzip"})
            compressed = conn.getresponse()
            compressed_body = compressed.read()
            assert compressed.status == 200
            assert compressed.getheader("Content-Encoding") == "gzip"
            assert compressed.getheader("Vary") == "Origin, Accept-Encoding"
            assert compressed.getheader("Content-Length") == str(len(compressed_body))
            assert json.loads(gzip.decompress(compressed_body)) == plain_json

            for path in (
                "/v1/health",
                "/v1/timeline/day?date=1970-01-01&timezone=UTC",
                "/v1/timeline?date=1970-01-01&timezone=UTC",
                "/v1/frames?start_ms=0&end_ms=2000",
            ):
                conn.request("GET", path, headers=auth)
                response = conn.getresponse()
                response.read()
                assert response.status == 200
            assert server.daemon_threads is True
            conn.request("GET", "/v1/timeline/day?date=1970-01-01&timezone=UTC", headers=auth)
            live = conn.getresponse()
            live.read()
            assert live.status == 200 and live.getheader("Connection") != "close"
            for invalid in (
                "/v1/timeline/day",
                "/v1/timeline/day?date=1970-01-01",
                "/v1/timeline/day?date=bad&timezone=UTC",
                "/v1/timeline/day?date=1970-01-01&timezone=UTC&limit=1",
                "/v1/timeline/day?date=1970-01-01&timezone=UTC&timezone=UTC",
            ):
                conn.request("GET", invalid, headers=auth)
                response = conn.getresponse()
                response.read()
                assert response.status == 400
        finally:
            conn.close()
            server.shutdown()
            thread.join()


def test_keep_alive_handles_client_disconnect_and_clean_shutdown(tmp_path):
    import socket

    storage = Storage(tmp_path)
    with LocalServer(storage) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
            sock.sendall(
                b"GET /v1/health HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{server.server_port}\r\n".encode()
                + f"Authorization: Bearer {server.token}\r\n\r\n".encode()
            )
            assert b"HTTP/1.1 200" in sock.recv(4096)
            sock.close()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("GET", "/v1/health", headers={"Authorization": f"Bearer {server.token}"})
                response = connection.getresponse()
                response.read()
                assert response.status == 200
            finally:
                connection.close()
        finally:
            server.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()
