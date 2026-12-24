"""Local privacy policy, redaction, and protected personal terms."""

from .capture_policy import (
    AppRule,
    CaptureDecision,
    CaptureLevel,
    CapturePolicy,
    PrivacyConfig,
    PrivacyGuard,
    normalize_app_name,
)
from .personal_terms import DPAPIProtector, PersonalTermStore, PrivacyStorageUnavailable, default_protector
from .redaction import (
    RULES_VERSION,
    PolicyRedactor,
    RedactionPolicy,
    RedactionResult,
    redact_ocr_result,
    redact_text,
)

__all__ = [
    "CaptureDecision",
    "CaptureLevel",
    "CapturePolicy",
    "AppRule",
    "DPAPIProtector",
    "PersonalTermStore",
    "PolicyRedactor",
    "PrivacyConfig",
    "PrivacyGuard",
    "PrivacyStorageUnavailable",
    "RULES_VERSION",
    "RedactionPolicy",
    "RedactionResult",
    "default_protector",
    "normalize_app_name",
    "redact_ocr_result",
    "redact_text",
]
