from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from time import time_ns
from urllib.parse import urlsplit
from unittest.mock import Mock

import pytest

from shiguang_engine import __main__
from shiguang_engine.capture.pipeline import CapturePipeline


FAKE_CAPTURE_LAUNCHER = """\
import os

from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.contracts import CaptureState


class FakeCapture:
    def __init__(self):
        self.state = CaptureState("stopped")
        self.filters = []

    def set_display_filter(self, display_mode, selected_displays=()):
        self.filters.append((display_mode, tuple(selected_displays)))

    def start(self):
        if os.environ.get("SHIGUANG_TEST_FAIL_CAPTURE_START") == "1":
            raise OSError("injected display failure")
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")


CapturePipeline.windows = staticmethod(lambda storage, **kwargs: FakeCapture())

from shiguang_engine.__main__ import main

main()
"""

MANUAL_PAUSE_CAPTURE_LAUNCHER = """\
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.contracts import CaptureState


class FakeCapture:
    def __init__(self):
        self.state = CaptureState("stopped")
        self.restored = []

    def set_display_filter(self, *_args, **_kwargs):
        pass

    def set_game_mode(self, *_args, **_kwargs):
        pass

    def start(self):
        self.state = CaptureState("running")

    def stop(self):
        self.state = CaptureState("stopped")

    def pause(self, _duration_minutes=None):
        self.state = CaptureState("running", paused=True, pause_reason="manual")
        return self.state

    def resume(self):
        self.state = CaptureState("running")
        return self.state

    def restore_manual_pause(self, until_ms=None):
        self.restored.append(until_ms)
        self.state = CaptureState("running", paused=True, pause_reason="manual")
        return True


CapturePipeline.windows = staticmethod(lambda storage, **kwargs: FakeCapture())

from shiguang_engine.__main__ import main

main()
"""


MISSING_TOKEN_LAUNCHER = """\
from shiguang_engine.credentials import WindowsVault

WindowsVault.get = lambda self, service, account: None

from shiguang_engine.__main__ import main

main()
"""


def _write_launcher(tmp_path, name, source):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def _start_managed(tmp_path, config, *, launcher=None, enable_capture=False, extra_env=None):
    source = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": str(source), **(extra_env or {})}
    command = [sys.executable, str(launcher)] if launcher is not None else [sys.executable, "-m", "shiguang_engine"]
    command += [
        "serve", "--managed", "--data-dir", str(tmp_path / "data"),
        "--service-config", str(config),
    ]
    if enable_capture:
        command.append("--enable-capture")
    return subprocess.Popen(
        command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _read_handshake(child):
    line = child.stdout.readline()
    if not line:
        error = child.stderr.read().decode("utf-8", errors="replace")
        raise AssertionError(f"managed engine exited before handshake: {error}")
    return json.loads(line)


def _request_json(handshake, method, path, body=None):
    address = urlsplit(handshake["url"])
    connection = HTTPConnection(address.hostname, address.port, timeout=5)
    try:
        headers = {"Authorization": "Bearer " + handshake["token"]}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, json.loads(payload) if payload else None
    finally:
        connection.close()


def _stop_managed(child):
    try:
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        assert child.stderr.read() == b""
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.parametrize("pid", ["0", "-1", "1.5", "invalid"])
def test_serve_rejects_invalid_exclude_pid(tmp_path, monkeypatch, capsys, pid):
    monkeypatch.setattr(sys, "argv", ["shiguang_engine", "serve", "--data-dir", str(tmp_path), "--exclude-pid", pid])
    with pytest.raises(SystemExit) as error:
        __main__.main()
    assert error.value.code == 2
    assert "--exclude-pid: PID must be a positive integer" in capsys.readouterr().err


def test_serve_forwards_repeated_exclude_pids(tmp_path, monkeypatch):
    from shiguang_engine.api.server import LocalServer

    capture = Mock()
    monkeypatch.setattr(CapturePipeline, "windows", capture)
    def inspect_factory(storage, *, capture_factory, **kwargs):
        capture_factory()
        raise SystemExit(0)

    monkeypatch.setattr(LocalServer, "__init__", lambda self, *args, **kwargs: inspect_factory(*args, **kwargs))
    monkeypatch.setattr(sys, "argv", [
        "shiguang_engine", "serve", "--managed", "--enable-capture", "--data-dir", str(tmp_path),
        "--exclude-pid", "123", "--exclude-pid", "456", "--exclude-pid", "123",
    ])
    with pytest.raises(SystemExit) as error:
        __main__.main()
    assert error.value.code == 0
    assert capture.call_args.kwargs["excluded_pids"] == frozenset({123, 456})


def test_serve_loads_capture_config_and_display_enumerator(tmp_path, monkeypatch):
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp_config import CaptureConfig

    config = tmp_path / "service.json"
    config.write_text(json.dumps({
        "capture": {"display_mode": "selected", "selected_displays": ["\\\\.\\DISPLAY2"]},
    }), encoding="utf-8")
    captured = {}

    def inspect_server(storage, *, capture_config, display_enumerator, **kwargs):
        captured.update(
            storage=storage, capture_config=capture_config,
            display_enumerator=display_enumerator, **kwargs,
        )
        raise SystemExit(0)

    monkeypatch.setattr(LocalServer, "__init__", lambda self, *args, **kwargs: inspect_server(*args, **kwargs))
    monkeypatch.setattr(sys, "argv", [
        "shiguang_engine", "serve", "--managed", "--enable-capture",
        "--data-dir", str(tmp_path / "data"), "--service-config", str(config),
    ])
    with pytest.raises(SystemExit) as error:
        __main__.main()
    assert error.value.code == 0
    assert captured["capture_config"] == CaptureConfig("selected", ("\\\\.\\DISPLAY2",))
    assert callable(captured["display_enumerator"])


def test_serve_injects_capture_game_mode_config(tmp_path, monkeypatch):
    from shiguang_engine.api.server import LocalServer

    config = tmp_path / "service.json"
    config.write_text(json.dumps({
        "capture": {
            "display_mode": "all",
            "selected_displays": [],
            "enabled": False,
            "game_mode_enabled": False,
            "game_mode_apps": ["cs2.exe", "cs2"],
        },
    }), encoding="utf-8")
    capture = Mock()
    monkeypatch.setattr(CapturePipeline, "windows", capture)

    def inspect_factory(storage, *, capture_factory, **kwargs):
        capture_factory()
        raise SystemExit(0)

    monkeypatch.setattr(LocalServer, "__init__", lambda self, *args, **kwargs: inspect_factory(*args, **kwargs))
    monkeypatch.setattr(sys, "argv", [
        "shiguang_engine", "serve", "--managed", "--enable-capture",
        "--data-dir", str(tmp_path / "data"), "--service-config", str(config),
    ])
    with pytest.raises(SystemExit) as error:
        __main__.main()
    assert error.value.code == 0
    assert capture.call_args.kwargs["game_mode_enabled"] is False
    assert capture.call_args.kwargs["game_mode_apps"] == ("cs2.exe", "cs2")


def test_serve_capture_only_config_still_builds_default_mcp_service(tmp_path, monkeypatch):
    from shiguang_engine.api.server import LocalServer
    from shiguang_engine.mcp_config import CaptureConfig

    config = tmp_path / "service.json"
    config.write_text(json.dumps({
        "capture": {"display_mode": "selected", "selected_displays": ["\\\\.\\DISPLAY2"], "enabled": False},
    }), encoding="utf-8")
    captured = {}

    def inspect_server(storage, *, mcp, mcp_config, capture_config, **kwargs):
        captured.update(mcp=mcp, mcp_config=mcp_config, capture_config=capture_config, **kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(LocalServer, "__init__", lambda self, *args, **kwargs: inspect_server(*args, **kwargs))
    monkeypatch.setattr(sys, "argv", [
        "shiguang_engine", "serve", "--managed", "--enable-capture",
        "--data-dir", str(tmp_path / "data"), "--service-config", str(config),
    ])
    with pytest.raises(SystemExit) as error:
        __main__.main()
    assert error.value.code == 0
    assert captured["mcp"] is not None
    assert captured["mcp_config"] is not None
    assert captured["mcp_config"].scope.dataset == "shiguang-local-capture-v1"
    assert captured["capture_config"] == CaptureConfig(
        "selected", ("\\\\.\\DISPLAY2",), False,
    )


def test_managed_engine_exits_on_eof(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": str(source)}
    with subprocess.Popen(
        [sys.executable, "-m", "shiguang_engine", "serve", "--managed",
         "--data-dir", str(tmp_path)],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as child:
        try:
            handshake = json.loads(child.stdout.readline())
            address = urlsplit(handshake["url"])
            with_connection = HTTPConnection(address.hostname, address.port, timeout=3)
            try:
                with_connection.request(
                    "GET", "/v1/health",
                    headers={"Authorization": "Bearer " + handshake["token"],
                             "Origin": "http://tauri.localhost"},
                )
                response = with_connection.getresponse()
                assert response.status == 200
                assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
                response.read()
            finally:
                with_connection.close()
            child.stdin.close()
            assert child.wait(timeout=5) == 0
            assert child.stdout.read() == b""
            assert child.stderr.read() == b""
        finally:
            if child.poll() is None:
                child.kill()


def test_service_config_validation_and_managed_mcp(tmp_path):
    cfg = tmp_path / "service.json"
    cfg.write_text(json.dumps({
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

    source = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": str(source)}
    with subprocess.Popen(
        [sys.executable, "-m", "shiguang_engine", "serve", "--managed",
         "--data-dir", str(tmp_path / "data"), "--service-config", str(cfg)],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as child:
        try:
            handshake = json.loads(child.stdout.readline())
            assert set(handshake) == {"url", "token"}
            address = urlsplit(handshake["url"])
            conn = HTTPConnection(address.hostname, address.port, timeout=3)
            try:
                headers = {"Authorization": "Bearer " + handshake["token"], "Content-Type": "application/json"}
                conn.request("GET", "/v1/mcp", headers=headers)
                state = json.loads(conn.getresponse().read())
                assert state["enabled"] is False and state["url"] is None
                assert state["recent_calls"] == []
                conn.request("PUT", "/v1/mcp", json.dumps({"enabled": True}), headers=headers)
                assert json.loads(conn.getresponse().read())["enabled"] is True
                conn.request("PUT", "/v1/mcp", json.dumps({"enabled": False}), headers=headers)
                disabled = json.loads(conn.getresponse().read())
                assert disabled["enabled"] is False and disabled["url"] is None
            finally:
                conn.close()
            child.stdin.close()
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.kill()


def test_vault_set_cli_does_not_echo_secret(monkeypatch, capsys):
    from shiguang_engine.credentials import WindowsVault

    stored = []
    monkeypatch.setattr(WindowsVault, "set", lambda self, service, account, secret: stored.append((service, account, secret)))
    monkeypatch.setattr(sys, "stdin", StringIO("super-secret-value\n"))
    monkeypatch.setattr(sys, "argv", [
        "shiguang_engine", "vault-set", "--service", "Shiguang.Vision",
        "--vision-endpoint", "http://172.29.17.33:18086/v1/chat/completions",
    ])
    __main__.main()
    output = capsys.readouterr().out
    assert "super-secret-value" not in output
    payload = json.loads(output)
    assert payload["stored"] is True and payload["service"] == "Shiguang.Vision"
    assert stored[0][0] == "Shiguang.Vision" and stored[0][2] == "super-secret-value"


def test_managed_engine_restores_mcp_access_after_restart(tmp_path):
    config = tmp_path / "service-config.json"
    mcp_section = {
        "dataset": "shiguang-synthetic-v1",
        "window_hours": 24,
        "text": False,
        "host": "127.0.0.1",
        "port": 0,
        "path": "/mcp",
        "allowed_hosts": [],
        "vault_token": False,
        "enabled": False,
    }
    config.write_text(json.dumps({
        "mcp": mcp_section,
        "capture": {"display_mode": "selected", "selected_displays": ["\\\\.\\DISPLAY2"], "enabled": False},
    }), encoding="utf-8")

    first = _start_managed(tmp_path, config)
    try:
        handshake = _read_handshake(first)
        status, initial = _request_json(handshake, "GET", "/v1/mcp")
        assert status == 200 and initial["enabled"] is False
        status, enabled = _request_json(handshake, "PUT", "/v1/mcp", {"enabled": True})
        assert status == 200 and enabled["enabled"] is True and enabled["url"]
    finally:
        _stop_managed(first)

    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["mcp"]["enabled"] is True
    assert saved["capture"] == {
        "display_mode": "selected", "selected_displays": ["\\\\.\\DISPLAY2"], "enabled": False,
    }

    second = _start_managed(tmp_path, config)
    try:
        handshake = _read_handshake(second)
        status, restored = _request_json(handshake, "GET", "/v1/mcp")
        assert status == 200 and restored["enabled"] is True
        assert restored["url"] and restored.get("restore_error") is None
        address = urlsplit(restored["url"])
        with socket.create_connection((address.hostname, address.port), timeout=2):
            pass
    finally:
        _stop_managed(second)

    assert json.loads(config.read_text(encoding="utf-8"))["mcp"]["enabled"] is True


def test_managed_engine_mcp_restore_port_conflict_is_nonfatal_and_preserves_config(tmp_path):
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    port = busy.getsockname()[1]
    config = tmp_path / "service-config.json"
    mcp_section = {
        "dataset": "shiguang-synthetic-v1",
        "window_hours": 12,
        "text": True,
        "host": "127.0.0.1",
        "port": port,
        "path": "/mcp",
        "allowed_hosts": [],
        "vault_token": False,
        "enabled": True,
    }
    config.write_text(json.dumps({
        "mcp": mcp_section,
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": True},
    }), encoding="utf-8")
    child = _start_managed(tmp_path, config)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/mcp")
        assert status == 200
        assert payload["enabled"] is False and payload["url"] is None
        assert payload["restore_error"] == "port_in_use"
        assert json.loads(config.read_text(encoding="utf-8")) == {
            "mcp": mcp_section,
            "capture": {"display_mode": "all", "selected_displays": [], "enabled": True},
        }
    finally:
        _stop_managed(child)
        busy.close()


def test_managed_engine_mcp_restore_missing_token_is_nonfatal_and_preserves_config(tmp_path):
    launcher = _write_launcher(tmp_path, "missing_token_launcher.py", MISSING_TOKEN_LAUNCHER)
    config = tmp_path / "service-config.json"
    mcp_section = {
        "dataset": "shiguang-synthetic-v1",
        "window_hours": 24,
        "text": False,
        "host": "127.0.0.1",
        "port": 0,
        "path": "/mcp",
        "allowed_hosts": [],
        "vault_token": True,
        "enabled": True,
    }
    config.write_text(json.dumps({"mcp": mcp_section}), encoding="utf-8")
    child = _start_managed(tmp_path, config, launcher=launcher)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/mcp")
        assert status == 200
        assert payload["enabled"] is False and payload["url"] is None
        assert payload["token_state"] == "missing"
        assert payload["restore_error"] == "missing_token"
        assert json.loads(config.read_text(encoding="utf-8")) == {"mcp": mcp_section}
    finally:
        _stop_managed(child)


def test_managed_engine_restores_capture_and_shutdown_preserves_preference(tmp_path):
    launcher = _write_launcher(tmp_path, "capture_launcher.py", FAKE_CAPTURE_LAUNCHER)
    config = tmp_path / "service-config.json"
    original = {
        "mcp": {
            "dataset": "shiguang-synthetic-v1", "window_hours": 24, "text": False,
            "host": "127.0.0.1", "port": 0, "path": "/mcp", "allowed_hosts": [],
            "vault_token": False, "enabled": False,
        },
        "capture": {
            "display_mode": "selected",
            "selected_displays": ["\\\\.\\DISPLAY2"],
            "enabled": True,
        },
    }
    config.write_text(json.dumps(original), encoding="utf-8")
    child = _start_managed(tmp_path, config, launcher=launcher, enable_capture=True)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/capture")
        assert status == 200 and payload["state"] == "running"
    finally:
        _stop_managed(child)
    assert json.loads(config.read_text(encoding="utf-8")) == original


def test_managed_engine_keeps_capture_stopped_when_saved_disabled(tmp_path):
    launcher = _write_launcher(tmp_path, "capture_launcher.py", FAKE_CAPTURE_LAUNCHER)
    config = tmp_path / "service-config.json"
    original = {
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": False},
    }
    config.write_text(json.dumps(original), encoding="utf-8")
    child = _start_managed(tmp_path, config, launcher=launcher, enable_capture=True)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/capture")
        assert status == 200 and payload["state"] == "stopped"
    finally:
        _stop_managed(child)
    assert json.loads(config.read_text(encoding="utf-8")) == original


def test_managed_engine_restores_unexpired_manual_pause_across_restart(tmp_path):
    launcher = _write_launcher(tmp_path, "manual_pause_launcher.py", MANUAL_PAUSE_CAPTURE_LAUNCHER)
    config = tmp_path / "service-config.json"
    until_ms = time_ns() // 1_000_000 + 3_600_000
    config.write_text(json.dumps({
        "capture": {
            "display_mode": "all",
            "selected_displays": [],
            "enabled": True,
            "manual_paused": True,
            "manual_pause_until_ms": until_ms,
        },
    }), encoding="utf-8")
    child = _start_managed(tmp_path, config, launcher=launcher, enable_capture=True)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/capture")
        assert status == 200
        assert payload == {
            "state": "running", "paused": True,
            "pause_reason": "manual", "paused_app": None,
        }
    finally:
        _stop_managed(child)
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["capture"]["manual_paused"] is True
    assert saved["capture"]["manual_pause_until_ms"] == until_ms


def test_managed_engine_expired_timed_pause_resumes_capture_on_restart(tmp_path):
    launcher = _write_launcher(tmp_path, "manual_pause_launcher.py", MANUAL_PAUSE_CAPTURE_LAUNCHER)
    config = tmp_path / "service-config.json"
    config.write_text(json.dumps({
        "capture": {
            "display_mode": "all",
            "selected_displays": [],
            "enabled": True,
            "manual_paused": True,
            "manual_pause_until_ms": time_ns() // 1_000_000 - 1_000,
        },
    }), encoding="utf-8")
    child = _start_managed(tmp_path, config, launcher=launcher, enable_capture=True)
    try:
        handshake = _read_handshake(child)
        status, payload = _request_json(handshake, "GET", "/v1/capture")
        assert status == 200 and payload == {"state": "running"}
    finally:
        _stop_managed(child)
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert "manual_paused" not in saved["capture"]
    assert "manual_pause_until_ms" not in saved["capture"]


def test_managed_engine_capture_restore_failure_is_nonfatal(tmp_path):
    launcher = _write_launcher(tmp_path, "capture_launcher.py", FAKE_CAPTURE_LAUNCHER)
    config = tmp_path / "service-config.json"
    original = {
        "capture": {"display_mode": "all", "selected_displays": [], "enabled": True},
    }
    config.write_text(json.dumps(original), encoding="utf-8")
    child = _start_managed(
        tmp_path, config, launcher=launcher, enable_capture=True,
        extra_env={"SHIGUANG_TEST_FAIL_CAPTURE_START": "1"},
    )
    try:
        handshake = _read_handshake(child)
        status, health = _request_json(handshake, "GET", "/v1/health")
        assert status == 200 and health["status"] == "ready"
        assert health["capture_restore_error"] == "system_error"
        status, payload = _request_json(handshake, "GET", "/v1/capture")
        assert status == 200 and payload["state"] == "stopped"
    finally:
        _stop_managed(child)
    assert json.loads(config.read_text(encoding="utf-8")) == original
