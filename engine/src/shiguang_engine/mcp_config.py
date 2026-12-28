"""Explicit MCP routing, scope and private-vision configuration."""

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from .mcp.server import (
    validate_allowed_hosts, validate_auth_header, validate_bind_host, validate_mount_path,
)
from .mcp.tools import Scope
from .privacy.capture_policy import AppRule, CaptureLevel, PrivacyConfig
from .privacy.redaction import RULES_VERSION

_TOP_KEYS = frozenset({"mcp", "vision", "capture", "privacy", "storage"})
_MCP_KEYS = frozenset({
    "dataset", "window_hours", "text", "host", "port", "path",
    "allowed_hosts", "auth_header", "vault_token", "agent_mode",
    "enabled", "allow_lan", "allow_titles", "allow_uia", "allow_ocr", "allow_ocr_lines", "allow_visual",
    "max_excerpt_chars", "max_excerpt_lines", "unrestricted",
    "excluded_apps", "excluded_title_keywords", "redacted_keywords",
    "use_default_exclusions", "redact_sensitive",
})
_VISION_KEYS = frozenset({
    "endpoint", "model", "vault_key", "allow_remote", "timeout", "max_tokens", "enable_thinking",
})
_CAPTURE_KEYS = frozenset({
    "display_mode", "selected_displays", "enabled", "game_mode_enabled", "game_mode_apps",
    "manual_paused", "manual_pause_until_ms",
})
_PRIVACY_KEYS = frozenset({
    "default_level", "protect_private_windows", "use_default_rules",
    "password_manager_level", "chat_app_level", "app_rules",
    "personal_terms_enabled", "redaction_version", "policy_revision",
})
_STORAGE_KEYS = frozenset({"image_retention_days", "max_media_mb"})
_IMAGE_RETENTION_DAYS = frozenset({0, 3, 7, 30})
_MIN_MEDIA_MB = 256
_MAX_MEDIA_MB = 102400
_MAX_SELECTED_DISPLAYS = 32
_MAX_GAME_MODE_APPS = 100


@dataclass(frozen=True)
class McpConfig:
    scope: Scope
    host: str = "127.0.0.1"
    port: int = 0
    path: str = "/mcp"
    allowed_hosts: tuple[str, ...] = ()
    auth_header: str | None = None
    vault_token: bool = False
    enabled: bool = False
    agent_mode: bool = False
    allow_lan: bool = False


@dataclass(frozen=True)
class VisionConfig:
    endpoint: str
    model: str = "qwen3.8"
    vault_key: bool = False
    allow_remote: bool = False
    timeout: float = 30
    max_tokens: int = 256
    enable_thinking: bool | None = None


@dataclass(frozen=True)
class CaptureConfig:
    display_mode: Literal["all", "selected"] = "all"
    selected_displays: tuple[str, ...] = ()
    enabled: bool = False
    game_mode_enabled: bool = True
    game_mode_apps: tuple[str, ...] = ()
    manual_paused: bool = False
    manual_pause_until_ms: int | None = None

    def __post_init__(self):
        if self.display_mode not in {"all", "selected"}:
            raise ValueError("Invalid capture display_mode")
        if type(self.enabled) is not bool:
            raise ValueError("Invalid capture enabled")
        if type(self.game_mode_enabled) is not bool:
            raise ValueError("Invalid capture game_mode_enabled")
        if type(self.manual_paused) is not bool:
            raise ValueError("Invalid capture manual_paused")
        if self.manual_pause_until_ms is not None:
            if type(self.manual_pause_until_ms) is not int or not 0 <= self.manual_pause_until_ms < 2**63:
                raise ValueError("Invalid capture manual_pause_until_ms")
            if not self.manual_paused:
                raise ValueError("Manual pause deadline requires manual_paused")
        if isinstance(self.game_mode_apps, str) or not isinstance(self.game_mode_apps, (list, tuple)):
            raise ValueError("Invalid capture game_mode_apps")
        if len(self.game_mode_apps) > _MAX_GAME_MODE_APPS:
            raise ValueError("Invalid capture game_mode_apps")
        game_apps = []
        for item in self.game_mode_apps:
            if not isinstance(item, str) or len(item) > 200 or "\0" in item:
                raise ValueError("Invalid capture game_mode_apps")
            value = item.strip()
            if not value:
                raise ValueError("Invalid capture game_mode_apps")
            if value not in game_apps:
                game_apps.append(value)
        if len(game_apps) > _MAX_GAME_MODE_APPS:
            raise ValueError("Invalid capture game_mode_apps")
        object.__setattr__(self, "game_mode_apps", tuple(game_apps))
        if isinstance(self.selected_displays, str) or not isinstance(self.selected_displays, (list, tuple)):
            raise ValueError("Invalid capture selected_displays")
        cleaned = []
        for item in self.selected_displays:
            if not isinstance(item, str) or len(item) > 200 or "\0" in item:
                raise ValueError("Invalid capture selected_displays")
            value = item.strip()
            if not value:
                raise ValueError("Invalid capture selected_displays")
            if value not in cleaned:
                cleaned.append(value)
        if len(cleaned) > _MAX_SELECTED_DISPLAYS:
            raise ValueError("Invalid capture selected_displays")
        if self.display_mode == "selected" and not cleaned:
            raise ValueError("Selected capture mode requires at least one display")
        object.__setattr__(self, "selected_displays", tuple(cleaned))


@dataclass(frozen=True)
class StoragePolicy:
    image_retention_days: int = 7
    max_media_mb: int = 10240

    def __post_init__(self):
        if type(self.image_retention_days) is not int or self.image_retention_days not in _IMAGE_RETENTION_DAYS:
            raise ValueError("Invalid storage image_retention_days")
        if type(self.max_media_mb) is not int or not _MIN_MEDIA_MB <= self.max_media_mb <= _MAX_MEDIA_MB:
            raise ValueError("Invalid storage max_media_mb")


@dataclass(frozen=True)
class ServiceConfig:
    mcp: McpConfig | None = None
    vision: VisionConfig | None = None
    capture: CaptureConfig | None = None
    privacy: PrivacyConfig | None = None
    storage: StoragePolicy | None = None


def _require_bool(section: dict, key: str, default: bool = False) -> bool:
    value = section.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"Expected boolean for {key}")
    return value


def _optional_bool(section: dict, key: str) -> bool | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not bool:
        raise ValueError(f"Expected boolean for {key}")
    return value


def _string_tuple(section: dict, key: str) -> tuple[str, ...]:
    raw = section.get(key, [])
    if not isinstance(raw, list) or len(raw) > 200:
        raise ValueError(f"Invalid {key}")
    result = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > 200 or "\0" in item:
            raise ValueError(f"Invalid {key}")
        result.append(item.strip())
    return tuple(dict.fromkeys(result))


def _string_tuple_limit(section: dict, key: str, maximum: int) -> tuple[str, ...]:
    raw = section.get(key, [])
    if not isinstance(raw, list) or len(raw) > maximum:
        raise ValueError(f"Invalid {key}")
    result = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > 200 or "\0" in item:
            raise ValueError(f"Invalid {key}")
        value = item.strip()
        if value not in result:
            result.append(value)
    return tuple(result)


def _require_mapping(value, allowed_keys: frozenset[str]) -> dict:
    if not isinstance(value, dict) or value.keys() - allowed_keys:
        raise ValueError("Invalid service configuration keys")
    return value


def load_service_config(path: Path) -> ServiceConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("Unable to read service configuration") from None
    data = _require_mapping(raw, _TOP_KEYS)

    mcp = None
    if "mcp" in data and data["mcp"] is not None:
        section = _require_mapping(data["mcp"], _MCP_KEYS)
        dataset = section.get("dataset")
        hours = section.get("window_hours")
        if type(hours) not in (int, float):
            raise ValueError("Invalid MCP window_hours")
        max_excerpt_chars = section.get("max_excerpt_chars", 800)
        if type(max_excerpt_chars) is not int or not 1 <= max_excerpt_chars <= 100_000:
            raise ValueError("Invalid MCP max_excerpt_chars")
        max_excerpt_lines = section.get("max_excerpt_lines", 3)
        if type(max_excerpt_lines) is not int or not 1 <= max_excerpt_lines <= 2_000:
            raise ValueError("Invalid MCP max_excerpt_lines")
        scope = Scope(
            dataset,
            hours=float(hours),
            text=_require_bool(section, "text", False),
            allow_titles=_optional_bool(section, "allow_titles"),
            allow_uia=_optional_bool(section, "allow_uia"),
            allow_ocr=_optional_bool(section, "allow_ocr"),
            allow_ocr_lines=_optional_bool(section, "allow_ocr_lines"),
            allow_visual=_require_bool(section, "allow_visual", False),
            max_excerpt_chars=max_excerpt_chars,
            max_excerpt_lines=max_excerpt_lines,
            unrestricted=_require_bool(section, "unrestricted", False),
            excluded_apps=_string_tuple(section, "excluded_apps"),
            excluded_title_keywords=_string_tuple(section, "excluded_title_keywords"),
            redacted_keywords=_string_tuple(section, "redacted_keywords"),
            use_default_exclusions=_require_bool(section, "use_default_exclusions", True),
            redact_sensitive=_require_bool(section, "redact_sensitive", True),
        )
        host = validate_bind_host(section.get("host", "127.0.0.1"))
        port = section.get("port", 0)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Invalid MCP port")
        mount_path = validate_mount_path(section.get("path", "/mcp"))
        allowed_raw = section.get("allowed_hosts", [])
        if not isinstance(allowed_raw, list):
            raise ValueError("Invalid MCP allowed_hosts")
        mcp = McpConfig(
            scope=scope,
            host=host,
            port=port,
            path=mount_path,
            allowed_hosts=validate_allowed_hosts(allowed_raw),
            auth_header=validate_auth_header(section.get("auth_header")),
            vault_token=_require_bool(section, "vault_token", False),
            agent_mode=_require_bool(section, "agent_mode", False),
            enabled=_require_bool(section, "enabled", False),
            allow_lan=_require_bool(section, "allow_lan", False),
        )

    vision = None
    if "vision" in data and data["vision"] is not None:
        if mcp is None:
            raise ValueError("Vision requires an explicit MCP scope")
        section = _require_mapping(data["vision"], _VISION_KEYS)
        endpoint = section.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise ValueError("Missing vision endpoint")
        model = section.get("model", "qwen3.8")
        if not isinstance(model, str):
            raise ValueError("Invalid vision model")
        timeout = section.get("timeout", 30)
        if type(timeout) not in (int, float) or not 1 <= timeout <= 120:
            raise ValueError("Invalid vision timeout")
        max_tokens = section.get("max_tokens", 256)
        if type(max_tokens) is not int or not 64 <= max_tokens <= 4096:
            raise ValueError("Invalid vision max_tokens")
        enable_thinking = section.get("enable_thinking")
        if enable_thinking is not None and type(enable_thinking) is not bool:
            raise ValueError("Invalid vision enable_thinking")
        vision = VisionConfig(
            endpoint=endpoint,
            model=model,
            vault_key=_require_bool(section, "vault_key", False),
            allow_remote=_require_bool(section, "allow_remote", False),
            timeout=timeout,
            max_tokens=max_tokens,
            enable_thinking=enable_thinking,
        )

    capture = None
    if "capture" in data and data["capture"] is not None:
        section = _require_mapping(data["capture"], _CAPTURE_KEYS)
        selected = section.get("selected_displays", [])
        if not isinstance(selected, list):
            raise ValueError("Invalid capture selected_displays")
        capture = CaptureConfig(
            section.get("display_mode", "all"),
            tuple(selected),
            _require_bool(section, "enabled", False),
            _require_bool(section, "game_mode_enabled", True),
            _string_tuple_limit(section, "game_mode_apps", _MAX_GAME_MODE_APPS),
            _require_bool(section, "manual_paused", False),
            section.get("manual_pause_until_ms"),
        )

    privacy = None
    if "privacy" in data and data["privacy"] is not None:
        section = _require_mapping(data["privacy"], _PRIVACY_KEYS)
        raw_rules = section.get("app_rules", [])
        if not isinstance(raw_rules, list):
            raise ValueError("Invalid privacy app_rules")
        rules = []
        for item in raw_rules:
            if not isinstance(item, dict) or set(item) - {"match", "level"} or "match" not in item:
                raise ValueError("Invalid privacy app_rules")
            rules.append(AppRule(item["match"], item.get("level", "content")))
        privacy = PrivacyConfig(
            default_level=section.get("default_level", "content"),
            protect_private_windows=_require_bool(section, "protect_private_windows", True),
            use_default_rules=_require_bool(section, "use_default_rules", True),
            password_manager_level=section.get("password_manager_level", "deny"),
            chat_app_level=section.get("chat_app_level", "usage"),
            app_rules=tuple(rules),
            personal_terms_enabled=_require_bool(section, "personal_terms_enabled", True),
            redaction_version=section.get("redaction_version", RULES_VERSION),
            policy_revision=section.get("policy_revision", 0),
        )

    storage = None
    if "storage" in data and data["storage"] is not None:
        section = _require_mapping(data["storage"], _STORAGE_KEYS)
        storage = StoragePolicy(
            image_retention_days=section.get("image_retention_days", 7),
            max_media_mb=section.get("max_media_mb", 10240),
        )

    return ServiceConfig(mcp=mcp, vision=vision, capture=capture, privacy=privacy, storage=storage)


def mcp_config_summary(config: McpConfig) -> dict:
    scope = config.scope
    return {
        "host": config.host,
        "port": config.port,
        "path": config.path,
        "allow_lan": config.allow_lan,
        "window_hours": scope.hours,
        "allow_titles": scope.effective_allow_titles,
        "allow_uia": scope.effective_allow_uia,
        "allow_ocr": scope.effective_allow_ocr,
        "allow_ocr_lines": scope.effective_allow_ocr_lines,
        "allow_visual": scope.allow_visual,
        "excluded_apps": list(scope.excluded_apps),
        "excluded_title_keywords": list(scope.excluded_title_keywords),
        "redacted_keywords": list(scope.redacted_keywords),
        "allowed_hosts": list(config.allowed_hosts),
        "redact_sensitive": scope.redact_sensitive,
        "use_default_exclusions": scope.use_default_exclusions,
        "max_excerpt_chars": scope.max_excerpt_chars,
        "max_excerpt_lines": scope.max_excerpt_lines,
        "unrestricted": scope.unrestricted,
        "auth_header": config.auth_header,
        "vault_token": config.vault_token,
        "dataset": scope.dataset,
        "text": scope.text,
    }


def _mcp_section(config: McpConfig) -> dict:
    scope = config.scope
    return {
        "dataset": scope.dataset,
        "window_hours": scope.hours,
        "text": scope.text,
        "enabled": config.enabled,
        "host": config.host,
        "port": config.port,
        "path": config.path,
        "allow_lan": config.allow_lan,
        "allowed_hosts": list(config.allowed_hosts),
        "auth_header": config.auth_header,
        "vault_token": config.vault_token,
        **({"agent_mode": True} if config.agent_mode else {}),
        "allow_titles": scope.allow_titles,
        "allow_uia": scope.allow_uia,
        "allow_ocr": scope.allow_ocr,
        "allow_ocr_lines": scope.allow_ocr_lines,
        "allow_visual": scope.allow_visual,
        "max_excerpt_chars": scope.max_excerpt_chars,
        **({"max_excerpt_lines": scope.max_excerpt_lines} if scope.max_excerpt_lines != 3 else {}),
        **({"unrestricted": True} if scope.unrestricted else {}),
        "excluded_apps": list(scope.excluded_apps),
        "excluded_title_keywords": list(scope.excluded_title_keywords),
        "redacted_keywords": list(scope.redacted_keywords),
        "use_default_exclusions": scope.use_default_exclusions,
        "redact_sensitive": scope.redact_sensitive,
    }


def _capture_section(config: CaptureConfig) -> dict:
    section = {
        "display_mode": config.display_mode,
        "selected_displays": list(config.selected_displays),
        "enabled": config.enabled,
        "game_mode_enabled": config.game_mode_enabled,
        "game_mode_apps": list(config.game_mode_apps),
    }
    if config.manual_paused:
        section["manual_paused"] = True
        section["manual_pause_until_ms"] = config.manual_pause_until_ms
    return section


def _privacy_section(config: PrivacyConfig) -> dict:
    return config.to_dict()


def _storage_section(config: StoragePolicy) -> dict:
    return {
        "image_retention_days": config.image_retention_days,
        "max_media_mb": config.max_media_mb,
    }


def _read_existing_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("Unable to read service configuration") from None
    return _require_mapping(raw, _TOP_KEYS)


def _write_service_config(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    temp_name = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temp_name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except OSError:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise


def save_mcp_config(path: Path, config: McpConfig) -> None:
    path = Path(path)
    data = _read_existing_config(path)
    preserved = {key: data[key] for key in ("vision", "capture", "privacy", "storage") if key in data}
    preserved["mcp"] = _mcp_section(config)
    _write_service_config(path, preserved)


def save_capture_config(path: Path, config: CaptureConfig) -> None:
    if not isinstance(config, CaptureConfig):
        raise ValueError("Invalid capture configuration")
    path = Path(path)
    data = _read_existing_config(path)
    preserved = {key: data[key] for key in ("mcp", "vision", "privacy", "storage") if key in data}
    preserved["capture"] = _capture_section(config)
    _write_service_config(path, preserved)


def save_privacy_config(path: Path, config: PrivacyConfig) -> None:
    if not isinstance(config, PrivacyConfig):
        raise ValueError("Invalid privacy configuration")
    path = Path(path)
    data = _read_existing_config(path)
    preserved = {key: data[key] for key in ("mcp", "vision", "capture", "storage") if key in data}
    preserved["privacy"] = _privacy_section(config)
    _write_service_config(path, preserved)


def save_storage_config(path: Path, config: StoragePolicy) -> None:
    if not isinstance(config, StoragePolicy):
        raise ValueError("Invalid storage configuration")
    path = Path(path)
    data = _read_existing_config(path)
    preserved = {key: data[key] for key in ("mcp", "vision", "capture", "privacy") if key in data}
    preserved["storage"] = _storage_section(config)
    _write_service_config(path, preserved)


def update_capture_config(path: Path, **changes) -> CaptureConfig:
    current = load_service_config(path).capture or CaptureConfig()
    updated = replace(current, **changes)
    save_capture_config(path, updated)
    return updated


def update_privacy_config(path: Path, **changes) -> PrivacyConfig:
    current = load_service_config(path).privacy or PrivacyConfig()
    updated = replace(current, **changes)
    save_privacy_config(path, updated)
    return updated


def update_storage_policy(path: Path, **changes) -> StoragePolicy:
    current = load_service_config(path).storage or StoragePolicy()
    updated = replace(current, **changes)
    save_storage_config(path, updated)
    return updated
