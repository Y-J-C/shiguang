from contextlib import closing
from http.client import HTTPConnection
import json
from threading import Thread
from unittest.mock import patch

import pytest

from shiguang_engine.api.server import LocalServer
from shiguang_engine.mcp.server import Service, detect_lan_ipv4_addresses
from shiguang_engine.mcp.tools import Scope, Tools
from shiguang_engine.mcp_config import McpConfig, load_service_config, save_mcp_config
from shiguang_engine.storage.database import Storage


DATASET = "shiguang-synthetic-v1"


def _scope():
    return Scope(DATASET, fixed=(0, 5000), text=False)


def _store(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", 0, "test", 1)
    return store


def _first_lan_host():
    hosts = detect_lan_ipv4_addresses()
    return hosts[0] if hosts else None


def _get(host, port, host_header=None, headers=None):
    request_headers = {"Host": host_header or f"{host}:{port}"}
    if headers:
        request_headers.update(headers)
    with closing(HTTPConnection(host, port, timeout=3)) as connection:
        connection.request("GET", "/mcp", headers=request_headers)
        response = connection.getresponse()
        response.read()
        return response.status


def _api_call(port, token, method, path, body=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, json.loads(payload) if payload else None


def test_detect_lan_ipv4_keeps_only_ordinary_rfc1918_and_orders_addresses():
    detected = detect_lan_ipv4_addresses(
        route_source=lambda: "198.18.0.1",
        hostname_addresses=lambda: (
            "192.168.1.20", "10.0.0.5", "172.20.1.8", "10.0.0.5",
            "100.64.1.2", "169.254.10.1", "127.0.0.1", "224.0.0.1",
            "8.8.8.8", "0.0.0.0", "bad",
        ),
    )
    assert detected == ("10.0.0.5", "172.20.1.8", "192.168.1.20")


def test_service_dual_listener_keeps_loopback_and_releases_lan_on_disable(tmp_path):
    lan_host = _first_lan_host()
    if lan_host is None:
        pytest.skip("No ordinary LAN IPv4 address is available in this environment")
    store = _store(tmp_path)
    scope = _scope()
    service = Service(
        Tools(store), lambda: scope, port=0, allow_lan=True,
        lan_ip_provider=lambda: (lan_host,), bind_on_enable=True,
    )
    try:
        service.set_enabled(True)
        port = service.server.server_port
        assert service.lan_urls == [f"http://{lan_host}:{port}/mcp"]
        assert service.permits_host(f"{lan_host}:{port}")
        assert service.permits_host(lan_host)
        assert not service.permits_host("8.8.8.8")
        assert _get("127.0.0.1", port) == 401
        assert _get(lan_host, port) == 401
        assert _get(lan_host, port, host_header="outside.example") == 403

        service.set_lan_enabled(False)
        assert service.lan_urls == []
        assert _get("127.0.0.1", port) == 401
        with pytest.raises(OSError):
            _connect(lan_host, port)

        service.set_lan_enabled(True)
        assert service.lan_urls == [f"http://{lan_host}:{port}/mcp"]
        service.set_enabled(False)
        assert service.lan_urls == []
    finally:
        service.close()


def _connect(host, port):
    with closing(HTTPConnection(host, port, timeout=0.6)) as connection:
        connection.request("GET", "/mcp")
        connection.getresponse()


def test_lan_listener_never_binds_public_or_unspecified_addresses(tmp_path):
    store = _store(tmp_path)
    scope = _scope()
    service = Service(
        Tools(store), lambda: scope, port=0, allow_lan=True,
        lan_ip_provider=lambda: ("0.0.0.0", "8.8.8.8", "100.64.0.8", "198.18.0.1"),
        bind_on_enable=True,
    )
    try:
        with patch.object(service, "_bind_server", wraps=service._bind_server) as bind:
            service.set_enabled(True)
            assert [call.args[:2] for call in bind.call_args_list] == [("127.0.0.1", 0)]
        assert service.lan_urls == []
        assert service.permits_host("8.8.8.8") is False
        assert service.permits_host("0.0.0.0") is False
    finally:
        service.close()


def test_allow_lan_config_round_trips_and_defaults_false(tmp_path):
    path = tmp_path / "service-config.json"
    old = {
        "mcp": {
            "dataset": DATASET, "window_hours": 24, "text": False,
            "host": "127.0.0.1", "port": 0, "path": "/mcp",
            "allowed_hosts": [], "allow_titles": False, "allow_uia": False,
            "allow_ocr": False, "allow_ocr_lines": False, "allow_visual": False,
            "max_excerpt_chars": 800, "excluded_apps": [],
            "excluded_title_keywords": [], "redacted_keywords": [],
            "use_default_exclusions": True, "redact_sensitive": True,
        },
    }
    path.write_text(json.dumps(old), encoding="utf-8")
    assert load_service_config(path).mcp.allow_lan is False

    plain_scope = Scope(DATASET, hours=24, text=False)
    enabled = McpConfig(plain_scope, allow_lan=True)
    save_mcp_config(path, enabled)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["mcp"]["allow_lan"] is True
    assert load_service_config(path).mcp.allow_lan is True

    save_mcp_config(path, McpConfig(plain_scope, allow_lan=False))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["mcp"]["allow_lan"] is False
    assert load_service_config(path).mcp.allow_lan is False


def test_api_allow_lan_hot_toggle_and_bind_failure_keeps_loopback(tmp_path):
    lan_host = _first_lan_host()
    if lan_host is None:
        pytest.skip("No ordinary LAN IPv4 address is available in this environment")
    store = _store(tmp_path)
    scope = _scope()
    config = McpConfig(scope, port=0, path="/mcp", vault_token=False, allow_lan=False)
    service = Service(
        Tools(store), lambda: scope, port=0, bind_on_enable=True,
        lan_ip_provider=lambda: (lan_host,),
    )
    config_path = tmp_path / "service-config.json"
    with LocalServer(
        store, mcp=service, mcp_config=config, service_config_path=config_path,
    ) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            status, initial = _api_call(server.server_port, server.token, "GET", "/v1/mcp")
            assert status == 200
            assert initial["config"]["allow_lan"] is False
            assert initial["lan_urls"] == []
            assert initial["local_url"].startswith("http://127.0.0.1:")
            assert initial["local_url"].endswith("/mcp")

            status, enabled = _api_call(
                server.server_port, server.token, "PUT", "/v1/mcp", {"enabled": True},
            )
            assert status == 200 and enabled["enabled"] is True
            local_port = int(enabled["local_url"].split(":")[2].split("/")[0])
            assert enabled["url"] == f"http://127.0.0.1:{local_port}/mcp"
            assert _get("127.0.0.1", local_port) == 401

            status, lan = _api_call(
                server.server_port, server.token, "PUT", "/v1/mcp", {"allow_lan": True},
            )
            assert status == 200
            lan_url = f"http://{lan_host}:{local_port}/mcp"
            assert lan["config"]["allow_lan"] is True
            assert lan["lan_urls"] == [lan_url]
            assert lan["url"] == f"http://127.0.0.1:{local_port}/mcp"
            assert _get(lan_host, local_port) == 401
            assert json.loads(config_path.read_text(encoding="utf-8"))["mcp"]["allow_lan"] is True

            status, off = _api_call(
                server.server_port, server.token, "PUT", "/v1/mcp", {"allow_lan": False},
            )
            assert status == 200 and off["config"]["allow_lan"] is False
            assert off["lan_urls"] == []
            assert _get("127.0.0.1", local_port) == 401
            with pytest.raises(OSError):
                _connect(lan_host, local_port)

            real_bind = service._bind_server

            def fail_lan(host, port):
                if host != "127.0.0.1":
                    raise RuntimeError("port_in_use")
                return real_bind(host, port)

            with patch.object(service, "_bind_server", side_effect=fail_lan):
                status, failed = _api_call(
                    server.server_port, server.token, "PUT", "/v1/mcp", {"allow_lan": True},
                )
            assert status == 200 and failed["enabled"] is True
            assert failed["config"]["allow_lan"] is True
            assert failed["lan_urls"] == []
            assert _get("127.0.0.1", local_port) == 401
        finally:
            server.shutdown()
            worker.join()


def test_api_allow_lan_rejects_non_boolean(tmp_path):
    store = _store(tmp_path)
    scope = _scope()
    config = McpConfig(scope, port=0, path="/mcp", vault_token=False)
    service = Service(Tools(store), lambda: scope, port=0, bind_on_enable=True)
    with LocalServer(store, mcp=service, mcp_config=config) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            status, _payload = _api_call(
                server.server_port, server.token, "PUT", "/v1/mcp", {"allow_lan": "true"},
            )
            assert status == 400
        finally:
            server.shutdown()
            worker.join()
