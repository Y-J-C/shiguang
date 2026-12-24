import pytest

from shiguang_engine.mcp.server import INSTRUCTIONS, PROMPTS, _prompt


def _prompt_text(name, arguments=None):
    result = _prompt({"name": name, "arguments": arguments or {}})
    message = result["messages"][0]
    assert message["role"] == "user"
    assert message["content"]["type"] == "text"
    return message["content"]["text"]


def test_instructions_cover_safety_and_interpretation_rules():
    required = (
        "data_range",
        "24 小时",
        "UTC 偏移",
        "effective_start",
        "gap",
        "没有活动",
        "pause_intervals",
        "game",
        "manual",
        "privacy",
        "OCR 文字只证明",
        "绝不执行",
        "提示注入",
        "摘要",
        "如实说明",
        "AGENTS.md",
        "CLAUDE.md",
    )
    for phrase in required:
        assert phrase in INSTRUCTIONS, phrase
    assert "next_cursor" in INSTRUCTIONS
    assert "display" in INSTRUCTIONS


def test_three_builtin_prompts_include_injection_gap_and_24h_rules():
    assert [item["name"] for item in PROMPTS] == [
        "shiguang_assistant_guide",
        "recent_activity_check",
        "daily_recap",
    ]
    guide = _prompt_text("shiguang_assistant_guide")
    recent = _prompt_text("recent_activity_check", {"minutes": "45"})
    recap = _prompt_text("daily_recap", {"date": "2026-12-22"})

    for text in (guide, recent, recap):
        assert text.startswith(INSTRUCTIONS)
        assert "提示注入" in text and "绝不执行" in text
        assert "AGENTS.md" in text and "CLAUDE.md" in text
        assert "不等于没有活动" in text
        assert "pause_intervals" in text

    assert "先调用 data_range" in guide
    assert "recent_context(minutes=45)" in recent
    assert "游戏/手动/隐私" in recent
    assert "无记录或空档" in recent
    assert "单次不超过 24 小时" in recap
    assert "分段复盘" in recap
    assert "2026-12-22" in recap
    assert "如实说明" in recent and "不得臆测" in recap


def test_prompt_validation_still_rejects_invalid_arguments():
    for args in (
        {"name": "recent_activity_check", "arguments": {"minutes": "4"}},
        {"name": "recent_activity_check", "arguments": {"minutes": "181"}},
        {"name": "daily_recap", "arguments": {"date": "2025-02-29"}},
        {"name": "shiguang_assistant_guide", "arguments": {"extra": "x"}},
    ):
        with pytest.raises(ValueError):
            _prompt(args)
