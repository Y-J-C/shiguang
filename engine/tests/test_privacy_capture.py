import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from threading import Event
from time import monotonic, sleep

import pytest
from PIL import Image

from shiguang_engine.capture.foreground import Foreground
from shiguang_engine.capture.grabber import Display, FallbackGrabber
from shiguang_engine.capture.ocr_worker import OCRWorker
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.capture.uia import UIAEvidence
from shiguang_engine.privacy import AppRule, PrivacyConfig, PrivacyGuard
from shiguang_engine.storage import Storage


DISPLAY_A = Display("display-a", (0, 0, 6, 4), monitor=101, primary=True)
DISPLAY_B = Display("display-b", (6, 0, 12, 4), monitor=102)
EDITOR = Foreground(10, 100, "editor.exe", "Draft", monitor=101)
CHAT = Foreground(11, 101, "WeChat.exe", "Chat", monitor=101)
VAULT = Foreground(12, 102, "1Password.exe", "Vault", monitor=102)
INCOGNITO = Foreground(13, 103, "chrome.exe", "Incognito", monitor=103)


def wait_until(predicate, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = predicate()
        if result:
            return result
        sleep(.01)
    pytest.fail("Timed out waiting for capture evidence")


class Grab:
    def __init__(self, displays=(DISPLAY_A,)):
        self.monitors = list(displays)
        self.grab_calls = 0

    def displays(self):
        return list(self.monitors)

    def grab(self, display):
        self.grab_calls += 1
        return Image.new("RGB", (6, 4), "blue")


class OCR:
    def __init__(self):
        self.calls = 0

    def recognize(self, path):
        self.calls += 1
        return {
            "text": "13800138000 token=abc123",
            "lines": [
                {"text": "13800138000", "box": [[0, 0], [1, 0], [1, 1], [0, 1]], "score": 0.9},
                {"text": "token=abc123", "box": [[0, 1], [1, 1], [1, 2], [0, 2]], "score": 0.9},
            ],
        }


class ManualScheduler:
    mode = "manual"

    def __init__(self):
        self.ready = False
        self.pending = {}

    def reset(self):
        pass

    def feed(self, _interaction):
        pass

    def due(self):
        if not self.ready:
            return ()
        self.ready = False
        return ("click",)


def events(storage):
    with closing(sqlite3.connect(storage.path)) as connection:
        return [(kind, json.loads(detail)) for kind, detail in connection.execute(
            "SELECT kind, detail FROM events ORDER BY id"
        )]


def make_pipeline(tmp_path, *, foreground, grabber=None, uia=None, ocr=None, scheduler=None, **options):
    storage = Storage(tmp_path)
    grabber = grabber or Grab()
    uia = uia if uia is not None else (lambda *_: UIAEvidence("synthetic document"))
    ocr = ocr or OCR()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(grabber), lambda: foreground, uia, ocr,
        scheduler=scheduler or ManualScheduler(), minimum_characters=5, **options,
    )
    return pipeline, storage, grabber, ocr


def test_deny_builtin_app_never_grabs_uias_or_ocr_and_records_anonymous_privacy_only(tmp_path):
    uia_calls = []
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=VAULT, uia=lambda *args: uia_calls.append(args) or UIAEvidence("secret"),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        pipeline._capture_display(DISPLAY_A, "click")
        assert grabber.grab_calls == 0 and uia_calls == [] and ocr.calls == 0
        assert storage.get_observation(1) is None
        recorded = events(storage)
        assert [kind for kind, _ in recorded if kind.startswith("privacy_")] == ["privacy_protected"]
        privacy = [detail for kind, detail in recorded if kind == "privacy_protected"][0]
        assert privacy["reason"] == "privacy"
        assert set(privacy) <= {"session", "start_ms", "reason"}
        assert "1Password" not in json.dumps(recorded, ensure_ascii=False)
        assert "Vault" not in json.dumps(recorded, ensure_ascii=False)
    finally:
        assert pipeline.stop()


def test_deny_private_window_keyword_is_enforced_for_any_application(tmp_path):
    uia_calls = []
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=INCOGNITO, uia=lambda *args: uia_calls.append(args) or UIAEvidence("secret"),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "window_change")
        assert grabber.grab_calls == 0 and uia_calls == [] and ocr.calls == 0
        assert storage.get_observation(1) is None
        recorded = events(storage)
        assert any(kind == "privacy_protected" for kind, _ in recorded)
        assert "Incognito" not in json.dumps(recorded, ensure_ascii=False)
    finally:
        assert pipeline.stop()


def test_usage_level_records_only_app_and_time_without_pixels_uia_or_ocr(tmp_path):
    uia_calls = []
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=CHAT, uia=lambda *args: uia_calls.append(args) or UIAEvidence("chat text"),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        assert grabber.grab_calls == 0 and uia_calls == [] and ocr.calls == 0
        record = storage.get_observation(1)
        assert record.capture_level == "usage"
        assert record.media_state == "not_saved"
        assert (record.image, record.width, record.height) == (None, None, None)
        assert (record.app_name, record.window_title, record.ui_text, record.text) == ("WeChat.exe", None, None, "")
        assert record.redaction_version == 1 and record.policy_revision == 0
        assert list(tmp_path.rglob("*.jpg")) == []
        pipeline._capture_display(DISPLAY_A, "click")
        assert storage.get_observation(2) is None
        assert storage.get_observation(1).end_ms >= record.end_ms
    finally:
        assert pipeline.stop()


def test_title_level_redacts_title_before_persisting_and_never_captures_media(tmp_path):
    uia_calls = []
    title_owner = Foreground(14, 104, "notes.exe", "收件箱 user@example.com 周报", monitor=101)
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=title_owner, uia=lambda *args: uia_calls.append(args) or UIAEvidence("secret"),
        privacy_config=PrivacyConfig(app_rules=(AppRule("notes.exe", "title"),)),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        assert grabber.grab_calls == 0 and uia_calls == [] and ocr.calls == 0
        record = storage.get_observation(1)
        assert record.capture_level == "title"
        assert record.media_state == "not_saved"
        assert (record.image, record.width, record.height) == (None, None, None)
        assert record.window_title == "收件箱 [邮箱] 周报"
        assert (record.ui_text, record.text, record.result) == (None, "", "{}")
        assert "user@example.com" not in record.window_title
    finally:
        assert pipeline.stop()


def test_user_rule_overrides_builtin_classification_and_can_be_hot_reloaded(tmp_path):
    pipeline, storage, grabber, ocr = make_pipeline(tmp_path, foreground=EDITOR)
    assert pipeline.privacy.decide(EDITOR).level == "content"
    config = PrivacyConfig(app_rules=(AppRule("editor.exe", "deny"),))
    pipeline.set_privacy_config(config)
    assert pipeline.privacy.revision == 1
    assert pipeline.privacy.decide(EDITOR).level == "deny"
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        assert grabber.grab_calls == 0 and storage.get_observation(1) is None
        pipeline.set_privacy_config(PrivacyConfig(app_rules=(AppRule("editor.exe", "usage"),)))
        assert pipeline.privacy.revision == 2
        pipeline._capture_display(DISPLAY_A, "click")
        assert storage.get_observation(1).capture_level == "usage"
    finally:
        assert pipeline.stop()


def test_rapid_switch_to_sensitive_app_after_grab_drops_pixels(tmp_path):
    calls = {"count": 0}

    def foreground():
        calls["count"] += 1
        return EDITOR if calls["count"] == 1 else VAULT

    uia_calls = []
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=None,
        uia=lambda *args: uia_calls.append(args) or UIAEvidence("secret"),
    )
    pipeline.foreground = foreground
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        assert grabber.grab_calls == 1
        assert uia_calls == [] and ocr.calls == 0
        assert storage.get_observation(1) is None
        assert list(tmp_path.rglob("*.jpg")) == []
        assert any(kind == "privacy_protected" for kind, _ in events(storage))
    finally:
        assert pipeline.stop()


def test_foreground_switch_during_uia_discards_evidence_and_pixels(tmp_path):
    identities = iter([EDITOR, EDITOR, VAULT, VAULT])
    uia_calls = []

    def uia(foreground, *args):
        uia_calls.append(foreground)
        return UIAEvidence("synthetic document")

    storage = Storage(tmp_path)
    grabber = Grab()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(grabber), lambda: next(identities), uia, OCR(),
        scheduler=ManualScheduler(), minimum_characters=5,
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        assert len(uia_calls) == 1
        assert storage.get_observation(1) is None
        assert list(tmp_path.rglob("*.jpg")) == []
    finally:
        assert pipeline.stop()


def test_multiscreen_foreground_deny_skips_all_displays_anonymously(tmp_path):
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=VAULT, grabber=Grab((DISPLAY_A, DISPLAY_B)),
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY_A, "click")
        pipeline._capture_display(DISPLAY_B, "click")
        assert grabber.grab_calls == 0 and storage.get_observation(1) is None
        recorded = events(storage)
        privacy = [detail for kind, detail in recorded if kind == "privacy_protected"]
        assert len(privacy) == 1
        assert "Vault" not in json.dumps(recorded, ensure_ascii=False)
    finally:
        assert pipeline.stop()


def test_multiscreen_normal_capture_keeps_dual_screen_but_skips_only_sensitive_secondary(tmp_path):
    pipeline, storage, grabber, ocr = make_pipeline(
        tmp_path, foreground=EDITOR, grabber=Grab((DISPLAY_A, DISPLAY_B)),
        visible_windows=lambda: [EDITOR, VAULT],
    )
    pipeline.start()
    try:
        pipeline._protected_displays = pipeline._detect_sensitive_displays(
            [DISPLAY_A, DISPLAY_B], pipeline.privacy.snapshot()[0], foreground=EDITOR,
        )
        assert pipeline._protected_displays == {DISPLAY_B.identifier}
        pipeline._capture_display(DISPLAY_A, "click")
        pipeline._capture_display(DISPLAY_B, "click")
        assert grabber.grab_calls == 1
        records = [storage.get_observation(index) for index in (1, 2)]
        assert [record for record in records if record is not None][0].display == DISPLAY_A.identifier
        assert storage.get_observation(2) is None
        assert any(
            kind == "privacy_protected" and detail.get("display") == DISPLAY_B.identifier
            for kind, detail in events(storage)
        )
    finally:
        assert pipeline.stop()


def test_ocr_worker_redacts_text_and_structured_lines_and_rejects_stale_policy(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    guard = PrivacyGuard(PrivacyConfig(), ("我的私密代号",))
    identifier = store.record_frame(
        Image.new("RGB", (6, 4)), session="s", display="d", start_ms=1,
        policy_revision=guard.revision,
    )
    entered, release = Event(), Event()

    class SlowOCR:
        def recognize(self, path):
            entered.set()
            release.wait(3)
            return {
                "text": "13800138000 token=abc123 我的私密代号",
                "lines": [
                    {"text": "13800138000", "box": [[0, 0], [1, 0], [1, 1], [0, 1]], "score": 0.9},
                    {"text": "token=abc123 我的私密代号", "box": [[0, 1], [1, 1], [1, 2], [0, 2]], "score": 0.8},
                ],
                "extra": "must not persist",
            }

    worker = OCRWorker(store, SlowOCR(), lambda *args, **kwargs: None, capacity=1, timeout=2, privacy=guard)
    worker.thread.start()
    try:
        assert worker.submit(identifier)
        assert entered.wait(2)
        guard.update(PrivacyConfig(default_level="usage"), ("我的私密代号",))
        release.set()
        wait_until(lambda: store.get_observation(identifier).status in {"done", "skipped"})
    finally:
        release.set()
        worker.close(monotonic() + 3)
    record = store.get_observation(identifier)
    assert record.status == "skipped"
    assert record.error == "policy_changed"
    assert record.text == "" and record.result == "{}"


def test_ocr_worker_persists_only_redacted_structured_whitelist(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    guard = PrivacyGuard(PrivacyConfig(), ("我的私密代号",))
    identifier = store.record_frame(
        Image.new("RGB", (6, 4)), session="s", display="d", start_ms=1,
        policy_revision=guard.revision,
    )
    worker = OCRWorker(store, OCR(), lambda *args, **kwargs: None, capacity=1, timeout=2, privacy=guard)
    worker.thread.start()
    try:
        assert worker.submit(identifier)
        wait_until(lambda: store.get_observation(identifier).status == "done")
    finally:
        worker.close(monotonic() + 3)
    record = store.get_observation(identifier)
    assert "13800138000" not in record.text and "abc123" not in record.text
    assert "[手机号]" in record.text and "[密钥]" in record.text
    parsed = json.loads(record.result)
    assert set(parsed) == {"text", "lines", "redaction_version"}
    assert parsed["redaction_version"] == 1
    assert all(set(line) == {"text", "box", "confidence"} for line in parsed["lines"])


def test_category_levels_allow_independent_chat_and_password_manager_control():
    config = PrivacyConfig(chat_app_level="content", password_manager_level="deny")
    policy = config.policy()
    assert policy.decide(CHAT).level == "content"
    assert policy.decide(VAULT).level == "deny"
    assert policy.decide(INCOGNITO).level == "deny"

    relaxed = PrivacyConfig(chat_app_level="title", password_manager_level="usage", protect_private_windows=False)
    relaxed_policy = relaxed.policy()
    assert relaxed_policy.decide(CHAT).level == "title"
    assert relaxed_policy.decide(VAULT).level == "usage"
    assert relaxed_policy.decide(INCOGNITO).level == "content"


def test_ocr_worker_skips_imageless_observation(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    identifier = store.record_frame(
        None, session="s", display="d", start_ms=1, app_name="WeChat.exe",
        capture_level="usage", status="skipped",
    )
    calls = []

    class Engine:
        def recognize(self, path):
            calls.append(path)
            return {"text": "x", "lines": []}

    worker = OCRWorker(store, Engine(), lambda *args, **kwargs: None, capacity=1, timeout=2)
    worker.thread.start()
    try:
        assert worker.submit(identifier)
        wait_until(lambda: store.get_observation(identifier).status == "skipped")
    finally:
        worker.close(monotonic() + 3)
    assert calls == []
