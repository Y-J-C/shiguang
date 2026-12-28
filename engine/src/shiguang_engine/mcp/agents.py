"""Per-client authorization. The service lock serializes mutations and final response checks."""

from contextlib import closing, suppress
from dataclasses import asdict, dataclass, field, replace
import hmac
import json
import re
import secrets
from time import time_ns

from .exposure import ExposureBudget
from .tools import Scope

SERVICE = "Shiguang.MCP"
LEGACY = "legacy-default"
FLAGS = ("allow_titles", "allow_uia", "allow_ocr", "allow_ocr_lines", "allow_visual")
FIELDS = {*FLAGS, "display_name", "client_type", "window_hours", "preset", "allowed_apps",
          "excluded_apps", "max_excerpt_chars", "max_excerpt_lines",
          "unrestricted", "redact_sensitive", "use_default_exclusions"}
WINDOW_HOURS = (1, 6, 24, 168, 720, 8760)
PRESETS = {
    "overview": (False, False, False, False, False),
    "titles": (True, False, False, False, False),
    "excerpts": (True, True, True, False, False),
    "full": (True, True, True, True, True),
}


@dataclass(eq=False)
class AgentGrant:
    agent_id: str
    revision: int
    scope: Scope
    budget: ExposureBudget
    agent_name: str = ""
    request_id: str = field(default_factory=lambda: secrets.token_hex(16))
    cancellations: set = field(default_factory=set)


def _now():
    return time_ns() // 1_000_000


def _account(identifier):
    return "default" if identifier == LEGACY else f"agents/{identifier}"


def _label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128 or not value.isprintable():
        raise ValueError
    if "sg1." in value:
        raise ValueError
    return value.strip()


def _scope(row):
    values = json.loads(row["scope_json"])
    for key in ("allowed_apps", "excluded_apps", "excluded_title_keywords", "redacted_keywords", "fixed"):
        if values.get(key) is not None:
            values[key] = tuple(values[key])
    return Scope(**values)


def _updated(scope, payload):
    changes = {}
    if payload.keys() - FIELDS:
        raise ValueError
    if "window_hours" in payload:
        hours = payload["window_hours"]
        if type(hours) is not int or hours not in WINDOW_HOURS:
            raise ValueError
        changes.update(hours=hours, fixed=None)
    preset = payload.get("preset", "custom")
    if preset != "custom":
        if not isinstance(preset, str) or preset not in PRESETS:
            raise ValueError
        changes.update(zip(FLAGS, PRESETS[preset]))
        if preset == "full":
            changes.update(
                unrestricted=True,
                redact_sensitive=False,
                use_default_exclusions=False,
                max_excerpt_lines=2000,
                max_excerpt_chars=50_000,
            )
        else:
            changes.update(
                unrestricted=False,
                redact_sensitive=True,
                use_default_exclusions=True,
                max_excerpt_lines=min(scope.max_excerpt_lines, 3),
                max_excerpt_chars=min(scope.max_excerpt_chars, 600),
            )
    for key in FLAGS:
        if key in payload:
            if type(payload[key]) is not bool or (key in changes and changes[key] != payload[key]):
                raise ValueError
            changes[key] = payload[key]
    for key in ("unrestricted", "redact_sensitive", "use_default_exclusions"):
        if key in payload:
            if type(payload[key]) is not bool:
                raise ValueError
            changes[key] = payload[key]
    for key in ("allowed_apps", "excluded_apps"):
        if key in payload:
            values = payload[key]
            if not isinstance(values, list) or len(values) > 200:
                raise ValueError
            changes[key] = tuple(dict.fromkeys(map(_label, values)))
    target_unrestricted = changes.get("unrestricted", scope.unrestricted)
    if "unrestricted" in payload and preset == "custom":
        if target_unrestricted:
            changes.setdefault("max_excerpt_lines", max(scope.max_excerpt_lines, 500))
            changes.setdefault("max_excerpt_chars", max(scope.max_excerpt_chars, 50_000))
        else:
            changes.setdefault("max_excerpt_lines", min(scope.max_excerpt_lines, 3))
            changes.setdefault("max_excerpt_chars", min(scope.max_excerpt_chars, 600))
    max_lines = 2000 if target_unrestricted else 3
    max_chars = 100_000 if target_unrestricted else 600
    for key, maximum in (("max_excerpt_lines", max_lines), ("max_excerpt_chars", max_chars)):
        if key in payload:
            value = payload[key]
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError
            changes[key] = value
    return replace(scope, **changes)


def _public(row):
    scope = _scope(row)
    permissions = scope.permissions()
    flags = tuple(permissions[key.removeprefix("allow_")] for key in FLAGS)
    if scope.unrestricted and flags == PRESETS["full"]:
        preset = "full"
    elif not scope.unrestricted:
        preset = next((key for key, values in PRESETS.items() if key != "full" and values == flags), "custom")
    else:
        preset = "custom"
    return {**{key: row[key] for key in ("agent_id", "display_name", "client_type", "status",
                                         "revision", "last_used_ms", "revoked_ms")},
            "window_hours": scope.hours, "preset": preset, **dict(zip(FLAGS, flags)),
            "allowed_apps": list(scope.allowed_apps), "excluded_apps": list(scope.excluded_apps),
            "max_excerpt_lines": scope.max_excerpt_lines,
            "max_excerpt_chars": scope.max_excerpt_chars if scope.unrestricted else min(scope.max_excerpt_chars, 600),
            "unrestricted": scope.unrestricted,
            "redact_sensitive": scope.redact_sensitive,
            "use_default_exclusions": scope.use_default_exclusions}


class Agents:
    def __init__(self, service, vault):
        self.service = service
        self.storage = service.tools.storage
        self.vault = vault

    def row(self, identifier):
        with closing(self.storage._connect(read=True)) as db:
            return db.execute("SELECT * FROM agent_grants WHERE agent_id=?", (identifier,)).fetchone()

    def migrate(self, scope, enabled=False):
        with self.service.lock:
            if self.row(LEGACY) is not None:
                return
            try:
                present = enabled or self.vault.get(SERVICE, "default")
            except OSError:
                raise RuntimeError("vault_unavailable") from None
            if present:
                self._insert(LEGACY, "原有连接", "legacy", scope)

    def _insert(self, identifier, name, client, scope):
        now = _now()
        with self.storage.write() as db:
            db.execute("""INSERT INTO agent_grants
                (agent_id,display_name,client_type,credential_ref,status,scope_json,created_ms,updated_ms)
                VALUES (?,?,?,?,'active',?,?,?)""",
                       (identifier, name, client, f"{SERVICE}/{_account(identifier)}",
                        json.dumps(asdict(scope)), now, now))

    def legacy_scope(self):
        row = self.row(LEGACY)
        return _scope(row) if row and row["status"] == "active" else None

    def credential(self, identifier=LEGACY):
        """Read an active agent's credential from the vault for local diagnosis only."""
        row = self.row(identifier)
        if not row or row["status"] != "active":
            raise FileNotFoundError
        try:
            token = self.vault.get(SERVICE, _account(identifier))
        except OSError:
            raise RuntimeError("vault_unavailable") from None
        if not isinstance(token, str) or not token:
            raise PermissionError
        return token

    def diagnostic_credential(self, identifier=None):
        if identifier is not None:
            return self.credential(identifier)
        row = self.row(LEGACY)
        if row and row["status"] == "active":
            try:
                token = self.vault.get(SERVICE, _account(LEGACY))
            except OSError:
                raise RuntimeError("vault_unavailable") from None
            if isinstance(token, str) and token:
                return token
        for item in self.list():
            if item["status"] != "active":
                continue
            try:
                token = self.vault.get(SERVICE, _account(item["agent_id"]))
            except OSError:
                raise RuntimeError("vault_unavailable") from None
            if isinstance(token, str) and token:
                return token
        return None

    def list(self):
        with closing(self.storage._connect(read=True)) as db:
            return [_public(row) for row in db.execute("SELECT * FROM agent_grants ORDER BY created_ms,rowid")]

    def _store(self, identifier):
        secret = secrets.token_urlsafe(32)
        token = secret if identifier == LEGACY else f"sg1.{identifier}.{secret}"
        try:
            self.vault.set(SERVICE, _account(identifier), token)
        except OSError:
            raise RuntimeError("vault_unavailable") from None
        return token

    def create(self, payload):
        with self.service.lock:
            base = self.service.authorization()
            scope = _updated(Scope(base.dataset, hours=24, allow_titles=True, allow_ocr_lines=False,
                                   max_excerpt_chars=600, excluded_apps=base.excluded_apps,
                                   excluded_title_keywords=base.excluded_title_keywords,
                                   redacted_keywords=base.redacted_keywords), payload)
            identifier = secrets.token_hex(16)
            name = _label(payload.get("display_name", "新助手"))
            client = _label(payload.get("client_type", "mcp"))
            token = self._store(identifier)
            try:
                self._insert(identifier, name, client, scope)
            except Exception:
                with suppress(OSError):
                    self.vault.delete(SERVICE, _account(identifier))
                raise
            return {**_public(self.row(identifier)), "token": token}

    def change(self, identifier, action, payload=None, *, legacy_changes=None):
        with self.service.lock:
            row = self.row(identifier)
            if row is None or row["status"] != "active":
                raise FileNotFoundError
            now = _now()
            extra = {}
            if action == "update":
                scope = _scope(row)
                if legacy_changes is not None:
                    scope = replace(scope, **legacy_changes)
                else:
                    scope = _updated(scope, payload)
                name = _label(payload.get("display_name", row["display_name"]))
                client = _label(payload.get("client_type", row["client_type"]))
                fields = {"scope_json": json.dumps(asdict(scope)), "display_name": name, "client_type": client}
            elif action == "revoke":
                fields = {"status": "revoked", "revoked_ms": now}
            elif action == "rotate":
                fields = {}
            else:
                raise ValueError
            fields["updated_ms"] = now
            assignments = ",".join(f"{key}=?" for key in fields)
            with self.storage.write() as db:
                db.execute(f"UPDATE agent_grants SET {assignments},revision=revision+1 WHERE agent_id=?",
                           (*fields.values(), identifier))
                if action == "rotate":
                    extra["token"] = self._store(identifier)
            self.service.cancel_agent(identifier)
            if action == "revoke":
                try:
                    self.vault.delete(SERVICE, _account(identifier))
                except OSError:
                    extra["cleanup_pending"] = True
            return {**_public(self.row(identifier)), **extra}

    def revoke_all(self):
        """Revoke every grant and remove all Shiguang.MCP vault slots."""

        with self.service.lock:
            rows = []
            with closing(self.storage._connect(read=True)) as db:
                rows = list(db.execute("SELECT * FROM agent_grants"))
            now = _now()
            with self.storage.write() as db:
                for row in rows:
                    if row["status"] == "active":
                        db.execute(
                            """UPDATE agent_grants
                               SET status='revoked', revoked_ms=?, updated_ms=?, revision=revision+1
                               WHERE agent_id=?""",
                            (now, now, row["agent_id"]),
                        )
            failed = 0
            accounts = {"default"}
            accounts.update(_account(row["agent_id"]) for row in rows)
            for account in accounts:
                try:
                    self.vault.delete(SERVICE, account)
                except OSError:
                    failed += 1
            self.service.cancel_all()
            return {
                "revoked": sum(1 for row in rows if row["status"] == "active"),
                "credential_failures": failed,
            }

    def authenticate(self, candidate):
        match = re.fullmatch(rb"sg1\.([a-f0-9]{32})\.[A-Za-z0-9_-]+", candidate)
        identifier = match[1].decode() if match else LEGACY
        if not match and candidate.startswith(b"sg1."):
            raise PermissionError
        row = self.row(identifier)
        if not row or row["status"] != "active":
            raise PermissionError
        expected = self.vault.get(SERVICE, _account(identifier))
        if not expected or not hmac.compare_digest(candidate, expected.encode("ascii")):
            raise PermissionError
        scope = _scope(row)
        with self.storage.write() as db:
            db.execute("UPDATE agent_grants SET last_used_ms=? WHERE agent_id=?", (_now(), identifier))
        return AgentGrant(
            identifier, row["revision"], scope, scope.budget, agent_name=row["display_name"]
        )
