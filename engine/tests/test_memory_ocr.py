import json
import sqlite3
from contextlib import closing
from threading import Event
from time import monotonic, sleep

from PIL import Image

from shiguang_engine.capture.frame_buffer import FrameBuffer, OCR_MAX_EDGE
from shiguang_engine.capture.grabber import Display, FallbackGrabber
from shiguang_engine.capture.ocr_worker import OCRWorker
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.capture.triggers import TriggerScheduler
from shiguang_engine.capture.uia import UIAEvidence
from shiguang_engine.mcp_config import StoragePolicy
from shiguang_engine.storage.crypto import MediaKeyUnavailable
from shiguang_engine.storage.database import Storage


DISPLAY = Display("synthetic-display", (0, 0, 8, 6))


def _wait_until(predicate, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(.01)
    raise AssertionError("Timed out waiting for condition")


def _events(storage):
    with closing(sqlite3.connect(storage.path)) as connection:
        return [
            (kind, json.loads(detail))
            for kind, detail in connection.execute("SELECT kind, detail FROM events ORDER BY id")
        ]


def test_frame_buffer_enforces_count_and_byte_budgets_and_clear_releases():
    image = Image.new("RGB", (10, 10), "blue")
    buffer = FrameBuffer(capacity=2, max_bytes=700)
    assert buffer.put(1, image) is True
    assert buffer.put(2, image) is True
    assert buffer.put_with_reason(3, image) == (False, "count")
    assert len(buffer) == 2 and buffer.bytes == 600
    assert buffer.release(1) and len(buffer) == 1 and buffer.bytes == 300

    small = FrameBuffer(capacity=4, max_bytes=500)
    assert small.put(1, image) is True
    assert small.put_with_reason(2, image) == (False, "bytes")
    assert len(small) == 1 and small.bytes == 300
    assert small.clear() == 1
    assert len(small) == 0 and small.bytes == 0


class _Engine:
    def __init__(self):
        self.images = []
        self.entered = Event()
        self.gate = Event()

    def recognize(self, image):
        self.images.append(image)
        if len(self.images) == 1 and self.gate is not None:
            self.entered.set()
            self.gate.wait(3)
        return {"text": "memory only synthetic text", "lines": []}


def test_ocr_worker_consumes_in_memory_image_and_releases_it(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifier = storage.record_frame(
        None, session="session", display="display", start_ms=0, status="pending",
        ocr_decision="run", media_state="not_saved",
    )
    engine = _Engine()
    engine.gate = None
    worker = OCRWorker(storage, engine, lambda *_args, **_kwargs: None, capacity=4, timeout=2)
    image = Image.new("RGB", (14, 10), "green")
    worker.thread.start()
    try:
        assert worker.submit(identifier, image)
        _wait_until(lambda: storage.get_observation(identifier).status == "done")
        assert storage.get_observation(identifier).text == "memory only synthetic text"
        assert isinstance(engine.images[0], Image.Image)
        assert worker.frame_buffer.bytes == 0
        assert storage.get_observation(identifier).result == '{"text":"memory only synthetic text","lines":[]}'
    finally:
        worker.close(monotonic() + 3)


def test_ocr_memory_pressure_skips_without_leaking_or_writing_temp_image(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifier = storage.record_frame(
        None, session="session", display="display", start_ms=0, status="pending",
        ocr_decision="run", media_state="not_saved",
    )
    events = []
    worker = OCRWorker(
        storage, _Engine(), lambda kind, **detail: events.append((kind, detail)),
        capacity=4, timeout=2, memory_bytes=128,
    )
    worker.thread.start()
    try:
        large = Image.new("RGB", (16, 16), "red")
        assert worker.submit(identifier, large) is False
        assert worker.frame_buffer.bytes == 0
        record = storage.get_observation(identifier)
        assert record.status == "skipped" and record.error == "ocr_skipped_memory_pressure"
        assert any(kind == "ocr_skipped_memory_pressure" for kind, _detail in events)
        assert list(tmp_path.rglob("*.jpg")) == [] and list(tmp_path.rglob("*.tmp")) == []
    finally:
        worker.close(monotonic() + 3)


def test_frame_buffer_stores_a_bounded_copy_of_high_resolution_ocr_inputs():
    original = Image.new("RGB", (2400, 1200), "navy")
    buffer = FrameBuffer(capacity=2, max_bytes=64 * 1024 * 1024)
    assert buffer.put(1, original)
    stored = buffer.get(1)
    assert stored.size == (OCR_MAX_EDGE, 960)
    assert buffer.original_size(1) == (2400, 1200)
    assert original.size == (2400, 1200)


def test_ocr_worker_passes_original_size_when_buffer_contains_scaled_copy(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifier = storage.record_frame(
        None, session="session", display="display",
        start_ms=0, status="pending", ocr_decision="run", media_state="not_saved",
    )

    class SizedEngine:
        def __init__(self):
            self.calls = []

        def recognize(self, image, *, original_size=None):
            self.calls.append((image.size, original_size))
            return {"text": "sized synthetic text", "lines": []}

    engine = SizedEngine()
    worker = OCRWorker(storage, engine, lambda *_args, **_kwargs: None, capacity=4, timeout=2)
    worker.thread.start()
    try:
        image = Image.new("RGB", (2000, 1000), "green")
        assert worker.submit(identifier, image)
        _wait_until(lambda: storage.get_observation(identifier).status == "done")
    finally:
        worker.close(monotonic() + 3)
    assert engine.calls == [((1920, 960), (2000, 1000))]


def test_ocr_backend_telemetry_is_written_only_when_provider_state_changes(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifiers = [
        storage.record_frame(
            None, session="session", display="display", start_ms=index,
            status="pending", ocr_decision="run", media_state="not_saved",
        )
        for index in range(3)
    ]

    class BackendEngine:
        provider = "CPUExecutionProvider"
        fallback_reason = None

        def recognize(self, image):
            return {"text": "synthetic backend", "lines": []}

    events = []
    engine = BackendEngine()
    worker = OCRWorker(
        storage, engine, lambda kind, **detail: events.append((kind, detail)),
        capacity=4, timeout=2,
    )
    worker.thread.start()
    image = Image.new("RGB", (8, 8), "blue")
    try:
        assert worker.submit(identifiers[0], image)
        _wait_until(lambda: storage.get_observation(identifiers[0]).status == "done")
        assert worker.submit(identifiers[1], image)
        _wait_until(lambda: storage.get_observation(identifiers[1]).status == "done")
        engine.provider = "CUDAExecutionProvider"
        engine.fallback_reason = "synthetic_change"
        assert worker.submit(identifiers[2], image)
        _wait_until(lambda: storage.get_observation(identifiers[2]).status == "done")
    finally:
        worker.close(monotonic() + 3)
    backend_events = [detail for kind, detail in events if kind == "ocr_backend"]
    assert len(backend_events) == 2
    assert backend_events[0]["provider"] == "CPUExecutionProvider"
    assert backend_events[1] == {
        "observation": identifiers[2],
        "provider": "CUDAExecutionProvider",
        "fallback": "synthetic_change",
    }


def test_hibernate_releases_queued_memory_and_inflight_image_when_done(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "test", 0)
    identifiers = [
        storage.record_frame(
            None, session="session", display="display", start_ms=index, status="pending",
            ocr_decision="run", media_state="not_saved",
        )
        for index in range(3)
    ]
    engine = _Engine()
    worker = OCRWorker(storage, engine, lambda *_args, **_kwargs: None, capacity=4, timeout=2)
    worker.thread.start()
    image = Image.new("RGB", (8, 8), "blue")
    try:
        assert worker.submit(identifiers[0], image)
        assert engine.entered.wait(2)
        assert worker.submit(identifiers[1], image)
        assert worker.submit(identifiers[2], image)
        assert len(worker.frame_buffer) == 3
        worker.hibernate()
        _wait_until(lambda: storage.get_observation(identifiers[1]).status == "skipped")
        _wait_until(lambda: storage.get_observation(identifiers[2]).status == "skipped")
        assert len(worker.frame_buffer) == 1
        engine.gate.set()
        _wait_until(lambda: storage.get_observation(identifiers[0]).status == "done")
        _wait_until(lambda: len(worker.frame_buffer) == 0)
    finally:
        engine.gate.set()
        worker.close(monotonic() + 3)


class _Grab:
    def displays(self):
        return [DISPLAY]

    def grab(self, display, on_fallback=None):
        return Image.new("RGB", (8, 6), "orange")


class _MemoryOCR:
    def recognize(self, image):
        assert isinstance(image, Image.Image)
        return {"text": "synthetic memory OCR hit", "lines": []}


def test_no_save_pipeline_keeps_ocr_text_and_writes_zero_original_files(tmp_path):
    storage = Storage(tmp_path)
    pipeline = CapturePipeline(
        storage, FallbackGrabber(_Grab()), lambda: None, lambda *_: UIAEvidence(complete=False),
        _MemoryOCR(), scheduler=TriggerScheduler(clock=lambda: 0),
        storage_policy=StoragePolicy(image_retention_days=0),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        _wait_until(lambda: storage.get_observation(1) is not None
                    and storage.get_observation(1).status == "done")
    finally:
        assert pipeline.stop()
    record = storage.get_observation(1)
    assert record.image is None and record.media_state == "not_saved"
    assert record.text == "synthetic memory OCR hit"
    assert storage.search_observations("synthetic memory OCR").items[0].source == "ocr"
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.sgimg")) == []
    assert not (tmp_path / "thumbnails").exists() or list((tmp_path / "thumbnails").glob("*")) == []
    assert pipeline.frame_buffer.bytes == 0


class _UnavailableCrypto:
    available = False
    key_id = None

    def encrypt(self, *_args, **_kwargs):
        raise MediaKeyUnavailable("injected key failure")


def test_unavailable_media_key_records_text_without_falling_back_to_plaintext(tmp_path):
    storage = Storage(tmp_path)
    storage.media.crypto = _UnavailableCrypto()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(_Grab()), lambda: None, lambda *_: UIAEvidence(complete=False),
        _MemoryOCR(), scheduler=TriggerScheduler(clock=lambda: 0),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        _wait_until(lambda: storage.get_observation(1) is not None
                    and storage.get_observation(1).status == "done")
    finally:
        assert pipeline.stop()
    record = storage.get_observation(1)
    assert record.image is None and record.media_state == "unavailable"
    assert record.text == "synthetic memory OCR hit"
    assert list(tmp_path.rglob("*.jpg")) == [] and list(tmp_path.rglob("*.sgimg")) == []
