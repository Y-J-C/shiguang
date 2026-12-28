"""Four-level application capture policy and the shared hot-reloadable privacy guard."""

from __future__ import annotations

from dataclasses import dataclass, replace
import ntpath
from threading import RLock
from typing import Iterable, Literal

from .redaction import PolicyRedactor, RedactionPolicy, RedactionResult, RULES_VERSION

CaptureLevel = Literal["deny", "usage", "title", "content"]
CAPTURE_LEVELS: tuple[CaptureLevel, ...] = ("deny", "usage", "title", "content")
MAX_APP_RULES = 200


def normalize_app_name(value: str | None) -> str:
    """Normalize an executable name or path to a lowercase basename ending in .exe."""

    if not isinstance(value, str):
        return ""
    cleaned = value.strip().replace("/", "\\").rstrip(".")
    if not cleaned:
        return ""
    base = ntpath.basename(cleaned).strip().lower()
    if not base:
        return ""
    if not base.endswith(".exe"):
        base = f"{base}.exe"
    return base


_DENY_APP_NAMES = (
    "1Password", "Bitwarden", "KeePass", "KeePassXC", "KeePassX", "KeePass2",
    "Enpass", "LastPass", "Dashlane", "Authy", "CredentialUIBroker", "Credential Manager",
    "Windows Security", "SecHealthUI", "SecurityHealthHost", "SecurityHealthSystray",
    "LogonUI", "consent", "Keychain", "Keeper", "NordPass", "Proton Pass", "RoboForm",
)
BUILTIN_DENY_APPS = frozenset(normalize_app_name(name) for name in _DENY_APP_NAMES)

_USAGE_APP_NAMES = (
    "WeChat", "Weixin", "WeChatAppEx", "WeChatWork", "WXWork", "WeCom",
    "QQ", "QQNT", "TIM", "Telegram", "TelegramDesktop", "Discord",
    "DingTalk", "Feishu", "Lark", "Slack", "WhatsApp", "Signal",
    "Messenger", "LINE", "Skype", "Teams", "ms-teams",
)
BUILTIN_USAGE_APPS = frozenset(normalize_app_name(name) for name in _USAGE_APP_NAMES)

PRIVATE_TITLE_KEYWORDS = (
    "无痕", "隐私浏览", "私密浏览", "隐身", "密码", "验证码", "校验码", "动态码",
    "银行卡", "银行", "支付", "付款", "身份验证",
    "password", "passcode", "inprivate", "incognito", "private browsing",
    "private window", "verification code", "one-time code", "2fa", "authentication code",
)


def _field(record, name):
    if record is None:
        return None
    if isinstance(record, dict):
        return record.get(name)
    if hasattr(record, name):
        return getattr(record, name)
    try:
        return record[name]
    except (KeyError, IndexError, TypeError):
        return None


@dataclass(frozen=True)
class AppRule:
    match: str
    level: CaptureLevel = "content"

    def __post_init__(self):
        normalized = normalize_app_name(self.match)
        if not normalized or len(normalized) > 260 or "\0" in normalized:
            raise ValueError("Invalid application rule")
        if self.level not in CAPTURE_LEVELS:
            raise ValueError("Invalid capture level")
        object.__setattr__(self, "match", normalized)


@dataclass(frozen=True)
class CaptureDecision:
    level: CaptureLevel
    reason: str
    allow_pixels: bool
    allow_uia: bool
    allow_ocr: bool
    allow_original: bool
    policy_revision: int


@dataclass(frozen=True)
class CapturePolicy:
    default_level: CaptureLevel = "content"
    protect_private_windows: bool = True
    use_default_rules: bool = True
    app_rules: tuple[AppRule, ...] = ()
    policy_revision: int = 0
    password_manager_level: CaptureLevel = "deny"
    chat_app_level: CaptureLevel = "usage"

    def _decision(self, level: CaptureLevel, reason: str) -> CaptureDecision:
        allowed = level == "content"
        return CaptureDecision(
            level, reason, allowed, allowed, allowed, allowed, self.policy_revision,
        )

    def _matches_private_title(self, title: str) -> bool:
        folded = title.casefold()
        return any(keyword.casefold() in folded for keyword in PRIVATE_TITLE_KEYWORDS)

    def decide(self, identity) -> CaptureDecision:
        raw_app = _field(identity, "app_name") or _field(identity, "executable_path")
        app = normalize_app_name(raw_app)
        title = _field(identity, "window_title")

        if self.protect_private_windows and isinstance(title, str) and title.strip():
            if self._matches_private_title(title):
                return self._decision("deny", "sensitive_window")

        for rule in self.app_rules:
            if rule.match == app:
                return self._decision(rule.level, "user_rule")

        if self.use_default_rules:
            if app in BUILTIN_DENY_APPS:
                return self._decision(self.password_manager_level, "builtin_deny_app")
            if app in BUILTIN_USAGE_APPS:
                return self._decision(self.chat_app_level, "builtin_usage_app")

        return self._decision(self.default_level, "default")


@dataclass(frozen=True)
class PrivacyConfig:
    default_level: CaptureLevel = "content"
    protect_private_windows: bool = True
    use_default_rules: bool = True
    app_rules: tuple[AppRule, ...] = ()
    personal_terms_enabled: bool = True
    redaction_version: int = RULES_VERSION
    policy_revision: int = 0
    password_manager_level: CaptureLevel = "deny"
    chat_app_level: CaptureLevel = "usage"

    def __post_init__(self):
        if self.default_level not in CAPTURE_LEVELS:
            raise ValueError("Invalid privacy default_level")
        if self.password_manager_level not in CAPTURE_LEVELS:
            raise ValueError("Invalid privacy password_manager_level")
        if self.chat_app_level not in CAPTURE_LEVELS:
            raise ValueError("Invalid privacy chat_app_level")
        for name in ("protect_private_windows", "use_default_rules", "personal_terms_enabled"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"Invalid privacy {name}")
        raw = self.app_rules
        if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
            raise ValueError("Invalid privacy app_rules")
        if len(raw) > MAX_APP_RULES:
            raise ValueError("Too many privacy app_rules")
        normalized: list[AppRule] = []
        order: dict[str, int] = {}
        for item in raw:
            if isinstance(item, AppRule):
                rule = item
            elif isinstance(item, dict) and set(item) <= {"match", "level"} and "match" in item:
                rule = AppRule(item.get("match"), item.get("level", "content"))
            else:
                raise ValueError("Invalid privacy app_rules")
            if rule.match in order:
                normalized[order[rule.match]] = rule
            else:
                order[rule.match] = len(normalized)
                normalized.append(rule)
        object.__setattr__(self, "app_rules", tuple(normalized))
        if type(self.redaction_version) is not int or not 0 <= self.redaction_version <= 1000:
            raise ValueError("Invalid privacy redaction_version")
        if type(self.policy_revision) is not int or not 0 <= self.policy_revision < 2**63:
            raise ValueError("Invalid privacy policy_revision")

    def policy(self) -> CapturePolicy:
        return CapturePolicy(
            self.default_level, self.protect_private_windows, self.use_default_rules,
            self.app_rules, self.policy_revision,
            self.password_manager_level, self.chat_app_level,
        )

    def to_dict(self) -> dict:
        return {
            "default_level": self.default_level,
            "protect_private_windows": self.protect_private_windows,
            "use_default_rules": self.use_default_rules,
            "password_manager_level": self.password_manager_level,
            "chat_app_level": self.chat_app_level,
            "app_rules": [{"match": rule.match, "level": rule.level} for rule in self.app_rules],
            "personal_terms_enabled": self.personal_terms_enabled,
            "redaction_version": self.redaction_version,
            "policy_revision": self.policy_revision,
        }


def _clean_terms(terms: Iterable[str]) -> tuple[str, ...]:
    policy = RedactionPolicy(tuple(terms or ()))
    return policy.personal_terms


class PrivacyGuard:
    """Thread-safe holder for the active policy, revision and redactor."""

    def __init__(self, config: PrivacyConfig | None = None, personal_terms: Iterable[str] = ()):
        self._lock = RLock()
        self._config = config if config is not None else PrivacyConfig()
        if not isinstance(self._config, PrivacyConfig):
            raise ValueError("Invalid privacy configuration")
        self._terms = _clean_terms(personal_terms)
        self._revision = self._config.policy_revision
        self._policy = self._config.policy()
        self._redactor = self._build_redactor(self._config, self._terms)

    @staticmethod
    def _build_redactor(config: PrivacyConfig, terms: tuple[str, ...]) -> PolicyRedactor:
        active_terms = terms if config.personal_terms_enabled else ()
        return PolicyRedactor(RedactionPolicy(active_terms, True))

    @property
    def config(self) -> PrivacyConfig:
        with self._lock:
            return self._config

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def personal_terms(self) -> tuple[str, ...]:
        with self._lock:
            return self._terms

    def snapshot(self) -> tuple[CapturePolicy, PolicyRedactor, int]:
        with self._lock:
            return self._policy, self._redactor, self._revision

    def redactor(self) -> PolicyRedactor:
        with self._lock:
            return self._redactor

    def update(self, config: PrivacyConfig, personal_terms: Iterable[str] | None = None) -> tuple[bool, int]:
        if not isinstance(config, PrivacyConfig):
            raise ValueError("Invalid privacy configuration")
        with self._lock:
            terms = self._terms if personal_terms is None else _clean_terms(personal_terms)
            candidate_policy = replace(config.policy(), policy_revision=0)
            current_policy = replace(self._policy, policy_revision=0)
            candidate_config = replace(config, policy_revision=0)
            current_config = replace(self._config, policy_revision=0)
            rules_changed = (
                candidate_policy != current_policy
                or candidate_config != current_config
                or terms != self._terms
            )
            revision = config.policy_revision
            if rules_changed and revision <= self._revision:
                revision = self._revision + 1
            if revision < self._revision:
                revision = self._revision
            effective_config = replace(config, policy_revision=revision)
            effective_policy = replace(config.policy(), policy_revision=revision)
            effective_redactor = self._build_redactor(effective_config, terms)
            changed = rules_changed or revision != self._revision
            self._config = effective_config
            self._terms = terms
            self._revision = revision
            self._policy = effective_policy
            self._redactor = effective_redactor
            return changed, revision

    def decide(self, identity) -> CaptureDecision:
        policy, _, _ = self.snapshot()
        return policy.decide(identity)

    def redact(self, text: str | None, *, field: str = "text") -> RedactionResult:
        return self.redactor().redact(text, field=field)
