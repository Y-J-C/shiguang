from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys

import pytest

from shiguang_engine.config import EngineConfig
from shiguang_engine.contracts import Frame, FrameDetail, Observation, Page, SearchHit


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "127.0.0.2", "::1"])
def test_engine_rejects_other_addresses(tmp_path, host):
    with pytest.raises(ValueError, match="loopback"):
        EngineConfig(tmp_path, bind_host=host)


@pytest.mark.parametrize("suffix", [".", "child", ".."])
def test_data_must_remain_outside_legacy_root(tmp_path, suffix):
    legacy = tmp_path / "legacy"
    with pytest.raises(ValueError, match="overlaps"):
        EngineConfig(legacy / suffix, legacy_dir=legacy)


def test_valid_config(tmp_path):
    assert EngineConfig(tmp_path / "new", legacy_dir=tmp_path / "old").port == 0


def test_nested_wire_payload():
    frame = Frame(42, 100, 200, 1280, 720, "done", None, None)
    result = json.loads(json.dumps(asdict(Page([SearchHit(frame, "ocr", "拾光")], None))))
    assert result == {
        "items": [{"frame": asdict(frame), "source": "ocr", "snippet": "拾光"}],
        "next_cursor": None,
    }
    assert result["items"][0]["frame"] == {
        "id": 42, "start_ms": 100, "end_ms": 200, "width": 1280, "height": 720,
        "ocr_status": "done", "app_name": None, "window_title": None, "display": None,
        "capture_level": "content", "media_state": "available",
    }


def test_frame_display_is_optional_and_detail_keeps_legacy_positional_order():
    legacy = Frame(42, 100, 200, 1280, 720, "done", None, None)
    assert legacy.display is None
    assert Frame(42, 100, 200, 1280, 720, "done", None, None, "\\\\.\\DISPLAY2").display == "\\\\.\\DISPLAY2"
    detail = FrameDetail(42, 100, 200, 1280, 720, "done", None, None,
                         "uia", "ocr", "timer", "run", "", display="\\\\.\\DISPLAY2")
    assert detail.display == "\\\\.\\DISPLAY2" and detail.ui_text == "uia" and detail.error == ""


def test_legacy_observation_defaults_preserve_unknown_fields():
    row = Observation(42, "session", "display", "images/legacy.png", 100, 200, 1280, 720)
    assert row.image == "images/legacy.png"
    assert (row.app_name, row.window_title, row.ui_text, row.trigger_kind, row.ocr_decision) == (
        None, None, None, None, None,
    )
    assert row.status == "pending"


@pytest.mark.parametrize(("option", "expected"), [
    ("--help", "--self-check"),
    ("--version", "0.1.0"),
    ("--self-check", '"status": "scaffold"'),
])
def test_cli(option, expected):
    result = subprocess.run(
        [sys.executable, "-m", "shiguang_engine", option],
        cwd=Path(__file__).resolve().parents[1] / "src",
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        timeout=10,
    )
    assert expected in result.stdout
