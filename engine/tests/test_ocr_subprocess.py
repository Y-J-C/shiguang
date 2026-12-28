import os
import time

from PIL import Image
import pytest

from shiguang_engine.capture._ocr_subprocess import SubprocessOCREngine
from shiguang_engine.capture.game_mode import is_process_alive
from shiguang_engine.capture.ocr_worker import OCRUnavailable, OCRWorker
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.storage.database import Storage


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_process_alive(pid):
            return True
        time.sleep(0.05)
    return not is_process_alive(pid)


def test_subprocess_ocr_lazy_spawn_release_and_respawn():
    engine = SubprocessOCREngine(backend="synthetic", device="cpu")
    try:
        assert engine.pid is None
        first = engine.recognize(Image.new("RGB", (2560, 1440), "white"))
        first_pid = engine.pid
        assert first_pid is not None and is_process_alive(first_pid)
        assert engine.provider == "SyntheticSubprocessProvider"
        assert first["text"] == "synthetic:1920x1080:2560x1440"
        assert first["lines"][0]["box"][2] == [2560.0, 1440.0]

        # Reuses same child across requests
        second = engine.recognize(Image.new("RGB", (640, 360), "black"))
        assert engine.pid == first_pid
        assert second["text"] == "synthetic:640x360:640x360"

        # Release terminates child completely (OS reclaims 100% RAM/CUDA)
        engine.release()
        assert engine.pid is None
        assert engine.provider is None
        assert _wait_dead(first_pid)

        # Next recognize lazily spawns a brand-new child
        third = engine.recognize(Image.new("RGB", (320, 200), "white"))
        second_pid = engine.pid
        assert second_pid is not None and second_pid != first_pid
        assert is_process_alive(second_pid)
        assert third["text"] == "synthetic:320x200:320x200"
    finally:
        engine.release()


def test_subprocess_ocr_recovers_after_external_child_crash():
    engine = SubprocessOCREngine(backend="synthetic", device="cpu")
    try:
        engine.recognize(Image.new("RGB", (100, 60), "white"))
        crashed_pid = engine.pid
        assert crashed_pid is not None

        # Simulate sudden child death (e.g. GPU driver TDR)
        engine._proc.kill()
        engine._proc.wait(timeout=5)
        assert _wait_dead(crashed_pid)

        # Next call seamlessly detects dead child and respawns a fresh one
        recovered = engine.recognize(Image.new("RGB", (120, 80), "white"))
        assert engine.pid is not None and engine.pid != crashed_pid
        assert is_process_alive(engine.pid)
        assert recovered["text"] == "synthetic:120x80:120x80"
    finally:
        engine.release()


def test_ocr_worker_hibernate_and_close_terminate_ocr_subprocess(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("s1", 1000, "test", 0)
    obs1 = storage.record_frame(Image.new("RGB", (200, 100), "white"), session="s1", display="d1", start_ms=1000)
    obs2 = storage.record_frame(Image.new("RGB", (200, 100), "white"), session="s1", display="d1", start_ms=2000)

    events = []
    engine = SubprocessOCREngine(backend="synthetic", device="cpu")
    worker = OCRWorker(storage, engine, lambda kind, **detail: events.append((kind, detail)))
    worker.thread.start()
    try:
        assert worker.submit(obs1, Image.new("RGB", (200, 100), "white"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and storage.get_observation(obs1).status != "done":
            time.sleep(0.05)
        assert storage.get_observation(obs1).status == "done"
        assert storage.get_observation(obs1).text == "synthetic:200x100:200x100"
        pid_before_hibernate = engine.pid
        assert pid_before_hibernate is not None and is_process_alive(pid_before_hibernate)

        # Entering game-mode hibernation terminates the child process
        worker.hibernate()
        assert _wait_dead(pid_before_hibernate)
        assert engine.pid is None

        # Resuming after game exits spawns a fresh child on next frame
        worker.resume()
        assert worker.submit(obs2, Image.new("RGB", (300, 150), "white"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and storage.get_observation(obs2).status != "done":
            time.sleep(0.05)
        assert storage.get_observation(obs2).status == "done"
        pid_after_resume = engine.pid
        assert pid_after_resume is not None and pid_after_resume != pid_before_hibernate
    finally:
        final_pid = engine.pid
        worker.close(time.monotonic() + 10)
        if final_pid is not None:
            assert _wait_dead(final_pid)
        assert engine.pid is None


def test_capture_pipeline_windows_defaults_to_isolated_ocr_subprocess(tmp_path):
    pipeline = CapturePipeline.windows(Storage(tmp_path), ocr_backend="rapidocr", ocr_device="auto")
    assert isinstance(pipeline.ocr, SubprocessOCREngine)
    assert pipeline.ocr.ocr_backend == "rapidocr"
    assert pipeline.ocr.device == "auto"
    assert pipeline.ocr_options["timeout"] == 20
