import json

import pytest

from shiguang_engine.mcp.tools import Scope
from shiguang_engine.mcp_config import (
    CaptureConfig, McpConfig, VisionConfig, load_service_config,
    save_capture_config, save_mcp_config,
)


def _mcp_section():
    return {
        "dataset": "shiguang-synthetic-v1",
        "window_hours": 24,
        "text": False,
        "host": "127.0.0.1",
        "port": 0,
        "path": "/mcp",
        "allowed_hosts": [],
        "allow_titles": False,
        "allow_uia": False,
        "allow_ocr": False,
        "allow_ocr_lines": False,
        "allow_visual": False,
        "max_excerpt_chars": 800,
        "excluded_apps": [],
        "excluded_title_keywords": [],
        "redacted_keywords": [],
        "use_default_exclusions": True,
        "redact_sensitive": True,
    }


def _vision_section():
    return {
        "endpoint": "http://172.29.17.33:18086/v1/chat/completions",
        "model": "qwen3.8",
        "vault_key": True,
        "allow_remote": True,
        "timeout": 30,
        "max_tokens": 256,
        "enable_thinking": False,
    }


def test_capture_config_parses_and_deduplicates_preserving_order(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({
        "capture": {
            "display_mode": "selected",
            "selected_displays": ["\\\\.\\DISPLAY2", "\\\\.\\DISPLAY1", "\\\\.\\DISPLAY2"],
        },
    }), encoding="utf-8")
    parsed = load_service_config(path)
    assert parsed.capture == CaptureConfig("selected", ("\\\\.\\DISPLAY2", "\\\\.\\DISPLAY1"))
    assert parsed.capture.enabled is False

    path.write_text(json.dumps({}), encoding="utf-8")
    assert load_service_config(path).capture is None
    assert CaptureConfig() == CaptureConfig("all", ())
    assert CaptureConfig().enabled is False


def test_capture_enabled_round_trips_and_preserves_other_sections(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({
        "mcp": _mcp_section(),
        "vision": _vision_section(),
        "capture": {
            "display_mode": "selected",
            "selected_displays": ["\\\\.\\DISPLAY2"],
            "enabled": True,
        },
    }), encoding="utf-8")

    parsed = load_service_config(path)
    assert parsed.capture == CaptureConfig("selected", ("\\\\.\\DISPLAY2",), True)

    save_capture_config(path, CaptureConfig("all", (), False))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["capture"] == {
        "display_mode": "all", "selected_displays": [], "enabled": False,
        "game_mode_enabled": True, "game_mode_apps": [],
    }
    assert saved["mcp"] == _mcp_section()
    assert saved["vision"] == _vision_section()


@pytest.mark.parametrize("capture", [
    {"display_mode": "some"},
    {"display_mode": "selected", "selected_displays": []},
    {"display_mode": "selected", "selected_displays": ["ok", 1]},
    {"display_mode": "selected", "selected_displays": ["ok", ""]},
    {"display_mode": "selected", "selected_displays": ["ok", "bad\0id"]},
    {"display_mode": "selected", "selected_displays": [f"display-{index}" for index in range(33)]},
    {"display_mode": "all", "selected_displays": "\\\\.\\DISPLAY1"},
    {"display_mode": "all", "unknown": True},
    {"enabled": "true"},
    {"enabled": 1},
])
def test_capture_config_rejects_invalid_input(tmp_path, capture):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({"capture": capture}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_service_config(path)


def test_capture_and_mcp_saves_preserve_other_sections(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({
        "mcp": _mcp_section(),
        "vision": _vision_section(),
        "capture": {
            "display_mode": "selected",
            "selected_displays": ["\\\\.\\DISPLAY2"],
            "enabled": True,
        },
    }), encoding="utf-8")

    parsed = load_service_config(path)
    assert parsed.capture == CaptureConfig("selected", ("\\\\.\\DISPLAY2",), True)
    updated_mcp = McpConfig(
        scope=Scope("shiguang-synthetic-v1", hours=12, text=True),
        host="127.0.0.1", port=8765, path="/mcp", allowed_hosts=(),
        auth_header=None, vault_token=True, enabled=True,
    )
    save_mcp_config(path, updated_mcp)
    after_mcp = json.loads(path.read_text(encoding="utf-8"))
    assert set(after_mcp) == {"mcp", "vision", "capture"}
    assert after_mcp["vision"] == _vision_section()
    assert after_mcp["capture"] == {
        "display_mode": "selected", "selected_displays": ["\\\\.\\DISPLAY2"], "enabled": True,
    }
    assert load_service_config(path).mcp.enabled is True

    updated_capture = CaptureConfig("selected", ("\\\\.\\DISPLAY1", "\\\\.\\DISPLAY3"), True)
    save_capture_config(path, updated_capture)
    after_capture = json.loads(path.read_text(encoding="utf-8"))
    assert set(after_capture) == {"mcp", "vision", "capture"}
    assert after_capture["vision"] == _vision_section()
    assert after_capture["mcp"] == after_mcp["mcp"]
    assert load_service_config(path).capture == updated_capture
    assert list(tmp_path.glob(".*.tmp")) == []


def test_save_capture_config_preserves_vision_without_mcp(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({"vision": _vision_section()}), encoding="utf-8")
    save_capture_config(path, CaptureConfig("all"))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["vision"] == _vision_section()
    assert saved["capture"] == {
        "display_mode": "all", "selected_displays": [], "enabled": False,
        "game_mode_enabled": True, "game_mode_apps": [],
    }
    assert "mcp" not in saved


def test_capture_game_mode_round_trips_validates_and_preserves_order(tmp_path):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({
        "capture": {
            "display_mode": "all",
            "selected_displays": [],
            "enabled": True,
            "game_mode_enabled": False,
            "game_mode_apps": ["cs2.exe", "Valorant.exe", "cs2.exe", " cs2 "],
        },
    }), encoding="utf-8")
    parsed = load_service_config(path).capture
    assert parsed == CaptureConfig(
        "all", (), True, False, ("cs2.exe", "Valorant.exe", "cs2"),
    )

    save_capture_config(path, parsed)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["capture"] == {
        "display_mode": "all", "selected_displays": [], "enabled": True,
        "game_mode_enabled": False,
        "game_mode_apps": ["cs2.exe", "Valorant.exe", "cs2"],
    }
    assert load_service_config(path).capture == parsed


@pytest.mark.parametrize("extra", [
    {"game_mode_enabled": "true"},
    {"game_mode_enabled": 1},
    {"game_mode_apps": "cs2.exe"},
    {"game_mode_apps": [""]},
    {"game_mode_apps": ["bad\0app"]},
    {"game_mode_apps": [f"game-{index}.exe" for index in range(101)]},
])
def test_capture_game_mode_rejects_invalid_config(tmp_path, extra):
    path = tmp_path / "service-config.json"
    path.write_text(json.dumps({"capture": extra}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_service_config(path)
