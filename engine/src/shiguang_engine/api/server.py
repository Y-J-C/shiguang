from dataclasses import asdict, replace
from contextlib import closing
import gzip
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from sqlite3 import Error as DatabaseError
from threading import Lock
from time import time_ns
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfoNotFoundError

from .. import __version__
from ..contracts import CaptureState, FrameDetail
from ..mcp_config import (
    CaptureConfig, McpConfig, StoragePolicy, mcp_config_summary, save_capture_config,
    save_mcp_config, save_storage_config,
)
from ..mcp.server import (
    DIAGNOSE_STEPS, probe_mcp, validate_allowed_hosts, validate_auth_header, validate_bind_host,
    validate_mount_path,
)
from ..mcp.audit import AccessAudit, AuditUnavailable
from ..mcp.tools import DATASETS, Scope
from ..mcp.agents import FIELDS, LEGACY
from ..privacy.capture_policy import AppRule, CAPTURE_LEVELS, PrivacyConfig, PrivacyGuard
from ..privacy.personal_terms import PersonalTermStore, PrivacyStorageUnavailable
from ..privacy.redaction import RULES_VERSION
from ..capture.grabber import _display_sort_key
from ..storage.coverage import coverage_for_day
from ..storage.database import day_bounds
from ..storage.maintenance import MaintenanceManager
from ..storage.retention import RetentionManager


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.payload = {"code": code, "message": message}


def _date_bounds(date, timezone):
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError
    if not isinstance(timezone, str) or not timezone:
        raise ValueError
    return day_bounds(date, timezone)


def _integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,19}", value):
        raise ValueError
    number = int(value)
    if not -(2**63) <= number < 2**63:
        raise ValueError
    return number


def _now_ms():
    return time_ns() // 1_000_000


def _display_position(display, primary):
    if display.primary:
        return "主屏"
    if primary is None:
        return ""
    left, top, right, bottom = display.bounds
    primary_left, primary_top, primary_right, primary_bottom = primary.bounds
    dx = (left + right) - (primary_left + primary_right)
    dy = (top + bottom) - (primary_top + primary_bottom)
    if dx == 0 and dy == 0:
        return "重叠"
    if abs(dx) >= abs(dy):
        return "左侧" if dx < 0 else "右侧"
    return "上方" if dy < 0 else "下方"


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def __init__(self, storage, *, capture_factory=None, mcp=None, origins=(),
                 mcp_config=None, service_config_path=None, capture_config=None,
                 display_enumerator=None, privacy_config=None, personal_terms=None,
                 privacy_guard=None, storage_policy=None, retention_manager=None,
                 maintenance_manager=None, maintenance_clock=None):
        self.storage = storage
        self.capture_factory = capture_factory
        self.capture = None
        self.capture_action_lock = Lock()
        self.capture_lock = Lock()
        self.service_config_lock = Lock()
        self.capture_config = capture_config if capture_config is not None else CaptureConfig()
        if not isinstance(self.capture_config, CaptureConfig):
            raise ValueError("Invalid capture configuration")
        if privacy_config is not None and not isinstance(privacy_config, PrivacyConfig):
            raise ValueError("Invalid privacy configuration")
        if storage_policy is not None and not isinstance(storage_policy, StoragePolicy):
            raise ValueError("Invalid storage policy")
        self.storage_policy = storage_policy if storage_policy is not None else StoragePolicy()
        self.retention = retention_manager if retention_manager is not None else RetentionManager(
            storage, policy=lambda: self.storage_policy,
        )
        self._retention_started = False
        self.term_store = personal_terms if personal_terms is not None else PersonalTermStore(storage.root)
        self.privacy = privacy_guard if privacy_guard is not None else PrivacyGuard(privacy_config, self._read_terms())
        if mcp is not None:
            tools = getattr(mcp, "tools", None)
            if tools is not None and hasattr(tools, "personal_terms"):
                tools.personal_terms = (
                    self.privacy.personal_terms if self.privacy.config.personal_terms_enabled else ()
                )
        self.display_enumerator = display_enumerator
        self.mcp = mcp
        self.mcp_config = mcp_config
        self._expose_mcp_config = mcp_config is not None
        if self.mcp is not None and self.mcp_config is not None:
            self.mcp.allow_lan = self.mcp_config.allow_lan
        self.mcp_restore_error = None
        self.capture_restore_error = None
        self.audit = getattr(mcp, "audit", None) if mcp is not None else None
        if self.audit is None:
            self.audit = AccessAudit(storage)
        if mcp is None:
            try:
                self.audit.mark_interrupted()
            except AuditUnavailable:
                pass
        self.maintenance = maintenance_manager if maintenance_manager is not None else MaintenanceManager(
            storage, clock=maintenance_clock or _now_ms,
            service=mcp, term_store=self.term_store, host=self,
        )
        self.maintenance_recovery = []
        self.service_config_path = service_config_path
        self.mcp_scope = mcp_config.scope if mcp_config is not None else None
        self._mcp_scope_override = None
        self._pending_generated_token = None
        self._initial_mcp_authorization = mcp.authorization if mcp is not None else None
        if mcp is not None:
            self.mcp.authorization = lambda: (
                self._mcp_scope_override or self.mcp_scope or self._initial_mcp_authorization()
            )
        self.origins = frozenset(origins)
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", 0), LocalHandler)
        self.maintenance_recovery = self.maintenance.recover_pending()

    def purge_stop_capture(self, permanent):
        with self.capture_lock:
            capture = self.capture
        snapshot = None
        stopped = True
        if capture is not None:
            state = getattr(capture, "state", None)
            running = state is not None and state.state == "running"
            paused = bool(getattr(state, "paused", False))
            if running and (permanent or not paused):
                snapshot = {"capture": capture, "restart": not permanent}
                stopper = getattr(capture, "stop", None)
                if not callable(stopper):
                    stopped = False
                else:
                    try:
                        try:
                            outcome = stopper(timeout=2)
                        except TypeError:
                            outcome = stopper()
                        stopped = outcome is not False
                    except Exception:
                        stopped = False
        persist_failed = False
        if permanent:
            with self.service_config_lock:
                config = replace(
                    self.capture_config,
                    enabled=False,
                    manual_paused=False,
                    manual_pause_until_ms=None,
                )
                if self.service_config_path is not None:
                    try:
                        save_capture_config(self.service_config_path, config)
                    except (OSError, ValueError):
                        persist_failed = True
                self.capture_config = config
        return {
            "ok": stopped,
            "snapshot": snapshot,
            "persist_failed": persist_failed,
            "error_code": None if stopped else "capture_not_stopped",
        }

    def purge_restore_capture(self, snapshot):
        if not isinstance(snapshot, dict) or not snapshot.get("restart"):
            return
        capture = snapshot.get("capture")
        if capture is None:
            return
        with self.capture_lock:
            if self.capture is not capture:
                return
        starter = getattr(capture, "start", None)
        if callable(starter):
            starter()

    def purge_disable_mcp(self, permanent):
        ok = True
        if self.mcp is not None:
            try:
                self.mcp.set_enabled(False)
                waiter = getattr(self.mcp, "wait_for_calls", None)
                if callable(waiter) and not waiter(5):
                    ok = False
            except Exception:
                ok = False
        persist_failed = False
        if permanent and self.mcp_config is not None:
            with self.service_config_lock:
                config = replace(self.mcp_config, enabled=False)
                if self.service_config_path is not None:
                    try:
                        save_mcp_config(self.service_config_path, config)
                    except (OSError, ValueError):
                        persist_failed = True
                self.mcp_config = config
            self._pending_generated_token = None
        return {
            "ok": ok and not persist_failed,
            "persist_failed": persist_failed,
            "error_code": None if ok and not persist_failed else "mcp_disable_failed",
        }

    def purge_revoke_access(self):
        if self.mcp is None:
            return {"revoked": 0, "credential_failures": 0}
        return self.mcp.revoke_all_access()

    def purge_clear_terms(self):
        failures = 0
        try:
            self.term_store.clear()
        except PrivacyStorageUnavailable:
            failures += 1
        try:
            self._refresh_privacy_terms()
        except Exception:
            failures += 1
        return {"failures": failures}

    def purge_invalidate_cursors(self):
        if self.mcp is not None:
            self.mcp.invalidate_cursors()

    def purge_status(self):
        with self.capture_lock:
            capture = self.capture
        capture_state = capture.state if capture is not None else CaptureState("stopped")
        capture_enabled = bool(
            self.capture_config.enabled or capture_state.state in {"running", "draining"}
        )
        mcp_enabled = bool(
            (self.mcp_config is not None and self.mcp_config.enabled)
            or (self.mcp is not None and self.mcp.enabled)
        )
        return {
            "capture_enabled": capture_enabled,
            "mcp_enabled": mcp_enabled,
        }

    def has_observations(self):
        try:
            with closing(self.storage._connect(read=True)) as connection:
                return connection.execute("SELECT 1 FROM observations LIMIT 1").fetchone() is not None
        except (DatabaseError, OSError):
            return False

    def start_retention(self):
        if self._retention_started:
            return
        self.storage.media_write_hook = self.retention.note_media_written
        self.retention.start_background(run_immediately=True)
        self._retention_started = True

    def storage_payload(self):
        return self.retention.stats()

    def update_storage_policy(self, payload):
        allowed = {"image_retention_days", "max_media_mb"}
        if not isinstance(payload, dict) or not payload or payload.keys() - allowed:
            raise ValueError("Invalid storage policy payload")
        with self.service_config_lock:
            current = self.storage_policy
            config = StoragePolicy(
                image_retention_days=payload.get("image_retention_days", current.image_retention_days),
                max_media_mb=payload.get("max_media_mb", current.max_media_mb),
            )
            if self.service_config_path is not None:
                save_storage_config(self.service_config_path, config)
            self.storage_policy = config
        with self.capture_lock:
            capture = self.capture
            if capture is not None and callable(getattr(capture, "set_storage_policy", None)):
                capture.set_storage_policy(config)
        reduced = (
            config.image_retention_days < current.image_retention_days
            or config.max_media_mb < current.max_media_mb
            or config.image_retention_days == 0
        )
        if reduced:
            self.retention.run()
        return self.storage_payload()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def allows_origin(self, origin):
        if origin in {"http://tauri.localhost", "https://tauri.localhost", "tauri://localhost"}:
            return True
        if not origin or not re.fullmatch(r"https?://(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", origin):
            return False
        try:
            port = urlsplit(origin).port
        except ValueError:
            return False
        return port != 0 and (not self.origins or origin in self.origins)

    def capture_state(self, action=None, *, persist=True):
        if action is None:
            return self._capture_payload(self.capture)
        if action == "pause":
            with self.capture_lock:
                capture = self.capture
                if capture is None or capture.state.state != "running":
                    raise RuntimeError("Capture is not running")
                if not callable(getattr(capture, "pause", None)):
                    raise RuntimeError("Capture pause is unavailable")
            return capture.pause()
        if action == "resume":
            with self.capture_lock:
                capture = self.capture
                if capture is None or capture.state.state != "running":
                    raise RuntimeError("Capture is not running")
                if not callable(getattr(capture, "resume", None)):
                    raise RuntimeError("Capture resume is unavailable")
            return capture.resume()
        with self.capture_action_lock:
            with self.capture_lock:
                capture = self.capture
                if action == "start":
                    if capture is None:
                        if self.capture_factory is None:
                            raise RuntimeError("Capture is unavailable")
                        capture = self.capture = self.capture_factory()
                        setter = getattr(capture, "set_display_filter", None)
                        if callable(setter):
                            setter(self.capture_config.display_mode, self.capture_config.selected_displays)
                        setter = getattr(capture, "set_game_mode", None)
                        if callable(setter):
                            setter(self.capture_config.game_mode_enabled, self.capture_config.game_mode_apps)
                        setter = getattr(capture, "set_privacy_config", None)
                        if callable(setter):
                            setter(self.privacy.config, self.privacy.personal_terms)
                        setter = getattr(capture, "set_storage_policy", None)
                        if callable(setter):
                            setter(self.storage_policy)
                    if capture.state.state == "stopped":
                        capture.start()
                elif action == "stop" and capture is not None:
                    capture.stop()
                payload = self._capture_payload(capture)
            if action in {"start", "stop"} and persist and self.service_config_path is not None:
                with self.service_config_lock:
                    config = replace(
                        self.capture_config,
                        enabled=(action == "start"),
                        manual_paused=False,
                        manual_pause_until_ms=None,
                    )
                    save_capture_config(self.service_config_path, config)
                    self.capture_config = config
        return payload

    def _set_manual_pause_config(self, paused, until_ms):
        if type(paused) is not bool:
            raise ValueError("Invalid capture manual_paused")
        with self.service_config_lock:
            config = replace(
                self.capture_config,
                manual_paused=paused,
                manual_pause_until_ms=until_ms if paused else None,
            )
            if self.service_config_path is not None:
                save_capture_config(self.service_config_path, config)
            self.capture_config = config

    def pause_capture(self, duration_minutes=None):
        with self.capture_action_lock:
            with self.capture_lock:
                capture = self.capture
                if capture is None or capture.state.state != "running":
                    return self._capture_payload(capture)
                if not callable(getattr(capture, "pause", None)):
                    raise RuntimeError("Capture pause is unavailable")
            capture.pause(duration_minutes)
            until_ms = None if duration_minutes is None else _now_ms() + duration_minutes * 60_000
            self._set_manual_pause_config(True, until_ms)
            return self._capture_payload(capture)

    def resume_capture(self):
        with self.capture_action_lock:
            with self.capture_lock:
                capture = self.capture
                if capture is None or capture.state.state != "running":
                    return self._capture_payload(capture)
                if not callable(getattr(capture, "resume", None)):
                    raise RuntimeError("Capture resume is unavailable")
            capture.resume()
            self._set_manual_pause_config(False, None)
            return self._capture_payload(capture)

    def restore_capture(self):
        if self.capture_factory is None or not self.capture_config.enabled:
            return self.capture_state()
        payload = self.capture_state("start", persist=False)
        config = self.capture_config
        if not config.manual_paused:
            return payload
        now_ms = _now_ms()
        until_ms = config.manual_pause_until_ms
        if until_ms is not None and until_ms <= now_ms:
            self._set_manual_pause_config(False, None)
            return self.capture_state()
        with self.capture_action_lock:
            with self.capture_lock:
                capture = self.capture
            if capture is None:
                raise RuntimeError("Capture is unavailable")
            restorer = getattr(capture, "restore_manual_pause", None)
            if callable(restorer):
                restored = restorer(until_ms)
            elif callable(getattr(capture, "pause", None)):
                minutes = None if until_ms is None else max(1, (until_ms - now_ms + 59_999) // 60_000)
                capture.pause(minutes)
                restored = True
            else:
                raise RuntimeError("Capture pause is unavailable")
        if restored is False:
            self._set_manual_pause_config(False, None)
        return self._capture_payload(capture)

    @staticmethod
    def _capture_payload(capture):
        state = capture.state if capture else CaptureState("stopped")
        payload = {"state": state.state}
        if state.error:
            payload["error"] = state.error
        if state.paused:
            payload["paused"] = True
            payload["pause_reason"] = state.pause_reason
            payload["paused_app"] = state.paused_app
        return payload

    def server_close(self):
        super().server_close()
        if self.mcp is not None:
            self.mcp.close()
        self.capture_state("stop", persist=False)
        self.retention.stop_background()
        if self._retention_started:
            self.storage.media_write_hook = None
        self.storage.close()

    def capture_displays(self):
        if self.display_enumerator is None:
            raise RuntimeError("display_enumeration_unavailable")
        try:
            displays = sorted(self.display_enumerator(), key=_display_sort_key)
        except Exception as error:
            raise RuntimeError("display_enumeration_unavailable") from error
        primary = next((display for display in displays if display.primary), None)
        config = self.capture_config
        selected = set(config.selected_displays)
        result = []
        seen = set()
        for index, display in enumerate(displays, start=1):
            left, top, right, bottom = display.bounds
            result.append({
                "id": display.identifier,
                "label": f"屏幕 {index}",
                "name": display.name,
                "width": right - left,
                "height": bottom - top,
                "left": left,
                "top": top,
                "primary": display.primary,
                "position": _display_position(display, primary),
                "selected": True if config.display_mode == "all" else display.identifier in selected,
                "connected": True,
            })
            seen.add(display.identifier)
        for identifier in config.selected_displays:
            if identifier in seen:
                continue
            result.append({
                "id": identifier,
                "label": "未连接屏幕",
                "name": "",
                "width": 0,
                "height": 0,
                "left": 0,
                "top": 0,
                "primary": False,
                "position": "未连接",
                "selected": True,
                "connected": False,
            })
            seen.add(identifier)
        return {
            "mode": config.display_mode,
            "selected_displays": list(config.selected_displays),
            "displays": result,
        }

    def update_capture_displays(self, payload):
        mode = payload.get("mode")
        with self.service_config_lock:
            current = self.capture_config
            selected = payload.get("selected_displays", current.selected_displays)
            config = CaptureConfig(
                mode, selected, current.enabled,
                current.game_mode_enabled, current.game_mode_apps,
                current.manual_paused, current.manual_pause_until_ms,
            )
            if self.service_config_path is not None:
                save_capture_config(self.service_config_path, config)
            self.capture_config = config
        with self.capture_lock:
            capture = self.capture
            if capture is not None:
                setter = getattr(capture, "set_display_filter", None)
                if callable(setter):
                    setter(config.display_mode, config.selected_displays)
        return self.capture_displays()

    def game_mode_payload(self):
        with self.capture_lock:
            capture = self.capture
            if capture is not None and callable(getattr(capture, "game_mode", None)):
                return capture.game_mode()
            capture_state = capture.state if capture is not None else CaptureState("stopped")
        config = self.capture_config
        return {
            "enabled": config.game_mode_enabled,
            "apps": list(config.game_mode_apps),
            "paused": capture_state.paused,
            "pause_reason": capture_state.pause_reason,
            "paused_app": capture_state.paused_app,
        }

    def update_game_mode(self, payload):
        with self.service_config_lock:
            current = self.capture_config
            enabled = payload.get("enabled", current.game_mode_enabled)
            apps = payload.get("apps", current.game_mode_apps)
            config = CaptureConfig(
                current.display_mode, current.selected_displays, current.enabled,
                enabled, apps,
                current.manual_paused, current.manual_pause_until_ms,
            )
            if self.service_config_path is not None:
                save_capture_config(self.service_config_path, config)
            self.capture_config = config
        with self.capture_lock:
            capture = self.capture
            if capture is not None:
                setter = getattr(capture, "set_game_mode", None)
                if callable(setter):
                    setter(config.game_mode_enabled, config.game_mode_apps)
        return self.game_mode_payload()

    def _read_terms(self):
        try:
            return self.term_store.terms()
        except PrivacyStorageUnavailable:
            return ()

    def privacy_payload(self):
        config = self.privacy.config
        try:
            summaries = self.term_store.summaries()
            available = True
        except PrivacyStorageUnavailable:
            summaries = []
            available = False
        return {
            **config.to_dict(),
            "personal_terms": summaries,
            "personal_terms_count": len(summaries),
            "personal_terms_available": available,
            "rules_version": RULES_VERSION,
        }

    def _apply_privacy(self, config: PrivacyConfig):
        terms = self._read_terms()
        changed, revision = self.privacy.update(config, terms)
        effective = self.privacy.config
        active_terms = terms if effective.personal_terms_enabled else ()
        if self.service_config_path is not None:
            from ..mcp_config import save_privacy_config
            with self.service_config_lock:
                save_privacy_config(self.service_config_path, effective)
        if self.mcp is not None:
            tools = getattr(self.mcp, "tools", None)
            if tools is not None and hasattr(tools, "personal_terms"):
                tools.personal_terms = tuple(active_terms)
        with self.capture_lock:
            capture = self.capture
            if capture is not None and callable(getattr(capture, "set_privacy_config", None)):
                capture.set_privacy_config(effective, terms)
        return changed, revision

    def update_privacy_policy(self, payload):
        current = self.privacy.config
        allowed = {
            "default_level", "protect_private_windows", "use_default_rules",
            "password_manager_level", "chat_app_level", "app_rules",
            "personal_terms_enabled",
        }
        if not isinstance(payload, dict) or not payload or payload.keys() - allowed:
            raise ValueError("Invalid privacy payload")
        changes = {}
        for key in ("default_level", "password_manager_level", "chat_app_level"):
            if key in payload:
                if payload[key] not in CAPTURE_LEVELS:
                    raise ValueError(f"Invalid privacy {key}")
                changes[key] = payload[key]
        for key in ("protect_private_windows", "use_default_rules", "personal_terms_enabled"):
            if key in payload:
                if type(payload[key]) is not bool:
                    raise ValueError(f"Invalid privacy {key}")
                changes[key] = payload[key]
        if "app_rules" in payload:
            raw = payload["app_rules"]
            if not isinstance(raw, list):
                raise ValueError("Invalid privacy app_rules")
            rules = []
            for item in raw:
                if not isinstance(item, dict) or set(item) != {"match", "level"}:
                    raise ValueError("Invalid privacy app_rules")
                rules.append(AppRule(item["match"], item["level"]))
            changes["app_rules"] = tuple(rules)
        config = replace(current, **changes)
        self._apply_privacy(config)
        return self.privacy_payload()

    def _refresh_privacy_terms(self):
        self._apply_privacy(replace(self.privacy.config))
        return self.privacy_payload()

    def add_privacy_term(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"term"}:
            raise ValueError("Invalid personal term payload")
        added = self.term_store.add(payload["term"])
        result = self._refresh_privacy_terms()
        result["added"] = added
        return result

    def remove_privacy_term(self, identifier):
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 64:
            raise ValueError("Invalid personal term identifier")
        removed = self.term_store.remove(identifier=identifier)
        result = self._refresh_privacy_terms()
        result["removed"] = removed
        return result

    def _update_mcp(self, payload):
        if self.mcp is None and self.mcp_config is None:
            if payload.get("enabled", False):
                raise PermissionError
            return
        config = self.mcp_config
        scope = self._mcp_scope_override if self._mcp_scope_override is not None else self.mcp_scope
        if scope is None and self.mcp is not None:
            try:
                scope = self._initial_mcp_authorization() if self._initial_mcp_authorization is not None else None
            except (PermissionError, TypeError):
                scope = None
        if config is None:
            if scope is None:
                raise PermissionError
            config = McpConfig(scope=scope)
        was_enabled = bool(self.mcp is not None and self.mcp.enabled)
        generated_token = None
        previous = (
            config.host, config.port, config.path, config.allowed_hosts, config.auth_header,
            config.allow_lan,
        )
        enabled = payload.get("enabled", self.mcp.enabled if self.mcp is not None else config.enabled)
        if type(enabled) is not bool:
            raise ValueError
        if "port" in payload:
            port = payload["port"]
            if type(port) is not int or not (port == 0 or 1024 <= port <= 65535):
                raise ValueError
            config = replace(config, port=port)
        if "host" in payload:
            config = replace(config, host=validate_bind_host(payload["host"]))
        if "path" in payload:
            config = replace(config, path=validate_mount_path(payload["path"]))
        if "allowed_hosts" in payload:
            raw = payload["allowed_hosts"]
            if not isinstance(raw, list):
                raise ValueError
            config = replace(config, allowed_hosts=validate_allowed_hosts(raw))
        if "auth_header" in payload:
            config = replace(config, auth_header=validate_auth_header(payload["auth_header"]))
        if "allow_lan" in payload:
            if type(payload["allow_lan"]) is not bool:
                raise ValueError
            config = replace(config, allow_lan=payload["allow_lan"])
        scope_kwargs = {}
        if "window_hours" in payload:
            hours = payload["window_hours"]
            if type(hours) not in (int, float) or not 1 / 60 <= hours <= 24 * 365:
                raise ValueError
            scope_kwargs["hours"] = float(hours)
        if "text" in payload:
            if type(payload["text"]) is not bool:
                raise ValueError
            scope_kwargs["text"] = payload["text"]
        for key in ("allow_titles", "allow_uia", "allow_ocr", "allow_ocr_lines", "allow_visual"):
            if key in payload:
                if type(payload[key]) is not bool:
                    raise ValueError
                scope_kwargs[key] = payload[key]
        for key in ("excluded_apps", "excluded_title_keywords", "redacted_keywords"):
            if key in payload:
                raw = payload[key]
                if not isinstance(raw, list) or len(raw) > 200:
                    raise ValueError
                cleaned = []
                for item in raw:
                    if not isinstance(item, str) or not item.strip() or len(item) > 200 or "\0" in item:
                        raise ValueError
                    cleaned.append(item.strip())
                scope_kwargs[key] = tuple(dict.fromkeys(cleaned))
        for key in ("use_default_exclusions", "redact_sensitive", "unrestricted"):
            if key in payload:
                if type(payload[key]) is not bool:
                    raise ValueError
                scope_kwargs[key] = payload[key]
        if "max_excerpt_chars" in payload:
            value = payload["max_excerpt_chars"]
            if type(value) is not int or not 1 <= value <= 100_000:
                raise ValueError
            scope_kwargs["max_excerpt_chars"] = value
        if "max_excerpt_lines" in payload:
            value = payload["max_excerpt_lines"]
            if type(value) is not int or not 1 <= value <= 2_000:
                raise ValueError
            scope_kwargs["max_excerpt_lines"] = value
        if "dataset" in payload:
            if payload["dataset"] not in DATASETS:
                raise ValueError
            scope_kwargs["dataset"] = payload["dataset"]
        if scope_kwargs:
            if scope.fixed is not None:
                scope = replace(scope, fixed=None, hours=scope_kwargs.pop("hours", 24.0), **scope_kwargs)
            else:
                scope = replace(scope, **scope_kwargs)
        if self.mcp is not None:
            listener_changed = previous[:2] != (config.host, config.port)
            lan_changed = previous[5] != config.allow_lan
            if (
                config.enabled and (listener_changed or lan_changed)
                and self.mcp.server is not None
            ):
                # 先绑定并自检候选监听器；失败时原监听器、原配置与授权保持不动。
                self.mcp.rebind(config.host, config.port, allow_lan=config.allow_lan)
        agents = getattr(self.mcp, "agents", None)
        if agents is not None:
            if enabled or scope_kwargs:
                agents.migrate(config.scope, enabled=config.enabled and not config.agent_mode)
            if scope_kwargs:
                row = agents.row(LEGACY)
                if row and row["status"] == "active":
                    agents.change(LEGACY, "update", {}, legacy_changes=scope_kwargs)
            config = replace(config, agent_mode=True)
        config = replace(config, scope=scope, enabled=enabled)
        if self.mcp is not None:
            self.mcp_scope = scope
            self._mcp_scope_override = scope
            self.mcp.host = config.host
            self.mcp.path = config.path
            self.mcp.allowed_hosts = config.allowed_hosts
            self.mcp.auth_header = config.auth_header
            self.mcp.port = config.port
            self.mcp.allow_lan = config.allow_lan
            if config.enabled:
                if agents is None and not was_enabled and config.vault_token and self.mcp.token_provider is not None:
                    generated_token = self.mcp.ensure_token()
                    if generated_token is not None:
                        self._pending_generated_token = generated_token
                self.mcp.set_enabled(True)
            else:
                self.mcp.set_enabled(False)
        self.mcp_restore_error = None
        self.mcp_config = config
        if self.service_config_path is not None:
            with self.service_config_lock:
                save_mcp_config(self.service_config_path, config)
        if config.enabled:
            if generated_token is None and self._pending_generated_token is not None:
                generated_token = self._pending_generated_token
            self._pending_generated_token = None
        return generated_token

    def _diagnose_target(self, payload):
        raw = payload.get("url")
        agent_id = payload.get("agent_id")
        if agent_id is not None and (
            not isinstance(agent_id, str) or not agent_id or len(agent_id) > 128
        ):
            raise ValueError
        if raw is None:
            service = self.mcp
            if service is None or not service.enabled or service.url is None:
                return None, agent_id
            return service.url, agent_id
        if not isinstance(raw, str) or not raw or len(raw) > 2048:
            raise ValueError
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError
        try:
            port = parsed.port
        except ValueError:
            raise ValueError from None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        hostname = parsed.hostname.lower()
        if hostname in {"127.0.0.1", "localhost", "::1"}:
            return raw, agent_id
        if self.mcp_config is not None:
            allowed = self.mcp_config.allowed_hosts
        elif self.mcp is not None:
            allowed = self.mcp.allowed_hosts
        else:
            allowed = ()
        netloc = parsed.netloc.lower()
        if parsed.scheme == "https" and any(
            netloc == entry or hostname == entry for entry in allowed
        ):
            return raw, agent_id
        raise ApiError(400, "invalid_request", "只能检测本机地址或已加入允许列表的 HTTPS 域名")

    def _diagnose_token(self, agent_id):
        service = self.mcp
        if service is None:
            if agent_id is not None:
                raise FileNotFoundError
            return None
        agents = getattr(service, "agents", None)
        if agents is not None:
            if agent_id is not None:
                return agents.credential(agent_id)
            return agents.diagnostic_credential(None)
        if agent_id is not None:
            raise FileNotFoundError
        try:
            return service.expected_token()
        except (PermissionError, OSError):
            return None

    def diagnose_mcp(self, payload):
        url, agent_id = self._diagnose_target(payload)
        if url is None:
            return {
                "ok": False,
                "url": None,
                "steps": [
                    {"id": identifier, "label": label, "status": "skipped", "detail": "未执行"}
                    for identifier, label in DIAGNOSE_STEPS
                ],
                "conclusion": "AI 助手访问尚未开启，请先打开「允许 AI 助手访问」。",
                "error_code": "not_enabled",
            }
        token = self._diagnose_token(agent_id)
        if token is None and payload.get("url") is None:
            return {
                "ok": False,
                "url": url,
                "steps": [
                    {"id": identifier, "label": label, "status": "skipped", "detail": "未执行"}
                    for identifier, label in DIAGNOSE_STEPS
                ],
                "conclusion": "访问密钥尚未准备，请重新开启 AI 助手访问或重置访问密钥。",
                "error_code": "missing_token",
            }
        return probe_mcp(url, token)


class LocalHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(20)
        super().setup()

    def log_message(self, *_args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._error(ApiError(404 if code == 501 else 400, "invalid_request", "Invalid request"))

    def _headers(
        self, status, content_type, length=None, *, vary=None, content_encoding=None,
        extra_headers=None,
    ):
        self.send_response(status)
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        if content_encoding is not None:
            self.send_header("Content-Encoding", content_encoding)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if length is None:
            length = 0
        if length is not None:
            self.send_header("Content-Length", str(length))
        origin = self.headers.get("Origin") if self.headers else None
        if self.server.allows_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        if vary is not None:
            self.send_header("Vary", vary)
        elif self.server.allows_origin(origin):
            self.send_header("Vary", "Origin")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        accept_encoding = self.headers.get("Accept-Encoding", "") if self.headers else ""
        compressed = "gzip" in {token.split(";", 1)[0].strip().lower() for token in accept_encoding.split(",")}
        if compressed and len(body) > 1024:
            body = gzip.compress(body)
            self._headers(status, "application/json; charset=utf-8", len(body),
                          vary="Origin, Accept-Encoding", content_encoding="gzip")
        else:
            self._headers(status, "application/json; charset=utf-8", len(body),
                          vary="Origin, Accept-Encoding" if compressed else None)
        self.wfile.write(body)

    def _error(self, error):
        self._json(error.status, error.payload)

    def _boundary(self):
        hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        origins = self.headers.get_all("Origin", [])
        host_values = self.headers.get_all("Host", [])
        if len(host_values) != 1 or host_values[0].lower() not in hosts:
            raise ApiError(403, "forbidden", "Invalid Host")
        if len(origins) > 1 or (origins and not self.server.allows_origin(origins[0])):
            raise ApiError(403, "forbidden", "Invalid Origin")

    def _auth(self):
        values = self.headers.get_all("Authorization", [])
        expected = ("Bearer " + self.server.token).encode()
        if len(values) != 1 or not hmac.compare_digest(values[0].encode(), expected):
            raise ApiError(401, "unauthorized", "Invalid bearer token")
        self._boundary()

    def do_OPTIONS(self):
        try:
            self._boundary()
            if not self.headers.get("Origin") or not self.path.startswith("/v1/"):
                raise ApiError(403, "forbidden", "Invalid preflight")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Origin")
            self.end_headers()
        except ApiError as error:
            self._error(error)

    def _body(self, *fields, optional=()):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            raise ValueError
        length = _integer(lengths[0])
        if not 0 < length <= 65_536 or self.headers.get_content_type() != "application/json":
            raise ValueError
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict) or payload.keys() - set(optional) != set(fields):
            raise ValueError
        return payload

    def _optional_body(self, optional=()):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding"):
            raise ValueError
        if not lengths or (len(lengths) == 1 and lengths[0] == "0"):
            return {}
        return self._body(optional=optional)

    def _query(self, params, required, optional):
        values = parse_qs(params, keep_blank_values=True, strict_parsing=True, max_num_fields=10)
        if required - values.keys() or values.keys() - (required | optional):
            raise ValueError
        if any(len(items) != 1 or not items[0] for items in values.values()):
            raise ValueError
        return {key: _integer(items[0]) if key in {"start_ms", "end_ms", "limit"} else items[0]
                for key, items in values.items()}

    def _audit_query(self, params, *, export=False):
        values = parse_qs(params, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
        allowed = {
            "agent_id", "status", "tool", "date", "start_ms", "end_ms",
            "timezone", "limit", "offset",
        }
        if export:
            allowed.add("format")
        if values.keys() - allowed:
            raise ValueError
        if any(len(items) != 1 or not items[0] for items in values.values()):
            raise ValueError
        filters = {}
        for key in ("agent_id", "status", "tool", "date", "timezone"):
            if key in values:
                filters[key] = values[key][0]
        for key in ("start_ms", "end_ms", "limit", "offset"):
            if key in values:
                filters[key] = _integer(values[key][0])
        if "date" in filters:
            if "start_ms" in filters or "end_ms" in filters:
                raise ValueError
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", filters["date"]):
                raise ValueError
            filters.setdefault("timezone", "UTC")
            day_bounds(filters["date"], filters["timezone"])
        if filters.get("status") not in {
            None, "in_progress", "ok", "denied", "error", "cancelled", "interrupted",
        }:
            raise ValueError
        if "limit" in filters and not 1 <= filters["limit"] <= 200:
            raise ValueError
        if "offset" in filters and filters["offset"] < 0:
            raise ValueError
        if "start_ms" in filters and "end_ms" in filters and filters["start_ms"] >= filters["end_ms"]:
            raise ValueError
        if export:
            filters["format"] = values.get("format", ["json"])[0]
            if filters["format"] not in {"json", "csv"}:
                raise ValueError
        return filters

    def _coverage_query(self, params):
        values = parse_qs(params, keep_blank_values=True, strict_parsing=True, max_num_fields=10)
        if values.keys() - {"date", "timezone"}:
            raise ValueError
        if any(len(items) != 1 or not items[0] for items in values.values()):
            raise ValueError
        return {key: items[0] for key, items in values.items()}

    def _mcp_payload(self):
        service = self.server.mcp
        config = self.server.mcp_config
        enabled = bool(service and service.enabled)
        payload = {
            "enabled": enabled,
            "url": service.url if enabled else None,
        }
        if service is not None and self.server._expose_mcp_config:
            if service.agents is not None:
                payload["agent_mode"] = True
            payload["token_configured"] = service.token_configured()
            payload["token_state"] = service.token_state()
            payload["recent_calls"] = service.recent_calls()
        if config is not None and self.server._expose_mcp_config:
            if service and service.agents is not None:
                config = replace(config, scope=service.agents.legacy_scope() or config.scope)
            payload["config"] = mcp_config_summary(config)
            payload["local_url"] = (
                service.local_url if service is not None
                else f"http://127.0.0.1:{config.port}{config.path}"
            )
            payload["lan_urls"] = service.lan_urls if service is not None and enabled else []
        if self.server.mcp_restore_error is not None:
            payload["restore_error"] = self.server.mcp_restore_error
        return payload

    def _route(self, path, query):
        route = self.command, path
        server = self.server
        paging = {"cursor", "limit"}
        if route == ("GET", "/v1/health"):
            payload = {"status": "ready", "version": __version__}
            if server.capture_restore_error is not None:
                payload["capture_restore_error"] = server.capture_restore_error
            status = server.purge_status()
            has_observations = server.has_observations()
            payload["has_observations"] = has_observations
            payload["capture_enabled"] = status["capture_enabled"]
            payload["mcp_enabled"] = status["mcp_enabled"]
            payload["onboarding_required"] = not (
                has_observations or status["capture_enabled"] or status["mcp_enabled"]
            )
            return payload
        if self.command == "GET" and path in {
            "/v1/capture/coverage", "/v1/coverage/today", "/v1/coverage/day",
        }:
            filters = self._coverage_query(query)
            return coverage_for_day(
                server.storage,
                date=filters.get("date"),
                timezone=filters.get("timezone"),
            )
        if route == ("GET", "/v1/capture"):
            return server.capture_state()
        if route == ("POST", "/v1/capture/start"):
            return server.capture_state("start")
        if route == ("POST", "/v1/capture/stop"):
            filters = self._query(query, set(), {"persist"})
            persist = True
            if "persist" in filters:
                value = filters["persist"].lower()
                if value in {"false", "0"}:
                    persist = False
                elif value in {"true", "1"}:
                    persist = True
                else:
                    raise ValueError
            return server.capture_state("stop", persist=persist)
        if route == ("GET", "/v1/capture/displays"):
            return server.capture_displays()
        if route == ("PUT", "/v1/capture/displays"):
            payload = self._body("mode", optional={"selected_displays"})
            return server.update_capture_displays(payload)
        if route == ("GET", "/v1/privacy/policy"):
            return server.privacy_payload()
        if route == ("PUT", "/v1/privacy/policy"):
            payload = self._body(optional={
                "default_level", "protect_private_windows", "use_default_rules",
                "password_manager_level", "chat_app_level",
                "app_rules", "personal_terms_enabled",
            })
            if not payload:
                raise ValueError
            return server.update_privacy_policy(payload)
        if route == ("GET", "/v1/privacy/keywords"):
            return server.privacy_payload()
        if route == ("POST", "/v1/privacy/keywords"):
            payload = self._body("term")
            return server.add_privacy_term(payload)
        keyword = re.fullmatch(r"/v1/privacy/keywords/([0-9a-f]{16})", path)
        if self.command == "DELETE" and keyword:
            return server.remove_privacy_term(keyword[1])
        if route == ("GET", "/v1/capture/game-mode"):
            return server.game_mode_payload()
        if route == ("GET", "/v1/audit"):
            filters = self._audit_query(query)
            limit = filters.pop("limit", 50)
            offset = filters.pop("offset", 0)
            return server.audit.query({**filters, "limit": limit, "offset": offset})
        if route == ("GET", "/v1/audit/export"):
            filters = self._audit_query(query, export=True)
            export_format = filters.pop("format")
            filters.pop("limit", None)
            filters.pop("offset", None)
            _records, body = server.audit.export(filters, format=export_format)
            content_type = (
                "application/json; charset=utf-8" if export_format == "json"
                else "text/csv; charset=utf-8"
            )
            self._headers(
                200, content_type, len(body),
                extra_headers={
                    "Content-Disposition": f'attachment; filename="shiguang-audit.{export_format}"',
                },
            )
            self.wfile.write(body)
            return None
        if route == ("GET", "/v1/storage/stats"):
            return server.storage_payload()
        if route == ("GET", "/v1/storage/policy"):
            return server.storage_payload()
        if route == ("PUT", "/v1/storage/policy"):
            payload = self._body(optional={"image_retention_days", "max_media_mb"})
            if not payload:
                raise ValueError
            return server.update_storage_policy(payload)
        if route == ("POST", "/v1/storage/purge/preview"):
            payload = self._body("scope", optional={"timezone"})
            return server.maintenance.preview(payload["scope"], timezone=payload.get("timezone"))
        if route == ("POST", "/v1/storage/purge"):
            payload = self._body("scope", optional={"timezone", "cutoff_ms"})
            cutoff = payload.get("cutoff_ms")
            if cutoff is not None and type(cutoff) is not int:
                raise ValueError
            return server.maintenance.purge(
                payload["scope"], timezone=payload.get("timezone"), cutoff_ms=cutoff,
            )
        if route == ("PUT", "/v1/capture/game-mode"):
            payload = self._body(optional={"enabled", "apps"})
            if not payload:
                raise ValueError
            return server.update_game_mode(payload)
        if route == ("POST", "/v1/capture/pause"):
            payload = self._optional_body(optional={"duration_minutes"})
            duration = payload.get("duration_minutes")
            if duration is not None and (type(duration) is not int or not 1 <= duration <= 1440):
                raise ValueError
            return server.pause_capture(duration)
        if route == ("POST", "/v1/capture/resume"):
            payload = self._optional_body(optional=set())
            if payload:
                raise ValueError
            return server.resume_capture()
        if route == ("GET", "/v1/timeline"):
            filters = self._query(query, {"date", "timezone"}, paging)
            _date_bounds(filters["date"], filters["timezone"])
            return asdict(server.storage.timeline(**filters))
        if route == ("GET", "/v1/timeline/day"):
            filters = self._query(query, {"date", "timezone"}, set())
            _date_bounds(filters["date"], filters["timezone"])
            segments, frames = server.storage.timeline_day(**filters)
            return {"segments": [asdict(segment) for segment in segments],
                    "frames": [asdict(frame) for frame in frames]}
        if route == ("GET", "/v1/frames"):
            filters = self._query(query, {"start_ms", "end_ms"}, paging)
            if filters["start_ms"] >= filters["end_ms"]:
                raise ValueError
            return asdict(server.storage.frames(**filters))
        if route == ("GET", "/v1/search"):
            filters = self._query(query, {"query"}, paging | {"start_ms", "end_ms", "app_name"})
            if len(filters["query"]) > 1000 or filters.get("start_ms", -2**63) >= filters.get("end_ms", 2**63):
                raise ValueError
            return asdict(server.storage.search_observations(**filters))
        frame = re.fullmatch(r"/v1/frames/([0-9]{1,19})(/thumbnail|/image)?", path)
        if self.command == "GET" and frame:
            record = server.storage.get_observation(_integer(frame[1]))
            if record is None:
                raise FileNotFoundError
            if frame[2] is None:
                return asdict(FrameDetail(
                    record.id, record.start_ms, record.end_ms, record.width, record.height,
                    record.status, record.app_name, record.window_title, record.ui_text,
                    record.text, record.trigger_kind, record.ocr_decision, record.error,
                    display=record.display, capture_level=record.capture_level,
                    media_state=record.media_state, redaction_version=record.redaction_version,
                    policy_revision=record.policy_revision,
                ))
            if frame[2] == "/image":
                if record.image is None:
                    raise FileNotFoundError
                mime, body = server.storage.media.original(record.image)
            else:
                if record.image is None:
                    raise FileNotFoundError
                mime, body = server.storage.media.thumbnail(record.image)
            self._headers(200, mime, len(body))
            self.wfile.write(body)
            return None
        if path == "/v1/mcp/agents" or path.startswith("/v1/mcp/agents/"):
            agents = getattr(server.mcp, "agents", None)
            if agents is None:
                raise PermissionError
            parts = path.split("/")[4:]
            if not parts and self.command == "GET":
                agents.migrate(server.mcp.authorization())
                return {"agents": agents.list()}
            if not parts and self.command == "POST":
                return agents.create(self._body(optional=FIELDS))
            if len(parts) == 1 and self.command == "PUT":
                return agents.change(parts[0], "update", self._body(optional=FIELDS))
            if len(parts) == 2 and parts[1] in ("rotate", "revoke") and self.command == "POST":
                self._optional_body()
                return agents.change(*parts)
            raise FileNotFoundError
        if route == ("GET", "/v1/mcp"):
            return self._mcp_payload()
        if route == ("PUT", "/v1/mcp"):
            payload = self._body(optional={
                "enabled", "host", "port", "path", "window_hours", "text",
                "allow_titles", "allow_uia", "allow_ocr", "allow_ocr_lines", "allow_visual",
                "excluded_apps", "excluded_title_keywords", "redacted_keywords",
                "allowed_hosts", "redact_sensitive", "use_default_exclusions",
                "max_excerpt_chars", "max_excerpt_lines", "unrestricted",
                "dataset", "auth_header", "allow_lan",
            })
            if not payload:
                raise ValueError
            generated_token = server._update_mcp(payload)
            result = self._mcp_payload()
            if generated_token is not None:
                result["generated_token"] = generated_token
            return result
        if route == ("POST", "/v1/mcp/diagnose"):
            payload = self._optional_body(optional={"url", "agent_id"})
            return server.diagnose_mcp(payload)
        if route == ("POST", "/v1/mcp/token/rotate"):
            self._body(optional=set())
            service = server.mcp
            if service is None:
                raise PermissionError
            try:
                token = service.rotate_token()
            except OSError:
                raise RuntimeError("vault_unavailable") from None
            server._pending_generated_token = None
            return {"token": token, "token_configured": True}
        raise FileNotFoundError

    def _handle(self):
        try:
            self._auth()
            parsed = urlsplit(self.path)
            if parsed.scheme or parsed.netloc or parsed.fragment:
                raise ValueError
            result = self._route(parsed.path, parsed.query)
            if result is not None:
                self._json(200, result)
        except (ConnectionError, TimeoutError):
            return
        except ApiError as error:
            self._error(error)
        except AuditUnavailable:
            self._error(ApiError(503, "audit_unavailable", "Audit storage unavailable"))
        except PermissionError:
            self._error(ApiError(403, "forbidden", "Permission denied"))
        except RuntimeError as error:
            code = str(error)
            messages = {
                "vault_unavailable": "无法访问系统凭据保管库，请确认 Windows 凭据管理器可用后重试。",
                "port_in_use": "当前连接端口已被占用，可改用其他端口。已连接的远程助手可能需要更新地址。",
                "port_forbidden": "该端口被系统保留或权限受限，请改用 1024–65535 范围内的其他端口。",
                "missing_token": "访问密钥尚未准备，请重新开启 AI 助手访问或重置访问密钥。",
            }
            if code in messages:
                self._error(ApiError(503, code, messages[code]))
            else:
                self._error(ApiError(503, "unavailable", "Service unavailable"))
        except FileNotFoundError:
            self._error(ApiError(404, "not_found", "Resource unavailable"))
        except (ValueError, OverflowError, ZoneInfoNotFoundError, RecursionError):
            self._error(ApiError(400, "invalid_request", "Invalid request parameters"))
        except (OSError, DatabaseError, ImportError):
            self._error(ApiError(503, "unavailable", "Service unavailable"))

    do_GET = do_POST = do_PUT = do_DELETE = _handle
