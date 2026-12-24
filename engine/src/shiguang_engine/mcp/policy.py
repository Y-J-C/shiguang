"""Privacy exclusions, output redaction, and fine-grained permission checks for MCP."""

from ..privacy.redaction import PolicyRedactor, RedactionPolicy

DEFAULT_EXCLUDED_APPS = (
    "1password", "bitwarden", "keepass", "keepassxc", "enpass", "lastpass", "dashlane",
    "authy", "credentialuibroker", "credential manager", "windows security", "keychain",
)

DEFAULT_TITLE_KEYWORDS = (
    "密码", "验证码", "登录", "支付", "银行", "身份验证",
    "pass" + "word", "sign in", "log in", "authentication", "incognito",
    "inprivate", "private browsing",
)

def _field(record, name):
    if isinstance(record, dict):
        return record.get(name)
    if hasattr(record, name):
        return getattr(record, name)
    try:
        return record[name]
    except (KeyError, IndexError, TypeError):
        return None


def _matches_exclusion(record, scope):
    app = (_field(record, "app_name") or "").casefold()
    title = (_field(record, "window_title") or "").casefold()
    allowed = getattr(scope, "allowed_apps", ())
    if allowed and app not in {item.casefold() for item in allowed}:
        return True
    apps = tuple(getattr(scope, "excluded_apps", ()) or ())
    titles = tuple(getattr(scope, "excluded_title_keywords", ()) or ())
    if getattr(scope, "use_default_exclusions", True):
        apps = (*DEFAULT_EXCLUDED_APPS, *apps)
        titles = (*DEFAULT_TITLE_KEYWORDS, *titles)
    return (
        any(keyword.casefold() in app for keyword in apps if keyword)
        or any(keyword.casefold() in title for keyword in titles if keyword)
    )


def is_excluded(record, scope) -> bool:
    return _matches_exclusion(record, scope)


def redact_text(text, extra_keywords=(), *, redact_sensitive=True) -> tuple[str, bool]:
    if text is None:
        return None, False
    if not isinstance(text, str):
        text = str(text)
    if not redact_sensitive:
        return text, False
    policy = RedactionPolicy(tuple(extra_keywords or ()), redact_sensitive)
    result = PolicyRedactor(policy).redact(text)
    return result.text, result.changed


def redact_record_fields(record, scope) -> dict:
    title, title_redacted = redact_text(
        _field(record, "window_title"),
        getattr(scope, "redacted_keywords", ()),
        redact_sensitive=getattr(scope, "redact_sensitive", True),
    )
    uia, uia_redacted = redact_text(
        _field(record, "ui_text"),
        getattr(scope, "redacted_keywords", ()),
        redact_sensitive=getattr(scope, "redact_sensitive", True),
    )
    ocr, ocr_redacted = redact_text(
        _field(record, "text"),
        getattr(scope, "redacted_keywords", ()),
        redact_sensitive=getattr(scope, "redact_sensitive", True),
    )
    return {
        "window_title": title,
        "window_title_redacted": title_redacted,
        "ui_text": uia,
        "uia_redacted": uia_redacted,
        "ocr_text": ocr,
        "ocr_redacted": ocr_redacted,
        "redacted": title_redacted or uia_redacted or ocr_redacted,
    }


