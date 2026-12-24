import json
import sqlite3
from dataclasses import replace

import pytest
from PIL import Image

from shiguang_engine.contracts import Observation
from shiguang_engine.mcp.tools import Scope, Tools, iso
from shiguang_engine.privacy import (
    PolicyRedactor,
    PrivacyConfig,
    PrivacyGuard,
    RedactionPolicy,
    redact_ocr_result,
    redact_text,
)
from shiguang_engine.privacy.personal_terms import (
    PersonalTermStore,
    PrivacyStorageUnavailable,
)
from shiguang_engine.privacy.validators import (
    is_bank_card_number,
    is_valid_chinese_id,
    is_valid_luhn,
)
from shiguang_engine.storage import Storage


def test_id_card_and_bank_card_validators():
    assert is_valid_chinese_id("11010519491231002X")
    assert is_valid_chinese_id("11010519491231002x")
    assert not is_valid_chinese_id("110105194912310021")
    assert not is_valid_chinese_id("11010519491331002X")
    assert not is_valid_chinese_id("11010519491231002Y")
    assert is_valid_luhn("4111111111111111")
    assert not is_valid_luhn("4111111111111112")
    assert is_bank_card_number("4111111111111111")
    assert is_bank_card_number("5555555555554444")
    assert not is_bank_card_number("4111111111111112")
    assert not is_bank_card_number("1234567890123456")


def test_redaction_canaries_use_typed_placeholders():
    samples = (
        ("13800138000", "[手机号]"),
        ("user.name+tag@example.com.cn", "[邮箱]"),
        ("11010519491231002X", "[身份证]"),
        ("4111111111111111", "[银行卡]"),
        ("验证码：654321", "验证码：[验证码]"),
        ("学号 2023123456", "学号 [学号]"),
        ("工号 A1001", "工号 [工号]"),
    )
    for value, expected in samples:
        result = redact_text(value)
        assert result.text == expected, (value, result)
        assert result.changed and result.rules_version == 1
        assert result.text != value

    assert redact_text("邮箱 user@example.com，谢谢").text == "邮箱 [邮箱]，谢谢"
    assert redact_text("ID 110105194912310021 无效").text == "ID 110105194912310021 无效"
    assert redact_text("卡 4111111111111112 无效").text == "卡 4111111111111112 无效"
    assert redact_text("验证码：123456 OTP 654321 校验码 778899").text == (
        "验证码：[验证码] OTP [验证码] 校验码 [验证码]"
    )
    assert redact_text("学号 2023123456 工号 A1001 普通数字 2023123456").text == (
        "学号 [学号] 工号 [工号] 普通数字 2023123456"
    )


def test_secret_and_url_rules_preserve_host_and_redact_parameters():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"
    text = (
        "Authorization: Bearer topsecret123 Bearer another456\n"
        "token=abc123\n"
        "Cookie: sid=xyz; theme=dark\n"
        "sk-1234567890 ghp_abcdefghijklmnop github_pat_abcdefghij "
        "AKIA1234567890ABCDEF AIzaSyA1234567890abcdef glpat-abcdefghijkl npm_abcdefghijkl "
        f"{jwt}"
    )
    result = redact_text(text)
    for secret in (
        "topsecret123", "another456", "abc123", "sid=xyz", "theme=dark", "sk-1234567890",
        "ghp_abcdefghijklmnop", "github_pat_abcdefghij", "AKIA1234567890ABCDEF",
        "AIzaSyA1234567890abcdef", "glpat-abcdefghijkl", "npm_abcdefghijkl", jwt,
    ):
        assert secret not in result.text
    assert result.text.count("[密钥]") >= 9

    url = redact_text("https://example.com/cb?token=secret123&code=998877#frag")
    assert url.text == "https://example.com/cb?token=[URL参数]&code=[URL参数]#frag"
    url_fragment = redact_text("https://example.com/a/b?x=1#access_token=abc")
    assert url_fragment.text == "https://example.com/a/b?x=[URL参数]#[URL参数]"
    assert redact_text("访问 https://example.com/a/b。").text == "访问 https://example.com/a/b。"


@pytest.mark.parametrize("sample", [
    "PID=21876",
    "port=8765",
    "HTTP 401 403 405 502",
    "timestamp=1797984000000",
    "Run ID=123456789012345678",
    "build_number=202612220930",
    "request_id=019ab812-0000-7000-8000-000000000000",
    "commit 1234567890abcdef1234567890abcdef12345678",
    "CUDA 12.8",
    "192.168.1.1:8765",
])
def test_developer_negative_samples_are_never_redacted(sample):
    assert redact_text(sample).text == sample
    assert redact_text(sample).changed is False


def test_custom_personal_terms_take_priority_and_are_case_insensitive():
    result = redact_text("MyPersonalCode and mypersonalcode", personal_terms=("MyPersonalCode",))
    assert result.text == "[自定义] and [自定义]"
    assert result.counts == {"custom": 2}
    assert redact_text("my-personal-code", personal_terms=("my-personal-code",)).text == "[自定义]"
    assert redact_text("plain", redact_sensitive=False).text == "plain"


def test_ocr_result_redacts_lines_cross_line_and_keeps_whitelist_fields():
    raw = {
        "text": "ignored",
        "lines": [
            {"text": "手机号 138001", "box": [[0, 0], [10, 0], [10, 10], [0, 10]], "score": 0.9, "extra": "drop"},
            {"text": "38000 和 token=", "box": [[0, 10], [10, 10], [10, 20], [0, 20]], "score": 0.8},
            {"text": "abc123 结束", "box": [[0, 20], [10, 20], [10, 30], [0, 30]], "confidence": 0.7},
        ],
        "provider_metadata": {"secret": "drop"},
    }
    payload = redact_ocr_result(raw)
    assert set(payload) == {"text", "lines", "redaction_version"}
    assert payload["redaction_version"] == 1
    assert all(set(line) == {"text", "box", "confidence"} for line in payload["lines"])
    assert "13800138000" not in payload["text"] and "abc123" not in payload["text"]
    assert "[手机号]" in payload["text"] and "[密钥]" in payload["text"]
    assert "provider_metadata" not in payload
    assert payload["text"] == "\n".join(line["text"] for line in payload["lines"])


def test_personal_term_store_uses_injected_protector_and_summaries_never_expose_plaintext(tmp_path):
    class Protector:
        def __init__(self):
            self.calls = 0

        def protect(self, data):
            self.calls += 1
            return bytes(byte ^ 0x5A for byte in data)

        def unprotect(self, data):
            return bytes(byte ^ 0x5A for byte in data)

    protector = Protector()
    store = PersonalTermStore(tmp_path, protector=protector)
    assert store.add("my-secret-term")
    assert not store.add("MY-SECRET-TERM")
    assert store.terms() == ("my-secret-term",)
    summaries = store.summaries()
    assert len(summaries) == 1
    assert summaries[0]["summary"] == "m***m"
    assert "my-secret-term" not in json.dumps(summaries, ensure_ascii=False)
    assert b"my-secret-term" not in store.path.read_bytes()
    assert protector.calls >= 1

    store2 = PersonalTermStore(tmp_path, protector=protector)
    assert store2.terms() == ("my-secret-term",)
    assert store2.remove(identifier=summaries[0]["id"])
    assert store2.terms() == ()


def test_personal_term_store_reports_corrupt_store_without_leaking(tmp_path):
    store = PersonalTermStore(tmp_path)
    store.path.write_bytes(b"broken")
    with pytest.raises(PrivacyStorageUnavailable):
        store.terms()


def test_privacy_guard_revision_increments_only_on_rule_changes():
    guard = PrivacyGuard(PrivacyConfig(), ())
    assert guard.revision == 0
    changed, revision = guard.update(PrivacyConfig())
    assert changed is False and revision == 0
    changed, revision = guard.update(PrivacyConfig(default_level="usage"))
    assert changed is True and revision == 1
    changed, revision = guard.update(PrivacyConfig(default_level="usage"))
    assert changed is False and revision == 1
    changed, revision = guard.update(PrivacyConfig(default_level="usage"), ("secret",))
    assert changed is True and revision == 2


def test_end_to_end_redaction_has_zero_plaintext_hits_in_sqlite_result_fts_and_events(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    guard = PrivacyGuard(PrivacyConfig(), ("我的私密代号",))
    redactor = guard.redactor()
    raw_title = "邮箱 user@example.com token=abc123"
    raw_uia = "Bearer topsecret 13800138000"
    raw_ocr = "身份证 11010519491231002X 验证码：654321 我的私密代号"
    lines = [
        {"text": "身份证 11010519491231002X", "box": [[0, 0], [10, 0], [10, 10], [0, 10]], "score": 0.9},
        {"text": "验证码：654321 我的私密代号", "box": [[0, 10], [10, 10], [10, 20], [0, 20]], "score": 0.8},
    ]
    clean_title = redactor.redact(raw_title, field="window_title").text
    clean_uia = redactor.redact(raw_uia, field="ui_text").text
    clean_ocr = redactor.redact(raw_ocr, field="ocr_text").text
    clean_result = json.dumps(redactor.redact_ocr_result({"text": raw_ocr, "lines": lines})[0], ensure_ascii=False)
    identifier = store.record_frame(
        Image.new("RGB", (10, 10)), session="s", display="d", start_ms=1000, end_ms=2000,
        app_name="Editor", window_title=clean_title, ui_text=clean_uia, text=clean_ocr,
        result=clean_result, status="done", redaction_version=1, policy_revision=1,
    )
    store.add_event(1000, "frame_backend", json.dumps({
        "session": "s", "display": "d",
        "detail": redactor.redact("token=abc123 我的私密代号", field="detail").text,
    }, ensure_ascii=False))
    raw_values = [
        "user@example.com", "abc123", "topsecret", "13800138000",
        "11010519491231002X", "654321", "我的私密代号",
    ]
    observation = store.get_observation(identifier)
    dumped = json.dumps(observation.__dict__, ensure_ascii=False)
    with sqlite3.connect(store.path) as connection:
        row = connection.execute("SELECT * FROM observations WHERE id=?", (identifier,)).fetchone()
        events = connection.execute("SELECT detail FROM events").fetchall()
        fts_rows = connection.execute(
            "SELECT rowid, app_name, window_title, ui_text, text FROM observations_fts WHERE rowid=?",
            (identifier,),
        ).fetchall()
    haystack = dumped + json.dumps(row, ensure_ascii=False) + json.dumps(events, ensure_ascii=False) + json.dumps(fts_rows, ensure_ascii=False)
    for raw in raw_values:
        assert raw not in haystack
    assert "[邮箱]" in observation.window_title and "[密钥]" in observation.window_title
    assert "[手机号]" in observation.ui_text
    assert "[身份证]" in observation.text and "[验证码]" in observation.text and "[自定义]" in observation.text

    scope = Scope("shiguang-synthetic-v1", fixed=(0, 5000), text=True)
    tools = Tools(store, personal_terms=("我的私密代号",))
    evidence = tools.call("evidence", {"record_id": identifier}, scope, lambda: None)
    assert "[身份证]" in evidence["text_excerpt"]
    for raw in raw_values:
        assert raw not in json.dumps(evidence, ensure_ascii=False)


def test_mcp_query_applies_personal_terms_to_legacy_redaction_version_zero_rows(tmp_path):
    store = Storage(tmp_path)
    store.add_session("s", 0, "test", 1)
    store.record_frame(
        Image.new("RGB", (10, 10)), session="s", display="d", start_ms=1000, end_ms=2000,
        app_name="Editor", window_title="代号 ALPHA-9", ui_text="ALPHA-9",
        text="ALPHA-9 邮箱 legacy@example.com", status="done",
    )
    scope = Scope("shiguang-synthetic-v1", fixed=(0, 5000), text=True)
    tools = Tools(store, personal_terms=("ALPHA-9",))
    evidence = tools.call("evidence", {"record_id": 1}, scope, lambda: None)
    assert "ALPHA-9" not in json.dumps(evidence, ensure_ascii=False)
    assert "legacy@example.com" not in json.dumps(evidence, ensure_ascii=False)
    timeline = tools.call("timeline", {"start": iso(0), "end": iso(5000)}, scope, lambda: None)
    assert "ALPHA-9" not in json.dumps(timeline, ensure_ascii=False)
