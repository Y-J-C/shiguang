import json

import pytest
from PIL import Image

from shiguang_engine.mcp.policy import is_excluded, redact_text
from shiguang_engine.mcp.tools import HOUR_MS, Scope, Tools, iso
from shiguang_engine.storage.database import Storage

DATASET = "shiguang-synthetic-v1"


def _store(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("s", 0, "test", 1)
    storage.record_frame(
        Image.new("RGB", (40, 30)), session="s", display="d", start_ms=1000, end_ms=2000,
        app_name="Editor", window_title="Report token=abc123",
        ui_text="error stack details token=uia-secret",
        status="done", text="verification code: 654321 for phone 13800138000",
        result=json.dumps({"lines": [
            {"text": "token=ocr-secret", "score": 0.9, "box": [[0, 0], [10, 0], [10, 10], [0, 10]]},
        ]}),
    )
    storage.record_frame(
        Image.new("RGB", (40, 30)), session="s", display="d", start_ms=2000, end_ms=3000,
        app_name="1Password", window_title="Vault", ui_text="secret", text="secret", status="done",
    )
    storage.record_frame(
        Image.new("RGB", (40, 30)), session="s", display="d", start_ms=3000, end_ms=4000,
        app_name="Terminal", window_title="Bash", ui_text="pytest failed at line 9", text="pytest failed",
        status="done",
    )
    return storage


def test_policy_redacts_and_excludes():
    text, changed = redact_text(
        "Authorization: Bearer topsecret eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature "
        "sk-1234567890 ghp_abcdefghijklmnop AIzaSyA1234567890abcdef 13800138000 11010519491231002X "
        "token=abc123 验证码：123456 customword",
        ("customword",),
    )
    assert changed and "topsecret" not in text and "sk-1234567890" not in text
    assert "13800138000" not in text and "11010519491231002X" not in text
    assert "abc123" not in text and "123456" not in text and "customword" not in text
    for placeholder in ("[密钥]", "[手机号]", "[身份证]", "[验证码]", "[自定义]"):
        assert placeholder in text
    assert redact_text("plain text")[1] is False
    assert redact_text("token=abc", redact_sensitive=False) == ("token=abc", False)
    scope = Scope(DATASET, fixed=(0, 5000), text=True, excluded_apps=("CustomApp",))
    assert is_excluded({"app_name": "1Password", "window_title": "x"}, scope)
    assert is_excluded({"app_name": "X", "window_title": "用户登录页面"}, scope)
    assert is_excluded({"app_name": "CustomApp", "window_title": "x"}, scope)
    assert not is_excluded({"app_name": "Editor", "window_title": "Draft"}, scope)
    assert not is_excluded(
        {"app_name": "1Password", "window_title": "x"},
        Scope(DATASET, fixed=(0, 1), use_default_exclusions=False),
    )


def test_exclusions_and_redaction_apply_to_all_tools(tmp_path):
    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000), text=True)
    tools = Tools(store)
    data = tools.call("data_range", {}, scope, lambda: None)
    assert data["permissions"] == {"titles": True, "uia": True, "ocr": True, "ocr_lines": True, "visual": False}
    assert data["latest_observed_at"] == iso(3000)
    timeline = tools.call("timeline", {"start": iso(0), "end": iso(5000)}, scope, lambda: None)
    dumped = json.dumps(timeline, ensure_ascii=False)
    assert "Vault" not in dumped and "abc123" not in dumped and "uia-secret" not in dumped
    assert all("登录" not in json.dumps(item, ensure_ascii=False) for item in timeline["items"])
    assert all(item["foreground_app"] != "1Password" for item in timeline["items"])
    search = tools.call("search", {"query": "Vault", "start": iso(0), "end": iso(5000)}, scope, lambda: None)
    assert search["items"] == []
    evidence = tools.call("evidence", {"record_id": 1}, scope, lambda: None)
    assert "654321" not in evidence["text_excerpt"] and "13800138000" not in evidence["text_excerpt"]
    assert evidence["redacted"] is True
    with pytest.raises(ValueError):
        tools.call("evidence", {"record_id": 2}, scope, lambda: None)
    lines = tools.call("ocr_lines", {"record_id": 1}, scope, lambda: None)
    assert "ocr-secret" not in lines["items"][0]["text"]
    summary = tools.call("activity_summary", {"start": iso(0), "end": iso(5000)}, scope, lambda: None)
    assert all(item["foreground_app"] != "1Password" for item in summary["segments"])
    assert all(item["app"] != "1Password" for item in summary["applications"])


def test_fine_grained_permissions_and_evidence_modes(tmp_path):
    store = _store(tmp_path)
    tools = Tools(store)
    no_titles = Scope(DATASET, fixed=(0, 5000), allow_titles=False, allow_uia=True, allow_ocr=True)
    timeline = tools.call("timeline", {"start": iso(0), "end": iso(5000)}, no_titles, lambda: None)
    assert all(item["foreground_evidence"]["window_title"] is None for item in timeline["items"])
    ocr_only = Scope(DATASET, fixed=(0, 5000), allow_titles=False, allow_uia=False, allow_ocr=True)
    with pytest.raises(PermissionError):
        tools.call("evidence", {"record_id": 1, "source": "uia"}, ocr_only, lambda: None)
    auto = tools.call("evidence", {"record_id": 3, "source": "auto", "query": "pytest", "max_chars": 200},
                      ocr_only, lambda: None)
    assert auto["excerpt_source"] == "ocr" and auto["matched"] is True
    assert "pytest" in auto["text_excerpt"]
    with pytest.raises(PermissionError):
        tools.call("search", {"query": "pytest", "start": iso(0), "end": iso(5000)},
                   Scope(DATASET, fixed=(0, 5000)), lambda: None)
    with pytest.raises(PermissionError):
        tools.call("ocr_lines", {"record_id": 1},
                   Scope(DATASET, fixed=(0, 5000), allow_ocr=True, allow_ocr_lines=False), lambda: None)
    with pytest.raises(PermissionError):
        tools.call("visual_review", {"record_id": 1}, ocr_only, lambda: None)


def test_recent_context_and_visual_permission(tmp_path):
    store = _store(tmp_path)
    tools = Tools(store, clock=lambda: 10_000)
    scope = Scope(DATASET, fixed=(0, 10_000), text=True)
    result = tools.call("recent_context", {"minutes": 5, "max_segments": 8, "include_snippets": True},
                        scope, lambda: None)
    assert result["permissions"]["visual"] is False
    assert result["effective_end"] == iso(10_000) and result["effective_start"] == iso(0)
    assert result["latest_observed_at"] == iso(3000) and result["freshness_seconds"] == 7
    assert all(item["app"] != "1Password" for item in result["applications"])
    assert all(item["foreground_app"] != "1Password" for item in result["latest_segments"])
    assert result["recent_anchors"][0]["excerpt_source"] == "uia"
    assert "[密钥]" in result["recent_anchors"][0]["excerpt"]
    assert all(anchor["excerpt_source"] in {"uia", "ocr"} for anchor in result["recent_anchors"])
    assert {anchor["record_id"] for anchor in result["recent_anchors"]} == {1, 3}
    minimal = tools.call("recent_context", {"minutes": 5, "include_snippets": False}, scope, lambda: None)
    assert "excerpt" not in minimal["recent_anchors"][0]
    assert minimal["coverage"]["state"] in {"full", "partial", "none"}


def test_visual_review_requires_explicit_visual_permission(tmp_path):
    store = _store(tmp_path)
    called = []

    class Vision:
        def review(self, root, record, check):
            called.append(record.id)
            return "summary token=abc"

    tools = Tools(store, vision=Vision())
    with pytest.raises(PermissionError):
        tools.call("visual_review", {"record_id": 1}, Scope(DATASET, fixed=(0, 5000), text=True), lambda: None)
    assert called == []
    result = tools.call("visual_review", {"record_id": 1},
                        Scope(DATASET, fixed=(0, 5000), allow_visual=True), lambda: None)
    assert result["status"] == "ok" and "[密钥]" in result["summary"] and called == [1]


def test_config_and_service_token_and_audit(tmp_path):
    from shiguang_engine.mcp.server import Service
    from shiguang_engine.mcp_config import load_service_config, save_mcp_config

    config_path = tmp_path / "service.json"
    config_path.write_text(json.dumps({"mcp": {
        "dataset": DATASET, "window_hours": 24, "text": False,
        "allow_titles": False, "allow_uia": True, "allow_ocr": False,
        "allow_ocr_lines": False, "allow_visual": False, "max_excerpt_chars": 600,
        "excluded_apps": ["SyntheticVault"], "allowed_hosts": ["pc.tailnet.ts.net"],
        "redact_sensitive": True, "use_default_exclusions": True,
    }}), encoding="utf-8")
    parsed = load_service_config(config_path).mcp
    assert parsed.scope.effective_allow_uia is True and parsed.scope.effective_allow_ocr is False
    assert parsed.scope.excluded_apps == ("SyntheticVault",)
    save_mcp_config(config_path, parsed)
    again = load_service_config(config_path).mcp
    assert again.scope == parsed.scope

    store = _store(tmp_path / "data")
    stored = []
    service = Service(Tools(store), lambda: parsed.scope, token_provider=lambda: stored[0] if stored else None,
                      token_writer=stored.append)
    assert service.token_configured() is False
    token = service.rotate_token()
    assert len(token) >= 32 and stored == [token] and service.token_configured() is True
    grant = service.authorize() if service.set_enabled(True) is None else None
    service.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "recent_context", "arguments": {"minutes": 5},
    }}, grant)
    service.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "evidence", "arguments": {"record_id": 999},
    }}, grant)
    audit = service.recent_calls()
    assert audit[-1]["status"] == "error" and audit[-1]["error_code"] == "invalid_parameters"
    assert "minutes" not in json.dumps(audit) and token not in json.dumps(audit)
    service.close()


def test_api_mcp_config_update_and_token_rotation(tmp_path):
    import threading
    from http.client import HTTPConnection
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp.server import Service
    from shiguang_engine.mcp_config import McpConfig

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000), text=False, allow_titles=False, allow_uia=False,
                  allow_ocr=False, allow_ocr_lines=False, allow_visual=False)
    config = McpConfig(scope=scope, port=0, path="/mcp", vault_token=False)
    stored = []
    service = Service(
        Tools(store), lambda: scope, token_provider=lambda: stored[0] if stored else None,
        token_writer=stored.append, bind_on_enable=True,
    )
    config_path = tmp_path / "service-config.json"
    with LocalServer(store, mcp=service, mcp_config=config, service_config_path=config_path) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            def call(method, path, body=None):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    headers = {"Authorization": f"Bearer {server.token}", "Content-Type": "application/json"}
                    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
                    response = conn.getresponse()
                    payload = response.read()
                    return response.status, json.loads(payload) if payload else None
                finally:
                    conn.close()

            status, state = call("GET", "/v1/mcp")
            assert status == 200 and state["enabled"] is False and state["token_configured"] is False
            assert state["config"]["allow_titles"] is False and state["recent_calls"] == []
            status, rotated = call("POST", "/v1/mcp/token/rotate", {})
            assert status == 200 and rotated["token_configured"] is True and len(rotated["token"]) >= 32
            assert stored == [rotated["token"]] and rotated["token"] not in json.dumps(call("GET", "/v1/mcp")[1])
            status, updated = call("PUT", "/v1/mcp", {
                "enabled": True, "window_hours": 6, "allow_titles": True, "allow_ocr": True,
                "excluded_apps": ["SyntheticVault"], "allowed_hosts": ["pc.tailnet.ts.net"],
            })
            assert status == 200 and updated["enabled"] is True and updated["url"]
            assert updated["config"]["window_hours"] == 6 and updated["config"]["allow_ocr"] is True
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["mcp"]["allow_titles"] is True and saved["mcp"]["excluded_apps"] == ["SyntheticVault"]
            assert rotated["token"] not in config_path.read_text(encoding="utf-8")
            status, denied = call("PUT", "/v1/mcp", {"allow_visual": True, "port": 99999})
            assert status == 400
            status, disabled = call("PUT", "/v1/mcp", {"enabled": False})
            assert status == 200 and disabled["enabled"] is False and disabled["url"] is None
        finally:
            server.shutdown()
            thread.join()


def test_service_token_state_and_idempotent_ensure_token(tmp_path):
    from shiguang_engine.mcp.server import Service

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000))
    stored = []
    service = Service(
        Tools(store), lambda: scope,
        token_provider=lambda: stored[0] if stored else None,
        token_writer=stored.append,
    )
    assert service.token_state() == "missing"
    token = service.ensure_token()
    assert isinstance(token, str) and len(token) >= 32
    assert stored == [token]
    assert service.token_state() == "configured"
    assert service.ensure_token() is None
    assert stored == [token]

    missing_by_error = Service(
        Tools(store), lambda: scope,
        token_provider=lambda: (_ for _ in ()).throw(PermissionError("Missing MCP token")),
        token_writer=stored.append,
    )
    assert missing_by_error.token_state() == "missing"

    unavailable_writes = []
    unavailable = Service(
        Tools(store), lambda: scope,
        token_provider=lambda: (_ for _ in ()).throw(OSError("vault read failed")),
        token_writer=unavailable_writes.append,
    )
    assert unavailable.token_state() == "unavailable"
    with pytest.raises(RuntimeError, match="vault_unavailable"):
        unavailable.ensure_token()
    assert unavailable_writes == []


def test_api_mcp_first_enable_generates_one_time_token_without_overwriting(tmp_path):
    import threading
    from http.client import HTTPConnection
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp.server import Service
    from shiguang_engine.mcp_config import McpConfig

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000), text=False)
    config = McpConfig(scope=scope, port=0, path="/mcp", vault_token=True)
    stored = []
    service = Service(
        Tools(store), lambda: scope,
        token_provider=lambda: stored[0] if stored else None,
        token_writer=stored.append,
        bind_on_enable=True,
    )
    config_path = tmp_path / "service-config.json"
    with LocalServer(store, mcp=service, mcp_config=config, service_config_path=config_path) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            def call(method, path, body=None):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    headers = {"Authorization": f"Bearer {server.token}", "Content-Type": "application/json"}
                    conn.request(method, path, json.dumps(body) if body is not None else None, headers)
                    response = conn.getresponse()
                    payload = response.read()
                    return response.status, json.loads(payload) if payload else None
                finally:
                    conn.close()

            status, initial = call("GET", "/v1/mcp")
            assert status == 200
            assert initial["enabled"] is False
            assert initial["token_configured"] is False
            assert initial["token_state"] == "missing"
            assert "generated_token" not in initial

            status, enabled = call("PUT", "/v1/mcp", {"enabled": True})
            assert status == 200 and enabled["enabled"] is True
            generated = enabled.pop("generated_token")
            assert len(generated) >= 32 and stored == [generated]
            assert enabled["token_configured"] is True and enabled["token_state"] == "configured"
            assert generated not in json.dumps(call("GET", "/v1/mcp")[1])
            assert generated not in config_path.read_text(encoding="utf-8")

            assert call("PUT", "/v1/mcp", {"enabled": False})[0] == 200
            status, again = call("PUT", "/v1/mcp", {"enabled": True})
            assert status == 200 and again["enabled"] is True
            assert "generated_token" not in again
            assert stored == [generated]
        finally:
            server.shutdown()
            thread.join()


def test_api_mcp_reports_vault_unavailable_without_overwriting_token(tmp_path):
    import threading
    from http.client import HTTPConnection
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp.server import Service
    from shiguang_engine.mcp_config import McpConfig

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000))
    config = McpConfig(scope=scope, port=0, path="/mcp", vault_token=True)
    writes = []
    service = Service(
        Tools(store), lambda: scope,
        token_provider=lambda: (_ for _ in ()).throw(OSError("vault read failed")),
        token_writer=writes.append,
        bind_on_enable=True,
    )
    with LocalServer(store, mcp=service, mcp_config=config) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                headers = {"Authorization": f"Bearer {server.token}", "Content-Type": "application/json"}
                conn.request("PUT", "/v1/mcp", json.dumps({"enabled": True}), headers)
                response = conn.getresponse()
                payload = json.loads(response.read())
                assert response.status == 503 and payload["code"] == "vault_unavailable"
                assert writes == []
                assert service.enabled is False
            finally:
                conn.close()
        finally:
            server.shutdown()
            thread.join()


def test_api_mcp_reports_port_in_use(tmp_path):
    import socket
    import threading
    from http.client import HTTPConnection
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp.server import Service
    from shiguang_engine.mcp_config import McpConfig

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000))
    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupied.bind(("127.0.0.1", 0))
    occupied.listen(1)
    port = occupied.getsockname()[1]
    service = Service(Tools(store), lambda: scope, bind_on_enable=True)
    config = McpConfig(scope=scope, port=port, path="/mcp", vault_token=False)
    try:
        with LocalServer(store, mcp=service, mcp_config=config) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    headers = {"Authorization": f"Bearer {server.token}", "Content-Type": "application/json"}
                    conn.request("PUT", "/v1/mcp", json.dumps({"enabled": True}), headers)
                    response = conn.getresponse()
                    payload = json.loads(response.read())
                    assert response.status == 503 and payload["code"] == "port_in_use"
                finally:
                    conn.close()
            finally:
                server.shutdown()
                thread.join()
    finally:
        occupied.close()


def test_mcp_delete_and_get_405_allow_post(tmp_path):
    import threading
    from http.client import HTTPConnection
    from shiguang_engine.mcp.server import Service

    store = _store(tmp_path)
    scope = Scope(DATASET, fixed=(0, 5000), text=True)
    service = Service(Tools(store), lambda: scope, bind_on_enable=True)
    service.set_enabled(True)
    port = service.server.server_port
    try:
        for method in ("DELETE", "GET"):
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, "/mcp", headers={"Authorization": "Bearer " + service.token})
                response = conn.getresponse()
                response.read()
                assert response.status == 405 and response.getheader("Allow") == "POST"
            finally:
                conn.close()
    finally:
        service.close()
