from base64 import b64decode
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from PIL import Image
import pytest

from shiguang_engine.transport import ServiceUnavailable
from shiguang_engine.mcp_config import load_service_config
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import HOUR_MS, Scope, Tools, iso
from shiguang_engine.mcp.vision import Vision
from shiguang_engine.storage.database import Storage

DATASET = "shiguang-synthetic-v1"


@pytest.fixture
def store(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("fixture", 1_000, "test", 1)
    for timestamp in (1000, 2000):
        storage.record_frame(
            Image.new("RGB", (1600, 800)), session="fixture", display="synthetic", start_ms=timestamp,
            end_ms=timestamp + 100, app_name="Test editor", ui_text="UIA-only phrase",
            status="done", text="Sample OCR",
            result=json.dumps({"lines": [{"text": "Sample OCR", "score": 0.9,
                                         "box": [[0, 0], [10, 0], [10, 10], [0, 10]]}]}),
        )
    return storage


def test_tools_scope_paging_and_sources(store):
    scope = Scope(DATASET, fixed=(0, 4000), text=True)
    tools = Tools(store)

    def call(name, **args):
        result = tools.call(name, args, scope, lambda: None)
        assert result["schema_version"] == 1 and result["dataset"] == DATASET
        assert result["dataset_label_source"] == "operator"
        return result

    bounds = {"start": iso(0), "end": iso(4000)}
    assert call("data_range")["images_enabled"] is False
    timeline = call("timeline", **bounds, limit=1)
    assert timeline["coverage"] == "partial"
    assert timeline["items"][0]["frame_evidence"][0]["source"] == "full_screen_ocr"
    assert call("timeline", **bounds, limit=1, cursor=timeline["next_cursor"])["items"][0]["interval_id"] == "2"
    uia = call("search", query="UIA-only", **bounds)["items"][0]
    assert uia["match"] == "uia" and uia["state"] == "foreground"
    assert call("search", query="editor", **bounds)["items"][0]["match"] == "app"
    hit = call("search", query="Sample", **bounds)["items"][0]
    assert (hit["state"], hit["match"], hit["foreground_app"]) == ("frame_only", "frame_text", None)
    evidence = call("evidence", record_id=1)
    assert evidence["text_excerpt"] == "Sample OCR" and evidence["line_count"] == 1
    lines = call("ocr_lines", record_id=1, region={"left": 0, "top": 0, "right": 6, "bottom": 5})
    assert lines["items"][0]["line_order"] == 1 and lines["items"][0]["confidence"] == 0.9
    with pytest.raises(PermissionError):
        call("visual_review", record_id=1)
    with store.write() as connection:
        connection.execute("UPDATE observations SET status='failed' WHERE id=2")
    with pytest.raises(ValueError):
        call("timeline", **bounds, limit=1, cursor=timeline["next_cursor"])
    sliding = Scope(DATASET, hours=1)
    assert sliding.query(HOUR_MS + 1000, iso(0), iso(3000)) == (1000, 3000)
    with pytest.raises(ValueError):
        sliding.query(25 * HOUR_MS, iso(0), iso(25 * HOUR_MS))
    with pytest.raises(PermissionError):
        tools.call("ocr_lines", {"record_id": 1}, sliding, lambda: None)
    private = Scope(DATASET, fixed=(0, 4000))
    assert tools.call("evidence", {"record_id": 1}, private, lambda: None)["text_excerpt"] is None
    with pytest.raises(PermissionError):
        tools.call("search", {"query": "Sample", **bounds}, private, lambda: None)


def test_sliding_clipping_and_half_open_frame_links(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("sample", 1000, "test", 1)
    with storage.write() as connection:
        connection.executemany(
            """INSERT INTO observations(session, display, image, start_ms, end_ms, width, height, app_name,
                                        window_title, ui_text)
               VALUES ('sample', 'test', ?, ?, ?, 20, 15, 'Editor', ?, ?)""",
            [("a", 1000, 9000, "Window A", "one"), ("b", 9000, 9500, "Window B", "two"),
             ("c", 9000, 9700, "Window B", "three")],
        )
    tools = Tools(storage, clock=lambda: HOUR_MS + 3000)
    window = Scope(DATASET, hours=1, text=True)
    args = {"start": iso(0), "end": iso(9700)}
    timeline = tools.call("timeline", args, window, lambda: None)
    first, second = timeline["items"]
    assert (first["start"], first["end"], first["frame_evidence"]) == (iso(3000), iso(9000), [])
    assert [frame["id"] for frame in second["frame_evidence"]] == [2, 3]
    assert timeline["coverage"] == "full" and timeline["gaps"] == []
    app_hits = tools.call("search", {"query": "Editor", **args}, window, lambda: None)["items"]
    assert app_hits[0]["start"] == iso(3000)
    titles = tools.call("search", {"query": "Window B", **args}, window, lambda: None)["items"]
    assert titles[0]["match"] == "title"
    hidden = tools.call("timeline", args, Scope(DATASET, hours=1), lambda: None)
    assert hidden["items"][0]["foreground_evidence"]["window_title"] is None


def test_full_day_projection(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("sample", 0, "test", 1)
    count = 43_200
    with storage.write() as connection:
        connection.executemany(
            """INSERT INTO observations(session, display, image, start_ms, end_ms, width, height, app_name,
                                        status, text)
               VALUES ('sample', 'test', ?, ?, ?, 20, 15, ?, 'done', 'sample OCR')""",
            ((str(index), index * 2000, (index + 1) * 2000, f"App {index % 2}") for index in range(count)),
        )
    scope = Scope(DATASET, fixed=(0, 24 * HOUR_MS), text=True)
    tools = Tools(storage)
    args = {"start": iso(0), "end": iso(24 * HOUR_MS), "limit": 10}
    start = monotonic()
    timeline = tools.call("timeline", args, scope, lambda: None)
    assert monotonic() - start < 10
    assert timeline["coverage"] == "full" and len(timeline["items"]) == 10 and timeline["next_cursor"]
    start = monotonic()
    search = tools.call("search", {"query": "sample OCR", **args}, scope, lambda: None)
    assert monotonic() - start < 10
    assert search["coverage_limits"]["frame_hit_limit"] and len(search["items"]) == 10


def test_projection_bounds_and_pagination(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("sample", 0, "test", 1)
    with storage.write() as connection:
        connection.executemany(
            """INSERT INTO observations(session, display, image, start_ms, end_ms, width, height, app_name,
                                        window_title, status)
               VALUES ('sample', 'test', ?, ?, ?, 20, 15, 'Editor', 'Editor window', ?)""",
            [(str(index), index, index + 1, "done" if index % 2 else "failed") for index in range(60)]
            + [(f"gap-{index}", 1000 + index * 4, 1001 + index * 4, "done") for index in range(5000)],
        )
    end = 30_000
    scope = Scope(DATASET, fixed=(0, end), text=True)
    tools = Tools(storage)
    args = {"start": iso(0), "end": iso(end), "limit": 10}
    timeline = tools.timeline(scope, lambda: None, **args)
    assert timeline["coverage_limits"] == {
        "gaps_truncated": True, "total_gaps": 5001, "frame_evidence_truncated": True,
    }
    gaps = timeline["gaps"]
    assert len(gaps) == 25 and gaps == sorted(gaps, key=lambda gap: gap["start"])
    assert gaps[0]["start"] == iso(60) and gaps[-1]["end"] == iso(end)
    assert len(json.dumps(timeline).encode()) < 25_000
    evidence = timeline["items"][0]["frame_evidence"]
    assert len(evidence) == 20 and all(frame["ocr_status"] == "done" for frame in evidence[1:-1])
    identifiers = [frame["id"] for frame in evidence]
    assert identifiers == sorted(identifiers) and identifiers[0] == 1 and identifiers[-1] == 60
    next_page = tools.timeline(scope, lambda: None, **args, cursor=timeline["next_cursor"])
    assert next_page["items"][0]["interval_id"] == "70" and next_page["gaps"] == gaps
    search = tools.search(scope, lambda: None, **args, query="Editor")
    assert search["coverage_limits"]["frame_ids_truncated"]
    assert [row["frame_ids"] for row in search["items"][:2]] == [identifiers, identifiers]
    assert tools.search(scope, lambda: None, **args, query="Editor", cursor=search["next_cursor"])["items"]


def test_streamable_http_revokes_in_flight(store):
    configured = [None]
    entered, release = Event(), Event()

    class WaitingVision:
        def review(self, root, observation, check):
            entered.set()
            assert release.wait(5)
            check()
            return "must never be sent"

    service = Service(Tools(store, vision=WaitingVision()), lambda: configured[0])
    service.prepare()
    port = service.server.server_port

    def rpc(method, params=None, *, wrong_token=False):
        client = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.request("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                      "params": params or {}}),
                           {"Authorization": "Bearer " + ("invalid" if wrong_token else service.token),
                            "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    try:
        assert rpc("initialize")[0] == 403
        configured[0] = Scope(DATASET, fixed=(0, 4000), text=True, allow_visual=True)
        service.set_enabled(True)
        initialized = json.loads(rpc("initialize")[1])["result"]
        assert initialized["serverInfo"]["name"] == "shiguang" and "next_cursor" in initialized["instructions"]
        assert initialized["capabilities"]["prompts"] == {}
        assert "pause_intervals" in initialized["instructions"] and "display" in initialized["instructions"]
        for method in ("prompts/list", "prompts/get"):
            assert rpc(method, wrong_token=True)[0] == 401
        prompts = json.loads(rpc("prompts/list")[1])["result"]["prompts"]
        assert [p["name"] for p in prompts] == ["shiguang_assistant_guide", "recent_activity_check", "daily_recap"]
        for prompt, args in zip(prompts, ({}, {"minutes": "45"}, {"date": "2024-02-29"})):
            response = rpc("prompts/get", {"name": prompt["name"], "arguments": args})
            message = json.loads(response[1])["result"]["messages"][0]
            assert message["role"] == "user" and initialized["instructions"] in message["content"]["text"]
        for name, args in (("unknown", {}), ("daily_recap", {"date": "2025-02-29"}),
                           ("recent_activity_check", {"minutes": "181"}), ("recent_activity_check", {"minutes": 20}),
                           ("shiguang_assistant_guide", {"extra": "private"})):
            assert json.loads(rpc("prompts/get", {"name": name, "arguments": args})[1])["error"]["code"] == -32602
        assert "private" not in str(service._audit)
        descriptors = json.loads(rpc("tools/list")[1])["result"]["tools"]
        assert {tool["name"] for tool in descriptors} == {
            "data_range", "timeline", "search", "evidence", "ocr_lines", "visual_review",
            "get_image", "activity_summary", "recent_context",
        }
        assert all("outputSchema" not in tool for tool in descriptors)
        status, body = rpc("tools/call", {"name": "data_range"})
        assert status == 200
        result = json.loads(body)["result"]
        assert result["isError"] is False
        assert "structuredContent" not in result
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "text"
        assert json.loads(result["content"][0]["text"])["dataset"] == DATASET
        captured = []
        thread = Thread(target=lambda: captured.append(rpc("tools/call", {
            "name": "visual_review", "arguments": {"record_id": 1},
        })))
        thread.start()
        assert entered.wait(5)
        configured[0] = None
        assert rpc("tools/list")[0] == 403
        assert rpc("prompts/list")[0] == rpc("prompts/get")[0] == 403
        release.set()
        thread.join(5)
        assert captured == [(403, b"")]
    finally:
        release.set()
        service.close()


def test_revocation_interrupts_vision_http_read(store):
    received, release = Event(), Event()

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(5)

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        upstream_thread = Thread(target=upstream.serve_forever)
        upstream_thread.start()
        adapter = Vision(f"http://127.0.0.1:{upstream.server_port}/v1/chat/completions")
        scope = Scope(DATASET, fixed=(0, 4000), text=True, allow_visual=True)
        service = Service(Tools(store, vision=adapter), lambda: scope)
        service.set_enabled(True)
        grant = service.authorize()
        outcomes = []

        def review():
            try:
                service.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "visual_review", "arguments": {"record_id": 1},
                }}, grant)
            except PermissionError:
                outcomes.append("revoked")

        query = Thread(target=review)
        query.start()
        try:
            assert received.wait(5)
            service.set_enabled(False)
            query.join(2)
            assert outcomes == ["revoked"]
        finally:
            release.set()
            query.join(5)
            service.close()
            upstream.shutdown()
            upstream_thread.join()


@pytest.mark.parametrize("text,accepted", [
    ("可见编辑器和窗口", True), ("file: /private/data", False), ("令牌：abc123", False), ("A" * 90, False),
])
def test_vision_multimodal_and_redaction(store, text, accepted):
    requests = []

    def fake(request, *, timeout):
        requests.append(request)
        content = "```json\n" + json.dumps({"summary": text}) + "\n```"
        return BytesIO(json.dumps({"choices": [{"message": {"content": [{"type": "text", "text": content}]}}]}).encode())

    endpoint = "http://127.0.0.1:1/v1/chat/completions"
    adapter = Vision(endpoint, api_key="example-vision", opener=fake)
    if accepted:
        assert adapter.review(store.root, store.get_observation(1)) == text
    else:
        with pytest.raises(ServiceUnavailable):
            adapter.review(store.root, store.get_observation(1))
    body = json.loads(requests[0].data)
    assert body["model"] == "qwen3.8" and body["stream"] is False and body["max_tokens"] == 256
    image_url = body["messages"][0]["content"][1]["image_url"]["url"]
    with Image.open(BytesIO(b64decode(image_url.partition(",")[2]))) as resized:
        assert resized.size == (1280, 640) and resized.format == "JPEG"
    assert requests[0].get_header("Authorization") == "Bearer example-vision"
    with pytest.raises(PermissionError):
        Vision("https://example.test/v1/chat/completions", opener=fake).review(Path(store.root), store.get_observation(1))
    assert len(requests) == 1


def test_vision_private_tunnel_and_think_block(store):
    requests = []

    def fake(request, *, timeout):
        requests.append((request, timeout))
        content = '<think>internal reasoning</think>\n{"summary": "正在编辑本地代码"}'
        return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    for invalid in (
        "http://example.test/v1/chat/completions",
        "http://8.8.8.8:8080/v1/chat/completions",
        "http://0.0.0.0:8080/v1/chat/completions",
        "http://169.254.1.1:8080/v1/chat/completions",
    ):
        with pytest.raises(ValueError):
            Vision(invalid, opener=fake)

    endpoint = "http://172.29.17.33:18086/v1/chat/completions"
    with pytest.raises(PermissionError):
        Vision(endpoint, opener=fake).review(store.root, store.get_observation(1))
    adapter = Vision(endpoint, model="qwen3.8-vl", timeout=45, max_tokens=1024,
                     enable_thinking=False, api_key="example-key",
                     remote_allowed=lambda: True, opener=fake)
    assert adapter.review(store.root, store.get_observation(1)) == "正在编辑本地代码"
    body = json.loads(requests[0][0].data)
    assert body["model"] == "qwen3.8-vl" and requests[0][1] == 45
    assert body["max_tokens"] == 1024 and body["chat_template_kwargs"] == {"enable_thinking": False}


def test_mcp_proxy_headers_hosts_and_bind_on_enable(store):
    from shiguang_engine.mcp.server import validate_bind_host

    for bad in ("0.0.0.0", "8.8.8.8", "example.test", "::1"):
        with pytest.raises(ValueError):
            validate_bind_host(bad)
    for ok in ("127.0.0.1", "100.84.231.60", "172.29.17.33"):
        assert validate_bind_host(ok) == ok

        scope = Scope(DATASET, fixed=(0, 4000), text=True, allow_visual=True)
    secret = "proxy-vault-token-123"
    service = Service(
        Tools(store), lambda: scope,
        host="127.0.0.1", port=0, path="/shiguang-mcp",
        allowed_hosts=("47-116-27-240.sslip.io",),
        auth_header="X-Shiguang-Token",
        token_provider=lambda: secret,
        bind_on_enable=True,
    )
    assert service.url is None and not service.enabled
    service.set_enabled(True)
    port = service.server.server_port
    assert service.url == f"http://127.0.0.1:{port}/shiguang-mcp"

    def rpc(path, headers):
        client = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.request(
                "POST", path,
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}),
                {"Content-Type": "application/json", **headers},
            )
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    try:
        assert rpc("/shiguang-mcp", {"Host": "47-116-27-240.sslip.io", "X-Shiguang-Token": secret})[0] == 200
        assert rpc("/shiguang-mcp", {"Host": "47-116-27-240.sslip.io", "Authorization": f"Bearer {secret}"})[0] == 200
        assert rpc("/shiguang-mcp", {"Host": "evil.example", "X-Shiguang-Token": secret})[0] == 403
        assert rpc("/shiguang-mcp", {"Host": "47-116-27-240.sslip.io", "X-Shiguang-Token": "wrong"})[0] == 401
        assert rpc("/shiguang-mcp", {
            "Host": "47-116-27-240.sslip.io", "X-Shiguang-Token": secret, "Authorization": "Bearer wrong",
        })[0] == 401
        assert rpc("/mcp", {"Host": "47-116-27-240.sslip.io", "X-Shiguang-Token": secret})[0] == 404
        service.set_enabled(False)
        assert service.url is None and not service.enabled
    finally:
        service.close()


def test_service_config_parses_mcp_and_private_vision(tmp_path):
    config = tmp_path / "service.json"
    config.write_text(json.dumps({
        "mcp": {
            "dataset": "shiguang-synthetic-v1",
            "window_hours": 24,
            "text": True,
            "host": "127.0.0.1",
            "port": 0,
            "path": "/shiguang-mcp",
            "allowed_hosts": ["47-116-27-240.sslip.io"],
            "auth_header": "X-Shiguang-Token",
        },
        "vision": {
            "endpoint": "http://172.29.17.33:18086/v1/chat/completions",
            "model": "qwen3.8",
            "vault_key": True,
            "allow_remote": True,
            "max_tokens": 1024,
            "enable_thinking": False,
        },
    }), encoding="utf-8")
    parsed = load_service_config(config)
    assert parsed.mcp.path == "/shiguang-mcp"
    assert parsed.vision.allow_remote is True
    assert parsed.vision.max_tokens == 1024 and parsed.vision.enable_thinking is False

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"vision": {
        "endpoint": "http://172.29.17.33:18086/v1/chat/completions", "api_key": "nope",
    }}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_service_config(bad)
    vision_only = tmp_path / "vision-only.json"
    vision_only.write_text(json.dumps({"vision": {
        "endpoint": "http://172.29.17.33:18086/v1/chat/completions", "allow_remote": True,
    }}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_service_config(vision_only)


def test_pause_boundaries_and_displays(store):
    scope = Scope(DATASET, fixed=(1000, 9000), text=True, excluded_apps=("custom",), use_default_exclusions=False)
    tools = Tools(store, clock=lambda: 9000)
    bounds = {"start": iso(1000), "end": iso(9000)}
    check = lambda: None
    assert tools.timeline(scope, check, **bounds)["pause_intervals"] == []
    for at, kind, app in [(500, "paused", "Game.exe"), (3000, "resumed", None),
                          (4000, "paused", "Custom.exe"), (6000, "stopped", None),
                          (7000, "paused", "KeePass.exe")]:
        store.add_event(at, "capture_" + kind, json.dumps({
            "session": "fixture", "reason": "manual" if at == 4000 else "game", "app": app,
        }))
    store.record_frame(Image.new("RGB", (8, 8)), session="fixture", display="secondary",
                       start_ms=1000, end_ms=1100, status="done", text="clock")
    timeline = tools.timeline(scope, check, **bounds)
    for response in (tools.recent_context(scope, check), tools.activity_summary(scope, check, **bounds), timeline):
        pauses = response["pause_intervals"]
        assert pauses[0] == {"start": iso(1000), "end": iso(3000), "duration_sec": 2,
                             "reason": "game", "app": "Game.exe", "active": False}
        assert [(p["app"], p["active"]) for p in pauses[1:]] == [(None, False), (None, True)]
        assert pauses[1]["reason"] == "manual" and pauses[2]["end"] == iso(9000)
        if response is not timeline:
            assert {d["display"] for d in response["displays"]} == {"synthetic", "secondary"}
    assert timeline["items"][1]["frame_evidence"][0]["frame_only"]
    hit = tools.search(scope, check, query="clock", **bounds)["items"][0]
    evidence = tools.evidence(scope, check, record_id=hit["frame_ids"][0])
    assert hit["display"] == evidence["display"] == "secondary"
    assert hit["frame_only"] and evidence["frame_only"]
