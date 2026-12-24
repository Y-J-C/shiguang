from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import ssl
from threading import Thread
from unittest.mock import patch

import pytest
from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.mcp.agents import SERVICE
from shiguang_engine.mcp.server import Service, bind_error, probe_mcp
from shiguang_engine.mcp.tools import HOUR_MS, Scope, Tools, iso
from shiguang_engine.mcp_config import McpConfig
from shiguang_engine.storage.database import Storage


class Vault:
    def __init__(self):
        self.data = {}

    def get(self, service, account):
        return self.data.get((service, account))

    def set(self, service, account, value):
        self.data[service, account] = value

    def delete(self, service, account):
        self.data.pop((service, account), None)


def request(port, token, method, path, body=None, headers=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        merged = {"Authorization": "Bearer " + token}
        if body is not None:
            merged["Content-Type"] = "application/json"
        merged.update(headers or {})
        conn.request(method, path, None if body is None else json.dumps(body), merged)
        response = conn.getresponse()
        raw = response.read()
        payload = json.loads(raw) if raw and "application/json" in (response.getheader("Content-Type") or "") else raw
        return response.status, payload


def mcp_rpc(port, token, method, path="/mcp", body=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        merged = {"Content-Type": "application/json", **headers}
        conn.request("POST", path, json.dumps(body or {}), merged)
        response = conn.getresponse()
        raw = response.read()
        return response.status, raw


def free_port():
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def occupied_port():
    socket_ = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    socket_.bind(("127.0.0.1", 0))
    socket_.listen(1)
    return socket_, socket_.getsockname()[1]


def make_store(tmp_path, *, with_records=True):
    store = Storage(tmp_path)
    now = 200 * HOUR_MS
    if with_records:
        store.add_session("synthetic", now - 60_000, "test", 1)
        store.record_frame(
            Image.new("RGB", (8, 8)), session="synthetic", display="fixture",
            start_ms=now - 60_000, end_ms=now - 59_000, app_name="Editor",
            window_title="Notes - Editor", status="done",
        )
    return store, now


def start_api(store, **kwargs):
    api = LocalServer(store, **kwargs)
    worker = Thread(target=api.serve_forever, daemon=True)
    worker.start()
    return api, worker


def stop_api(api, worker):
    api.shutdown()
    worker.join()


def test_bind_error_maps_occupied_and_forbidden_windows_codes():
    assert str(bind_error(OSError(10048, "in use"))) == "port_in_use"
    assert str(bind_error(OSError(10048, "in use", None, 10048))) == "port_in_use"
    assert str(bind_error(OSError(13, "denied", None, 10013))) == "port_forbidden"
    assert bind_error(OSError(2, "missing")) is None


def test_mcp_port_switch_binds_candidate_and_releases_old_listener(tmp_path):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=24, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    config_path = tmp_path / "service-config.json"
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
        service_config_path=config_path,
    )
    try:
        status, enabled = request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})
        assert status == 200 and enabled["enabled"] is True
        old_port = service.server.server_port
        target = free_port()
        status, updated = request(api.server_port, api.token, "PUT", "/v1/mcp", {"port": target})
        assert status == 200 and updated["config"]["port"] == target
        assert updated["url"] == f"http://127.0.0.1:{target}/mcp"
        assert service.server.server_port == target
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["mcp"]["port"] == target
        code, raw = mcp_rpc(target, service.token, "initialize", body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert code == 200 and b"serverInfo" in raw
        with pytest.raises(OSError):
            with closing(socket.create_connection(("127.0.0.1", old_port), timeout=1)):
                pass
    finally:
        stop_api(api, worker)


def test_mcp_port_switch_conflict_keeps_old_listener_and_config(tmp_path):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=24, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    config_path = tmp_path / "service-config.json"
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
        service_config_path=config_path,
    )
    blocker, busy_port = occupied_port()
    try:
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        old_port = service.server.server_port
        old_url = service.url
        before = config_path.read_text(encoding="utf-8")
        status, payload = request(api.server_port, api.token, "PUT", "/v1/mcp", {"port": busy_port})
        assert status == 503 and payload["code"] == "port_in_use"
        assert "可改用其他端口" in payload["message"]
        assert service.server.server_port == old_port and service.url == old_url
        assert config_path.read_text(encoding="utf-8") == before
        status, state = request(api.server_port, api.token, "GET", "/v1/mcp")
        assert status == 200 and state["enabled"] is True and state["url"] == old_url
        assert state["config"]["port"] == 0
        code, raw = mcp_rpc(old_port, service.token, "initialize", body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert code == 200 and b"serverInfo" in raw
        with socket.create_connection(("127.0.0.1", busy_port), timeout=2):
            pass
    finally:
        stop_api(api, worker)
        blocker.close()


@pytest.mark.parametrize(("error", "code", "needle"), [
    (OSError(10048, "in use", None, 10048), "port_in_use", "可改用其他端口"),
    (OSError(13, "denied", None, 10013), "port_forbidden", "系统保留或权限受限"),
])
def test_api_mcp_port_switch_maps_10048_and_10013(tmp_path, error, code, needle):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=24, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    config_path = tmp_path / "service-config.json"
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
        service_config_path=config_path,
    )
    try:
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        old_port = service.server.server_port
        before = config_path.read_text(encoding="utf-8")
        with patch("shiguang_engine.mcp.server._Server", side_effect=error):
            status, payload = request(api.server_port, api.token, "PUT", "/v1/mcp", {"port": 19456})
        assert status == 503 and payload["code"] == code
        assert needle in payload["message"]
        assert service.server.server_port == old_port
        assert config_path.read_text(encoding="utf-8") == before
        code_status, raw = mcp_rpc(old_port, service.token, "initialize", body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert code_status == 200 and b"serverInfo" in raw
    finally:
        stop_api(api, worker)


@pytest.mark.parametrize("port", [80, 443, 1023, 65536, -1, True, "8765"])
def test_api_mcp_rejects_ports_outside_fixed_range(tmp_path, port):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=24, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
    )
    try:
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        status, _ = request(api.server_port, api.token, "PUT", "/v1/mcp", {"port": port})
        assert status == 400
    finally:
        stop_api(api, worker)


def test_api_mcp_allows_port_zero_for_internal_tests(tmp_path):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=24, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
    )
    try:
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        status, payload = request(api.server_port, api.token, "PUT", "/v1/mcp", {"port": 0})
        assert status == 200 and payload["config"]["port"] == 0 and payload["enabled"] is True
        assert service.server is not None and service.server.server_port > 0
    finally:
        stop_api(api, worker)


class FakeMcpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, status_for):
        self.status_for = status_for
        super().__init__(("127.0.0.1", 0), FakeMcpHandler)


class FakeMcpHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _handle(self):
        length = self.headers.get("Content-Length")
        if length and length.isdecimal() and int(length) > 0:
            self.rfile.read(int(length))
        status = self.server.status_for(self.command)
        body = b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_GET = do_POST = _handle


def start_fake(status_for):
    fake = FakeMcpServer(status_for)
    worker = Thread(target=fake.serve_forever, daemon=True)
    worker.start()
    return fake, worker


@pytest.mark.parametrize(("status_for", "expected_code", "needle"), [
    (lambda method: 401, "unauthorized", "密钥无效或已被撤销"),
    (lambda method: 403, "forbidden", "没有权限"),
    (lambda method: 404, "not_found", "地址或代理路径不正确"),
    (lambda method: 502, "bad_gateway", "转发服务暂时无法连接"),
    (lambda method: 405, "method_not_allowed", "POST"),
    (lambda method: 405 if method == "GET" else 401, "unauthorized", "密钥无效或已被撤销"),
])
def test_diagnose_classifies_proxy_and_auth_failures(tmp_path, status_for, expected_code, needle):
    store, _ = make_store(tmp_path, with_records=False)
    api, worker = start_api(store)
    fake, fake_worker = start_fake(status_for)
    try:
        url = f"http://127.0.0.1:{fake.server_port}/mcp"
        status, result = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {"url": url})
        assert status == 200
        assert result["ok"] is False and result["error_code"] == expected_code
        assert needle in result["conclusion"]
        assert [step["id"] for step in result["steps"]] == [
            "listener", "initialize", "tools_list", "data_range", "recent_context",
        ]
        if status_for("GET") == 405:
            listener = result["steps"][0]
            assert listener["status"] == "ok" and "405" in listener["detail"]
    finally:
        stop_api(api, worker)
        fake.shutdown()
        fake.server_close()
        fake_worker.join()


def test_diagnose_tls_timeout_and_ssrf_rejections(tmp_path):
    store, _ = make_store(tmp_path, with_records=False)
    api, worker = start_api(store)
    try:
        status, payload = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {
            "url": "https://example.com/mcp",
        })
        assert status == 400 and "允许列表" in payload["message"]
        assert request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {
            "url": "http://example.com/mcp",
        })[0] == 400
        assert request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {
            "url": "https://user:secret@example.com/mcp",
        })[0] == 400
        assert request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {
            "url": "ftp://127.0.0.1/mcp",
        })[0] == 400
    finally:
        stop_api(api, worker)

    with patch("shiguang_engine.mcp.server._open_diagnostic_connection", side_effect=ssl.SSLError("bad cert")):
        result = probe_mcp("https://pc.tailnet.ts.net/mcp", "synthetic-token")
    assert result["ok"] is False and result["error_code"] == "tls_error"
    assert "证书" in result["conclusion"]

    silent = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    try:
        port = silent.getsockname()[1]
        result = probe_mcp(f"http://127.0.0.1:{port}/mcp", timeout=0.2)
        assert result["ok"] is False and result["error_code"] == "timeout"
        assert "超时" in result["conclusion"]
    finally:
        silent.close()


def test_diagnose_local_real_protocol_uses_vault_credentials_without_leaking(tmp_path):
    store, now = make_store(tmp_path, with_records=True)
    vault = Vault()
    scope = Scope(
        "shiguang-synthetic-v1", hours=6, text=False, allow_titles=True,
        allow_uia=False, allow_ocr=False, allow_ocr_lines=False, allow_visual=False,
    )
    service = Service(
        Tools(store, clock=lambda: now), lambda: scope, vault=vault,
        token_provider=lambda: vault.get(SERVICE, "default"),
    )
    config_path = tmp_path / "service-config.json"
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=True),
        service_config_path=config_path,
    )
    try:
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        status, created = request(api.server_port, api.token, "POST", "/v1/mcp/agents", {"display_name": "Muse"})
        assert status == 200
        token = created["token"]
        status, result = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {})
        assert status == 200 and result["ok"] is True
        assert result["url"].endswith("/mcp")
        assert result["error_code"] is None
        steps = {step["id"]: step for step in result["steps"]}
        assert steps["listener"]["status"] == "ok" and "GET 返回 405" in steps["listener"]["detail"]
        assert steps["initialize"]["status"] == "ok" and "shiguang" in steps["initialize"]["detail"]
        assert steps["tools_list"]["status"] == "ok"
        assert steps["data_range"]["status"] == "ok"
        assert steps["recent_context"]["status"] == "ok"
        assert "连接正常" in result["conclusion"]
        assert token not in json.dumps(result)

        status, scoped = request(
            api.server_port, api.token, "POST", "/v1/mcp/diagnose", {"agent_id": created["agent_id"]},
        )
        assert status == 200 and scoped["ok"] is True
        assert token not in json.dumps(scoped)

        assert request(api.server_port, api.token, "POST", "/v1/mcp/agents/%s/revoke" % created["agent_id"], {})[0] == 200
        assert request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {"agent_id": created["agent_id"]})[0] == 404
        assert request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {"agent_id": "unknown"})[0] == 404
    finally:
        stop_api(api, worker)


def test_diagnose_empty_records_and_disabled_service(tmp_path):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=6, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope, bind_on_enable=True)
    api, worker = start_api(
        store, mcp=service, mcp_config=McpConfig(scope, port=0, vault_token=False),
    )
    try:
        status, disabled = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {})
        assert status == 200 and disabled["ok"] is False and disabled["error_code"] == "not_enabled"
        assert "尚未开启" in disabled["conclusion"]
        assert request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})[0] == 200
        status, result = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {})
        assert status == 200 and result["ok"] is True
        assert "暂无记录" in result["conclusion"]
        assert service.token not in json.dumps(result)
    finally:
        stop_api(api, worker)


def test_diagnose_allowlisted_https_host_uses_backend_token(tmp_path):
    store, now = make_store(tmp_path, with_records=False)
    scope = Scope("shiguang-synthetic-v1", hours=6, text=False)
    service = Service(Tools(store, clock=lambda: now), lambda: scope)
    config = McpConfig(scope, allowed_hosts=("pc.tailnet.ts.net",), vault_token=False)
    api, worker = start_api(store, mcp=service, mcp_config=config)
    try:
        with patch("shiguang_engine.api.server.probe_mcp") as probe:
            probe.return_value = {
                "ok": True, "url": "https://pc.tailnet.ts.net/mcp", "steps": [],
                "conclusion": "连接正常", "error_code": None,
            }
            status, result = request(api.server_port, api.token, "POST", "/v1/mcp/diagnose", {
                "url": "https://pc.tailnet.ts.net/mcp",
            })
        assert status == 200 and result["ok"] is True
        probe.assert_called_once_with("https://pc.tailnet.ts.net/mcp", service.token)
        assert service.token not in json.dumps(result)
    finally:
        stop_api(api, worker)
