"""Unified pre-persistence redaction rules with typed, non-reversible placeholders."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import json
import math
import re
from typing import Any, Iterable, Mapping

from .validators import (
    BANK_CARD_RE,
    ID_CARD_RE,
    has_known_bank_prefix,
    is_bank_card_number,
    is_valid_chinese_id,
)

RULES_VERSION = 1

PHONE = "[手机号]"
EMAIL = "[邮箱]"
ID_CARD = "[身份证]"
BANK_CARD = "[银行卡]"
VERIFICATION_CODE = "[验证码]"
STUDENT_ID = "[学号]"
EMPLOYEE_ID = "[工号]"
SECRET = "[密钥]"
URL_PARAM = "[URL参数]"
CUSTOM = "[自定义]"

_URL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])https?://[A-Za-z0-9\-._~:/?#@!$&'()*+,;=%{}\[\]|\\^]+"
)
_URL_TAIL_PUNCTUATION = ".,;:!?"
_BEARER_RE = re.compile(
    r"(?i)(\bAuthorization\s*:\s*Bearer\s+|\bBearer\s+)(?!\s*\[)([^\s\"',;<>]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\s*:\s*)(?!\s*(?:Bearer\b|\[))((?:[A-Za-z]+\s+)?[^\s,;\"'<>]+)"
)
_AGENT_TOKEN_RE = re.compile(r"sg1\.[a-f0-9]{32}\.[A-Za-z0-9_-]{43}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_TEMPLATE_SECRET_RE = re.compile(r"\{\{(?:SECRET|TOKEN|API_KEY|PASSWORD)_[A-Za-z0-9]+\}\}")
_KEY_PREFIX_RE = re.compile(
    r"(?i)\b(?:sk-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}"
    r"|ghu_[A-Za-z0-9]{10,}|ghs_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xoxb-[A-Za-z0-9-]{6,}|xoxp-[A-Za-z0-9-]{6,}"
    r"|AIza[0-9A-Za-z_-]{10,}|glpat-[A-Za-z0-9_-]{10,}|npm_[A-Za-z0-9]{10,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:pass(?:word|wd)|pwd|token|secret|api[_-]?key|access_token|refresh_token"
    r"|client_secret|private_key|cookie)\s*[:=]\s*)(?!\s*\[)(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;\"'<>，。；]+)"
)
_COOKIE_RE = re.compile(r"(?i)(\bCookie\s*:\s*)(?!\s*\[)([^\r\n]+)")
_VERIFICATION_RE = re.compile(
    r"(?i)((?:(?:短信验证码|验证码|校验码|动态码)\s*(?:为|是)?\s*[:：]?\s*"
    r"|\b(?:verification\s+code|verify\s+code|one[-\s]?time\s+(?:code|" + "pass" + "word)|otp|passcode"
    r"|2fa\s+code|security\s+code)\b\s*(?:is\s*)?[:：]?\s*))"
    r"(?<![0-9A-Za-z])(\d{4,8})(?![0-9A-Za-z])"
)
_STUDENT_ID_RE = re.compile(
    r"(?i)((?:学号|学生证号|学籍号|student\s*(?:id|number|no\.?)|studentid)\s*(?:为|是)?\s*[:：]?\s*)"
    r"([A-Za-z0-9][A-Za-z0-9_-]{2,19})(?![A-Za-z0-9_-])"
)
_EMPLOYEE_ID_RE = re.compile(
    r"(?i)((?:员工编号|员工号|职工号|工号|employee\s*(?:id|number|no\.?)|staff\s*(?:id|number|no\.?))\s*(?:为|是)?\s*[:：]?\s*)"
    r"([A-Za-z0-9][A-Za-z0-9_-]{2,19})(?![A-Za-z0-9_-])"
)
_EMAIL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+-])[A-Za-z0-9]+(?:[._%+-][A-Za-z0-9]+)*"
    r"@[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])"
)
_PHONE_RE = re.compile(r"(?<![0-9A-Za-z_])(?:\+?86[- ]?)?1[3-9]\d{9}(?![0-9A-Za-z_])")
_BANK_CONTEXT_RE = re.compile(
    r"(?i)(?:银行卡|银行|卡号|储蓄卡|信用卡|借记卡|bank\s*card|card\s*(?:no\.?|number)|支付卡|尾号)"
)
_DEV_LABEL_RE = re.compile(
    r"(?i)(?:[\"']?\b(?:run|request|trace|span|session|job|task|transaction|tx|correlation)[ _-]?id\b[\"']?\s*[:=]\s*[\"']?\s*$"
    r"|[\"']?\b(?:build|commit|timestamp|sha|hash|nonce|version|pid|port|uuid)\b[\"']?\s*[:=]\s*[\"']?\s*$"
    r"|[\"']?\bbuild[ _-]?number\b[\"']?\s*[:=]\s*[\"']?\s*$"
    r"|[\"']?\b(?:sha|commit)[ _-]?(?:1|256)?\b[\"']?\s*[:=]\s*[\"']?\s*$)"
)


@dataclass(frozen=True)
class RedactionPolicy:
    personal_terms: tuple[str, ...] = ()
    redact_sensitive: bool = True

    def __post_init__(self):
        raw = self.personal_terms
        if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
            raise ValueError("Invalid personal terms")
        if type(self.redact_sensitive) is not bool:
            raise ValueError("Invalid redact_sensitive flag")
        cleaned: list[str] = []
        seen: set[str] = set()
        for term in raw:
            if not isinstance(term, str):
                raise ValueError("Invalid personal term")
            value = term.strip()
            if not value:
                continue
            if len(value) > 200 or "\0" in value or any(ord(char) < 32 for char in value):
                raise ValueError("Invalid personal term")
            key = value.casefold()
            if key not in seen:
                seen.add(key)
                cleaned.append(value)
        object.__setattr__(self, "personal_terms", tuple(cleaned))


@dataclass(frozen=True)
class RedactionResult:
    text: str | None
    changed: bool
    counts: dict[str, int]
    rules_version: int = RULES_VERSION


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    replacement: str
    category: str
    priority: int
    extra_custom: int = 0


def _context_before(text: str, start: int, limit: int = 64) -> str:
    window = text[max(0, start - limit):start]
    return window.rsplit("\n", 1)[-1]


def _replace_terms(text: str, terms: Iterable[str]) -> tuple[str, int]:
    count = 0
    result = text
    for term in terms:
        if not term:
            continue
        pattern = re.compile(re.escape(term), re.IGNORECASE)

        def substitute(_match, *, _term=term):
            nonlocal count
            count += 1
            return CUSTOM

        result = pattern.sub(substitute, result)
    return result, count


def _iter_term_spans(text: str, terms: Iterable[str]):
    for term in terms:
        if not term:
            continue
        for match in re.finditer(re.escape(term), text, re.IGNORECASE):
            yield match.start(), match.end()


def _select_matches(matches: list[_Match]) -> list[_Match]:
    ordered = sorted(matches, key=lambda item: (item.priority, item.start, -(item.end - item.start)))
    selected: list[_Match] = []
    occupied: list[tuple[int, int]] = []
    for match in ordered:
        if any(match.start < end and match.end > start for start, end in occupied):
            continue
        selected.append(match)
        occupied.append((match.start, match.end))
    selected.sort(key=lambda item: item.start)
    return selected


def _fragment_is_sensitive(fragment: str) -> bool:
    if not fragment:
        return False
    if "=" in fragment or len(fragment) >= 24:
        return True
    return re.search(
        r"(?i)(token|secret|code|key|auth|session|" + "pass" + "word|credential|access)", fragment
    ) is not None


def _strip_url_tail(raw: str) -> tuple[str, str]:
    trailing = ""
    while raw and raw[-1] in _URL_TAIL_PUNCTUATION:
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    while raw.endswith(")") and raw.count(")") > raw.count("("):
        trailing = ")" + trailing
        raw = raw[:-1]
    while raw.endswith("]") and raw.count("]") > raw.count("["):
        trailing = "]" + trailing
        raw = raw[:-1]
    return raw, trailing


def _redact_url(raw: str, terms: Iterable[str]) -> tuple[str, int]:
    body, trailing = _strip_url_tail(raw)
    if "://" not in body:
        return raw, 0
    scheme, rest = body.split("://", 1)
    fragment = None
    if "#" in rest:
        rest, fragment = rest.split("#", 1)
    query = None
    if "?" in rest:
        rest, query = rest.split("?", 1)
    if "@" in rest.split("/", 1)[0]:
        userinfo, hostpath = rest.split("@", 1)
        if ":" in userinfo:
            user, _ = userinfo.split(":", 1)
            userinfo = f"{user}:{URL_PARAM}"
        rest = f"{userinfo}@{hostpath}"
    custom_count = 0
    rest, count = _replace_terms(rest, terms)
    custom_count += count
    if query is not None:
        parts = []
        for part in query.split("&"):
            if "=" in part:
                name, _value = part.split("=", 1)
                parts.append(f"{name}={URL_PARAM}")
            elif part:
                parts.append(URL_PARAM)
        rest = f"{rest}?{'&'.join(parts)}"
    result = f"{scheme}://{rest}"
    if fragment is not None:
        if _fragment_is_sensitive(fragment):
            result += f"#{URL_PARAM}"
        else:
            redacted_fragment, count = _replace_terms(fragment, terms)
            custom_count += count
            result += f"#{redacted_fragment}"
    return result + trailing, custom_count


def _normalize_box(value: Any) -> list[list[float]]:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        points = []
        valid = True
        for point in value:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                valid = False
                break
            if any(isinstance(coord, bool) or not isinstance(coord, (int, float)) or not math.isfinite(coord) for coord in point):
                valid = False
                break
            points.append([float(point[0]), float(point[1])])
        if valid:
            return points
    return [[0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]]


def _normalize_confidence(line: Mapping) -> float:
    value = line.get("confidence", line.get("score"))
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return 0.0


class PolicyRedactor:
    """Apply all structural and personal redaction rules without keeping mappings."""

    rules_version = RULES_VERSION

    def __init__(self, policy: RedactionPolicy | None = None):
        self.policy = policy or RedactionPolicy()

    def _structural_matches(self, text: str) -> list[_Match]:
        terms = self.policy.personal_terms
        matches: list[_Match] = []

        for match in _URL_RE.finditer(text):
            replacement, custom_count = _redact_url(match.group(0), terms)
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "url", 5, custom_count))

        for match in _BEARER_RE.finditer(text):
            replacement = match.group(1) + SECRET
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "secret", 10))

        for match in _AUTH_HEADER_RE.finditer(text):
            replacement = match.group(1) + SECRET
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "secret", 11))

        for match in _COOKIE_RE.finditer(text):
            replacement = match.group(1) + SECRET
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "secret", 9))

        for match in _KV_SECRET_RE.finditer(text):
            replacement = match.group(1) + SECRET
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "secret", 12))

        for pattern in (_AGENT_TOKEN_RE, _JWT_RE, _TEMPLATE_SECRET_RE, _KEY_PREFIX_RE):
            for match in pattern.finditer(text):
                matches.append(_Match(match.start(), match.end(), SECRET, "secret", 20))

        for match in _EMAIL_RE.finditer(text):
            matches.append(_Match(match.start(), match.end(), EMAIL, "email", 25))

        for match in _VERIFICATION_RE.finditer(text):
            replacement = match.group(1) + VERIFICATION_CODE
            if replacement != match.group(0):
                matches.append(_Match(match.start(), match.end(), replacement, "verification_code", 30))

        for pattern, placeholder, category, priority in (
            (_STUDENT_ID_RE, STUDENT_ID, "student_id", 32),
            (_EMPLOYEE_ID_RE, EMPLOYEE_ID, "employee_id", 33),
        ):
            for match in pattern.finditer(text):
                replacement = match.group(1) + placeholder
                if replacement != match.group(0):
                    matches.append(_Match(match.start(), match.end(), replacement, category, priority))

        for match in ID_CARD_RE.finditer(text):
            value = match.group(0)
            if not is_valid_chinese_id(value):
                continue
            if _DEV_LABEL_RE.search(_context_before(text, match.start())):
                continue
            matches.append(_Match(match.start(), match.end(), ID_CARD, "id_card", 35))

        for match in BANK_CARD_RE.finditer(text):
            value = match.group(0)
            if not is_bank_card_number(value):
                continue
            prefix = _context_before(text, match.start())
            if _DEV_LABEL_RE.search(prefix):
                continue
            if not (has_known_bank_prefix(value) or _BANK_CONTEXT_RE.search(prefix)):
                continue
            matches.append(_Match(match.start(), match.end(), BANK_CARD, "bank_card", 40))

        for match in _PHONE_RE.finditer(text):
            if _DEV_LABEL_RE.search(_context_before(text, match.start())):
                continue
            matches.append(_Match(match.start(), match.end(), PHONE, "phone", 45))

        return _select_matches(matches)

    def _custom_matches(self, text: str, occupied: list[tuple[int, int]]) -> list[_Match]:
        spans: list[tuple[int, int]] = []
        for start, end in _iter_term_spans(text, self.policy.personal_terms):
            if any(start < other_end and end > other_start for other_start, other_end in occupied):
                continue
            spans.append((start, end))
        selected: list[tuple[int, int]] = []
        for start, end in sorted(spans, key=lambda item: (item[0], -(item[1] - item[0]))):
            if any(start < other_end and end > other_start for other_start, other_end in selected):
                continue
            selected.append((start, end))
        return [_Match(start, end, CUSTOM, "custom", 0) for start, end in selected]

    def redact(self, text: str | None, *, field: str = "text") -> RedactionResult:
        if text is None:
            return RedactionResult(None, False, {}, RULES_VERSION)
        if not isinstance(text, str):
            text = str(text)
        if not self.policy.redact_sensitive:
            return RedactionResult(text, False, {}, RULES_VERSION)
        structural = self._structural_matches(text)
        occupied = [(item.start, item.end) for item in structural]
        custom = self._custom_matches(text, occupied)
        matches = sorted([*structural, *custom], key=lambda item: item.start)
        counts: dict[str, int] = {}
        for item in structural:
            counts[item.category] = counts.get(item.category, 0) + 1
            if item.extra_custom:
                counts["custom"] = counts.get("custom", 0) + item.extra_custom
        if custom:
            counts["custom"] = counts.get("custom", 0) + len(custom)
        if not matches:
            return RedactionResult(text, False, counts, RULES_VERSION)
        pieces: list[str] = []
        position = 0
        for item in matches:
            pieces.append(text[position:item.start])
            pieces.append(item.replacement)
            position = item.end
        pieces.append(text[position:])
        result = "".join(pieces)
        return RedactionResult(result, result != text, counts, RULES_VERSION)

    def _cross_line_matches(self, joined: str, offsets: list[int]) -> list[_Match]:
        if len(offsets) <= 2 or not joined:
            return []
        structural = self._structural_matches(joined)
        occupied = [(item.start, item.end) for item in structural]
        custom = self._custom_matches(joined, occupied)
        combined = sorted([*structural, *custom], key=lambda item: item.start)
        boundaries = offsets[1:-1]
        result = []
        for item in combined:
            if not any(item.start < boundary < item.end for boundary in boundaries):
                continue
            start_line = bisect_right(offsets, item.start) - 1
            end_line = bisect_right(offsets, item.end - 1) - 1
            if end_line - start_line > 1:
                continue
            result.append(item)
        return result

    def redact_ocr_result(self, result: Mapping | Any) -> tuple[dict, RedactionResult]:
        if not isinstance(result, Mapping):
            redaction = self.redact("" if result is None else str(result))
            payload = {"text": redaction.text or "", "lines": [], "redaction_version": RULES_VERSION}
            return payload, redaction
        raw_lines = result.get("lines")
        lines_input = [line for line in raw_lines if isinstance(line, Mapping)] if isinstance(raw_lines, (list, tuple)) else []
        original_text = result.get("text")
        if not isinstance(original_text, str):
            original_text = ""
        line_texts = [line.get("text") if isinstance(line.get("text"), str) else "" for line in lines_input]
        has_line_text = any("text" in line and isinstance(line.get("text"), str) for line in lines_input)

        counts: dict[str, int] = {}
        changed = False

        def record(redaction: RedactionResult) -> None:
            nonlocal changed
            changed = changed or redaction.changed
            for key, value in redaction.counts.items():
                counts[key] = counts.get(key, 0) + value

        if lines_input and has_line_text:
            joined = "".join(line_texts)
            offsets = [0]
            for line_text in line_texts:
                offsets.append(offsets[-1] + len(line_text))
            ranges: list[list[tuple[int, int, str]]] = [[] for _ in lines_input]
            for item in self._cross_line_matches(joined, offsets):
                start_line = bisect_right(offsets, item.start) - 1
                end_line = bisect_right(offsets, item.end - 1) - 1
                if start_line >= end_line:
                    continue
                local_start = item.start - offsets[start_line]
                local_end = item.end - offsets[end_line]
                for index in range(start_line + 1, end_line):
                    ranges[index].append((0, len(line_texts[index]), ""))
                ranges[start_line].append((local_start, len(line_texts[start_line]), item.replacement))
                ranges[end_line].append((0, local_end, ""))
                counts[item.category] = counts.get(item.category, 0) + 1
                if item.extra_custom:
                    counts["custom"] = counts.get("custom", 0) + item.extra_custom
                changed = True
            edited = []
            for original, line_ranges in zip(line_texts, ranges):
                result = original
                for start, end, replacement in sorted(line_ranges, key=lambda value: value[0], reverse=True):
                    result = result[:start] + replacement + result[end:]
                edited.append(result)
            final_lines = []
            rebuilt = []
            for original_line, line_text in zip(lines_input, edited):
                redaction = self.redact(line_text)
                record(redaction)
                redacted_text = redaction.text or ""
                rebuilt.append(redacted_text)
                final_lines.append({
                    "text": redacted_text,
                    "box": _normalize_box(original_line.get("box")),
                    "confidence": _normalize_confidence(original_line),
                })
            text_output = "\n".join(rebuilt)
        else:
            redaction = self.redact(original_text)
            record(redaction)
            text_output = redaction.text or ""
            final_lines = [
                {
                    "text": "",
                    "box": _normalize_box(line.get("box")),
                    "confidence": _normalize_confidence(line),
                }
                for line in lines_input
            ]
        payload = {"text": text_output, "lines": final_lines, "redaction_version": RULES_VERSION}
        return payload, RedactionResult(text_output, changed, {k: v for k, v in counts.items() if v}, RULES_VERSION)


def redact_text(
    text: str | None,
    *,
    policy: RedactionPolicy | None = None,
    personal_terms: Iterable[str] = (),
    redact_sensitive: bool = True,
    field: str = "text",
) -> RedactionResult:
    if policy is None:
        policy = RedactionPolicy(tuple(personal_terms or ()), redact_sensitive)
    return PolicyRedactor(policy).redact(text, field=field)


def redact_ocr_result(
    result: Mapping | Any,
    *,
    policy: RedactionPolicy | None = None,
    personal_terms: Iterable[str] = (),
    redact_sensitive: bool = True,
) -> dict:
    if policy is None:
        policy = RedactionPolicy(tuple(personal_terms or ()), redact_sensitive)
    return PolicyRedactor(policy).redact_ocr_result(result)[0]


def redact_result_json(redactor: PolicyRedactor | None, raw: str) -> str:
    """Redact an OCR JSON payload, preserving non-OCR payloads unchanged."""

    if redactor is None or not isinstance(raw, str) or raw in ("", "{}"):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return redactor.redact(raw, field="result").text or ""
    if isinstance(parsed, dict):
        return json.dumps(
            redactor.redact_ocr_result(parsed)[0], ensure_ascii=False, allow_nan=False
        )
    return json.dumps(
        {"text": redactor.redact(raw, field="result").text or "", "lines": [], "redaction_version": RULES_VERSION},
        ensure_ascii=False, allow_nan=False,
    )
