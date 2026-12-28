import json
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic, time_ns
from uuid import uuid4

from PIL import Image

from ..contracts import CaptureState
from ..mcp_config import CaptureConfig, StoragePolicy
from ..privacy.capture_policy import PrivacyConfig, PrivacyGuard
from ..privacy.redaction import redact_result_json
from ._bounded import CallSlot
from .frame_buffer import DEFAULT_FRAME_MEMORY_BYTES, FrameBuffer
from .foreground import WindowsForeground
from .game_mode import GameDetector, is_process_alive
from .grabber import FallbackGrabber, FrameGrabber, WindowsGDI
from .ocr_gate import decide_ocr
from ._ocr_subprocess import SubprocessOCREngine
from .ocr_worker import AutoOCREngine, OCRWorker, PaddleOCREngine, RapidOCREngine
from .triggers import TriggerScheduler, TriggerTiming, WindowsInteractions
from .uia import UIABudget, UIAEvidence, WindowsUIA


_UIA_CAPACITY = BoundedSemaphore(2)
_UIA_WARNING_SECONDS = 30
_PERCEPTUAL_SIZE = (64, 36)
_PERCEPTUAL_IGNORED_BOTTOM = 2


def _perceptual_fingerprint(image: Image.Image) -> bytes:
    gray = image if image.mode == "L" else image.convert("L")
    return gray.resize(_PERCEPTUAL_SIZE, Image.Resampling.BOX).tobytes()


def _perceptually_similar(previous: tuple[tuple[int, int], bytes],
                          current: tuple[tuple[int, int], bytes]) -> bool:
    previous_size, previous_pixels = previous
    current_size, current_pixels = current
    if previous_size != current_size:
        return False
    if previous_pixels == current_pixels:
        return True
    width, height = _PERCEPTUAL_SIZE
    usable_height = height - _PERCEPTUAL_IGNORED_BOTTOM
    total = width * usable_height
    differences = []
    changed = 0
    for row in range(usable_height):
        offset = row * width
        for column in range(width):
            difference = abs(previous_pixels[offset + column] - current_pixels[offset + column])
            differences.append(difference)
            if difference >= 8:
                changed += 1
    if changed / total > 0.008 or sum(differences) / total >= 1.5:
        return False
    block_size = 4
    blocks = width // block_size
    block_height = usable_height // block_size
    for block_row in range(block_height):
        for block_column in range(blocks):
            total_change = 0
            for row in range(block_row * block_size, (block_row + 1) * block_size):
                offset = row * width + block_column * block_size
                total_change += sum(differences[offset:offset + block_size])
            if total_change / (block_size * block_size) >= 40:
                return False
    return True


def _fingerprint_matches(previous, current) -> bool:
    if not previous or not current or len(previous) != 5 or len(current) != 5:
        return False
    if previous[0] != current[0] or previous[2:] != current[2:]:
        return False
    return _perceptually_similar((previous[0], previous[1]), (current[0], current[1]))


def _epoch_ms():
    return time_ns() // 1_000_000


class CapturePipeline:
    def __init__(self, storage, grabber: FrameGrabber, foreground, uia, ocr, *, scheduler=None, interactions=None,
                 uia_budget=UIABudget(), minimum_characters=80, ocr_capacity=32, ocr_timeout=10,
                 ocr_attempts=2, drain_timeout=15, clock=_epoch_ms, excluded_pids=(),
                 display_mode="all", selected_displays=(), game_mode_enabled=True, game_mode_apps=(),
                 game_detector=None, process_alive=None, game_check_interval=1.5,
                 privacy=None, privacy_config=None, personal_terms=(), visible_windows=None,
                 storage_policy=None, ocr_memory_bytes=DEFAULT_FRAME_MEMORY_BYTES):
        pids = tuple(excluded_pids)
        if any(type(pid) is not int or pid <= 0 for pid in pids):
            raise ValueError("Excluded PIDs must be positive integers")
        self.excluded_pids: frozenset[int] = frozenset(pids)
        if min(minimum_characters, ocr_capacity, ocr_timeout, ocr_attempts, drain_timeout) <= 0:
            raise ValueError("Capture budgets must be positive")
        if storage_policy is not None and not isinstance(storage_policy, StoragePolicy):
            raise ValueError("Invalid storage policy")
        display_filter = CaptureConfig(display_mode, selected_displays, game_mode_enabled=game_mode_enabled,
                                       game_mode_apps=game_mode_apps)
        self.storage, self.grabber, self.foreground = storage, grabber, foreground
        self.uia, self.ocr = uia, ocr
        self.scheduler = scheduler or TriggerScheduler()
        self.interactions = interactions
        self.uia_budget, self.minimum_characters = uia_budget, minimum_characters
        self.ocr_options = dict(capacity=ocr_capacity, timeout=ocr_timeout, max_attempts=ocr_attempts)
        self.frame_buffer = FrameBuffer(capacity=ocr_capacity, max_bytes=ocr_memory_bytes)
        self.storage_policy = storage_policy or StoragePolicy()
        self.drain_timeout, self.clock = drain_timeout, clock
        self._filter_lock = Lock()
        self._display_mode = display_filter.display_mode
        self._selected_displays = display_filter.selected_displays
        self._game_lock = Lock()
        self._game_mode_enabled = display_filter.game_mode_enabled
        self._game_mode_apps = display_filter.game_mode_apps
        self._game_detector = game_detector or GameDetector()
        configure = getattr(self._game_detector, "configure", None)
        if callable(configure):
            configure(self._game_mode_enabled, self._game_mode_apps)
        self._process_alive = process_alive if process_alive is not None else is_process_alive
        self._game_check_interval = float(game_check_interval)
        if self._game_check_interval <= 0:
            raise ValueError("Game check interval must be positive")
        self._state = CaptureState("stopped")
        self._lock = Lock()
        with self._lock:
            self._error = None
            self._uia_warning_until = 0
            self._paused = False
            self._pause_reason = None
            self._paused_app = None
            self._paused_pid = None
            self._pause_until = None
            self._ignored_game_pids = set()
        self._hibernated = False
        self._last_game_check = 0.0
        self._game_recheck = False
        self._worker = None
        self._trigger_lock = Lock()
        self._stop = Event()
        self._wake = Event()
        self._uia_slot = CallSlot(capacity=_UIA_CAPACITY)
        self._ocr_slot = CallSlot()
        self._thread = None
        self._listener = None
        self._session = None
        self._previous = {}
        self._grab_fallbacks = set()
        self._telemetry_lock = Lock()
        self._backend_seen = {}
        self._uia_seen = {}
        self._unknown_displays = set()
        self.privacy = privacy if privacy is not None else PrivacyGuard(privacy_config, personal_terms)
        self._visible_windows = visible_windows
        if self._visible_windows is None and isinstance(self.foreground, WindowsForeground):
            self._visible_windows = self.foreground.visible_windows
        self._protected_displays = set()
        self._privacy_windows = {}
        self._privacy_active = False

    @classmethod
    def windows(cls, storage, *, wgc=None, mode="events", paddle_device=None,
                ocr_backend="auto", ocr_device="auto", excluded_pids=(),
                ocr_isolated=True, **options):
        paddle_device = paddle_device or ("gpu" if ocr_device == "cuda" else "cpu")
        if ocr_backend not in ("auto", "rapidocr", "paddle"):
            raise ValueError("Unknown OCR backend")
        if ocr_isolated:
            ocr = SubprocessOCREngine(
                backend=ocr_backend,
                device=ocr_device,
                paddle_device=paddle_device,
            )
            options.setdefault("ocr_timeout", 20)
        elif ocr_backend == "auto":
            ocr = AutoOCREngine(ocr_device, paddle_device)
        elif ocr_backend == "rapidocr":
            ocr = RapidOCREngine(ocr_device)
        else:
            ocr = PaddleOCREngine(paddle_device)
        timing = TriggerTiming(
            debounce=.4, click_debounce=1.2, input_pause=1.2,
            scroll_pause=1.2, idle=30,
        )
        return cls(storage, FallbackGrabber(WindowsGDI(), wgc), WindowsForeground(), WindowsUIA(),
                   ocr, scheduler=TriggerScheduler(mode=mode, timing=timing),
                   interactions=WindowsInteractions() if mode == "events" else None,
                   excluded_pids=excluded_pids, **options)

    @property
    def state(self):
        with self._lock:
            warning = "uia_failed" if monotonic() < self._uia_warning_until else None
            return CaptureState(
                self._state.state, self._error or warning, self._paused,
                self._pause_reason, self._paused_app,
            )

    @property
    def display_filter(self) -> CaptureConfig:
        with self._filter_lock:
            return CaptureConfig(self._display_mode, self._selected_displays)

    def set_display_filter(self, display_mode: str, selected_displays=()):
        with self._game_lock:
            config = CaptureConfig(display_mode, selected_displays,
                                   game_mode_enabled=self._game_mode_enabled,
                                   game_mode_apps=self._game_mode_apps)
        with self._filter_lock:
            self._display_mode = config.display_mode
            self._selected_displays = config.selected_displays

    def game_mode(self):
        with self._lock:
            paused = self._paused
            pause_reason = self._pause_reason
            paused_app = self._paused_app
        with self._game_lock:
            return {
                "enabled": self._game_mode_enabled,
                "apps": list(self._game_mode_apps),
                "paused": paused,
                "pause_reason": pause_reason,
                "paused_app": paused_app,
            }

    def set_game_mode(self, enabled: bool, apps=()):
        if type(enabled) is not bool:
            raise ValueError("Invalid game mode enabled")
        config = CaptureConfig(game_mode_enabled=enabled, game_mode_apps=apps)
        resumed = False
        with self._game_lock:
            self._game_mode_enabled = config.game_mode_enabled
            self._game_mode_apps = config.game_mode_apps
            self._game_recheck = True
        if not config.game_mode_enabled:
            with self._lock:
                if self._paused and self._pause_reason == "game":
                    self._paused = False
                    self._pause_reason = None
                    self._paused_app = None
                    self._paused_pid = None
                    resumed = True
        configure = getattr(self._game_detector, "configure", None)
        if callable(configure):
            configure(config.game_mode_enabled, config.game_mode_apps)
        if resumed:
            self._leave_hibernation()
        self._wake.set()
        return self.game_mode()

    def privacy_config(self):
        return self.privacy.config.to_dict()

    def set_privacy_config(self, config: PrivacyConfig, personal_terms=None):
        previous_revision = self.privacy.revision
        changed, revision = self.privacy.update(config, personal_terms)
        if changed and revision != previous_revision:
            self._clear_previous()
            self._close_all_privacy_intervals(self.clock())
            self._privacy_windows.clear()
            self._protected_displays.clear()
            self._privacy_active = False
        self._wake.set()
        return self.privacy_config()

    def set_storage_policy(self, config: StoragePolicy):
        if not isinstance(config, StoragePolicy):
            raise ValueError("Invalid storage policy")
        with self._lock:
            self.storage_policy = config
        return config.image_retention_days, config.max_media_mb

    def _clear_previous(self):
        previous = getattr(self, "_previous", None)
        if previous is not None:
            previous.clear()

    def _reset_telemetry_state(self):
        with self._telemetry_lock:
            self._backend_seen.clear()
            self._uia_seen.clear()
            self._unknown_displays.clear()

    def _frame_backend_changed(self, display, backend, fallback):
        signature = (backend, fallback)
        with self._telemetry_lock:
            if self._backend_seen.get(display) == signature:
                return False
            self._backend_seen[display] = signature
            return True

    def _uia_result_changed(self, display, evidence, failed):
        signature = (evidence.complete, bool(evidence.text), evidence.reason, failed)
        with self._telemetry_lock:
            if self._uia_seen.get(display) == signature:
                return False
            self._uia_seen[display] = signature
            return True

    def _mark_foreground_unknown(self, display):
        with self._telemetry_lock:
            if display in self._unknown_displays:
                return False
            self._unknown_displays.add(display)
            return True

    def _mark_foreground_known(self, display):
        with self._telemetry_lock:
            self._unknown_displays.discard(display)

    def _privacy_detail(self, start_ms, end_ms, key):
        detail = {
            "session": self._session,
            "start_ms": start_ms,
            "reason": "privacy",
        }
        if end_ms is not None:
            detail["end_ms"] = end_ms
        if key != "*":
            detail["display"] = key
        return detail

    def _close_privacy_interval(self, key, at_ms):
        start = self._privacy_windows.pop(key, None)
        if start is None or self._session is None or at_ms <= start:
            return
        self.storage.add_event(
            at_ms, "privacy_protected_end",
            json.dumps(self._privacy_detail(start, at_ms, key), ensure_ascii=False),
        )

    def _close_all_privacy_intervals(self, at_ms):
        for key in list(self._privacy_windows):
            self._close_privacy_interval(key, at_ms)

    def _record_privacy_interval(self, key, at_ms):
        if key in self._privacy_windows or self._session is None:
            return
        self._privacy_windows[key] = at_ms
        self.storage.add_event(
            at_ms, "privacy_protected",
            json.dumps(self._privacy_detail(at_ms, None, key), ensure_ascii=False),
        )

    def _detect_sensitive_displays(self, displays, policy, foreground=None):
        """Find displays that contain a visible deny-level window on Windows."""

        if self._visible_windows is None:
            return set()
        try:
            windows = self._visible_windows()
        except Exception:
            return set()
        protected = set()
        foreground_monitor = getattr(foreground, "monitor", None)
        for window in windows:
            decision = policy.decide(window)
            if decision.level != "deny":
                continue
            monitor = getattr(window, "monitor", None)
            if monitor is None:
                continue
            if foreground_monitor is not None and monitor == foreground_monitor:
                continue
            for display in displays:
                if display.monitor is not None and display.monitor == monitor:
                    protected.add(display.identifier)
        return protected

    def pause(self, duration_minutes: int | None = None):
        if duration_minutes is not None:
            if type(duration_minutes) is not int or not 1 <= duration_minutes <= 1440:
                raise ValueError("Pause duration must be between 1 and 1440 minutes")
        with self._lock:
            if self._state.state != "running":
                raise RuntimeError("Capture is not running")
            self._paused = True
            self._pause_reason = "manual"
            self._paused_app = None
            self._paused_pid = None
            self._pause_until = monotonic() + duration_minutes * 60 if duration_minutes is not None else None
        self._enter_hibernation()
        self._wake.set()
        return self.state

    def resume(self):
        with self._lock:
            if self._state.state != "running":
                raise RuntimeError("Capture is not running")
            if self._paused and self._pause_reason == "game" and self._paused_pid is not None:
                self._ignored_game_pids.add(self._paused_pid)
            self._paused = False
            self._pause_reason = None
            self._paused_app = None
            self._paused_pid = None
            self._pause_until = None
        self._leave_hibernation()
        self._wake.set()
        return self.state

    def restore_manual_pause(self, until_ms: int | None = None, *, now_ms: int | None = None):
        if until_ms is not None and (type(until_ms) is not int or until_ms < 0):
            raise ValueError("Invalid manual pause deadline")
        now_ms = _epoch_ms() if now_ms is None else now_ms
        if type(now_ms) is not int:
            raise ValueError("Invalid current time")
        remaining_ms = None if until_ms is None else until_ms - now_ms
        if remaining_ms is not None and remaining_ms <= 0:
            return False
        with self._lock:
            if self._state.state != "running":
                raise RuntimeError("Capture is not running")
            self._paused = True
            self._pause_reason = "manual"
            self._paused_app = None
            self._paused_pid = None
            self._pause_until = (
                monotonic() + remaining_ms / 1000
                if remaining_ms is not None else None
            )
        self._enter_hibernation()
        self._wake.set()
        return True

    def _event(self, kind, **detail):
        if kind in {"capture_listener_failed", "display_enumeration_failed", "frame_failed",
                    "ocr_failed", "ocr_worker_error", "ocr_queue_full"}:
            with self._lock:
                if self._error not in {"capture_listener_failed", "ocr_worker_error"}:
                    self._error = kind
        redactor = self.privacy.redactor()
        clean = {}
        for key, value in detail.items():
            if isinstance(value, str):
                clean[key] = redactor.redact(value, field=key).text
            else:
                clean[key] = value
        self.storage.add_event(
            self.clock(), kind, json.dumps({"session": self._session, **clean}, ensure_ascii=False)
        )

    def _record_grab_fallback(self, display_id, reason):
        key = (display_id, reason)
        if key in self._grab_fallbacks:
            return
        self._grab_fallbacks.add(key)
        self._event("grab_fallback", display=display_id, reason=reason)

    def _clear_error(self, *kinds):
        with self._lock:
            if self._error in kinds:
                self._error = None

    def _update_game_state(self, force=False):
        now = monotonic()
        with self._game_lock:
            enabled = self._game_mode_enabled
            apps = self._game_mode_apps
            recheck = self._game_recheck
            self._game_recheck = False
        with self._lock:
            paused = self._paused
            pause_reason = self._pause_reason
            paused_pid = self._paused_pid
            pause_until = self._pause_until
            ignored = frozenset(self._ignored_game_pids)
        needs_check = force or recheck or now - self._last_game_check >= self._game_check_interval
        if needs_check and ignored:
            alive_ignored = {pid for pid in ignored if self._process_alive(pid)}
            if alive_ignored != ignored:
                with self._lock:
                    self._ignored_game_pids &= alive_ignored
                ignored = frozenset(alive_ignored)
        if paused:
            if pause_reason == "manual":
                if pause_until is not None and now >= pause_until:
                    with self._lock:
                        self._paused = False
                        self._pause_reason = None
                        self._paused_app = None
                        self._pause_until = None
                return
            if pause_reason == "game":
                if not enabled:
                    with self._lock:
                        self._paused = False
                        self._pause_reason = None
                        self._paused_app = None
                        self._paused_pid = None
                    return
                if not needs_check:
                    return
                self._last_game_check = now
                if paused_pid is None or not self._process_alive(paused_pid):
                    current = self._identity()
                    active = self._game_detector.detect(
                        current, enabled=enabled, apps=apps, ignored_pids=ignored,
                    )
                    with self._lock:
                        if active is None:
                            self._paused = False
                            self._pause_reason = None
                            self._paused_app = None
                            self._paused_pid = None
                        else:
                            self._paused_app = active.app_name
                            self._paused_pid = active.pid
                return
        if not enabled:
            self._last_game_check = now
            with self._game_lock:
                self._game_recheck = False
            return
        if not needs_check:
            return
        self._last_game_check = now
        current = self._identity()
        active = self._game_detector.detect(
            current, enabled=enabled, apps=apps, ignored_pids=ignored,
        )
        if active is not None:
            with self._lock:
                self._paused = True
                self._pause_reason = "game"
                self._paused_app = active.app_name
                self._paused_pid = active.pid
                self._pause_until = None

    def _enter_hibernation(self):
        with self._lock:
            if self._hibernated or not self._paused:
                return
            self._hibernated = True
            reason = self._pause_reason
            paused_app = self._paused_app
        self._close_all_privacy_intervals(self.clock())
        with self._trigger_lock:
            self.scheduler.reset()
        interactions = self.interactions
        if interactions is not None:
            try:
                interactions.set_raw_input_suspended(True)
            except Exception:
                pass
        worker = self._worker
        if worker is not None:
            try:
                worker.hibernate()
            except Exception:
                pass
        self._event("capture_paused", reason=reason, app=paused_app)

    def _leave_hibernation(self):
        with self._lock:
            if not self._hibernated or self._paused:
                return
            self._hibernated = False
        worker = self._worker
        if worker is not None:
            resume = getattr(worker, "resume", None)
            if callable(resume):
                resume()
        interactions = self.interactions
        if interactions is not None:
            try:
                interactions.set_raw_input_suspended(False)
            except Exception:
                pass
        with self._trigger_lock:
            self.scheduler.reset()
        self._event("capture_resumed")

    def start(self):
        with self._lock:
            if self._state.state != "stopped":
                raise RuntimeError("Capture is already running or draining")
            self._session = uuid4().hex
            self._grab_fallbacks = set()
            self._error = None
            self._uia_warning_until = 0
            self._uia_slot = CallSlot(capacity=_UIA_CAPACITY)
            self.storage.add_session(self._session, self.clock(), f"capture:{self.scheduler.mode}", 0)
            self._event("capture_started")
            self._previous = {}
            self._reset_telemetry_state()
            self._stop.clear()
            self._wake.clear()
            self._deadline = float("inf")
            self._paused = False
            self._pause_reason = None
            self._paused_app = None
            self._paused_pid = None
            self._pause_until = None
            self._ignored_game_pids = set()
            self._hibernated = False
            self._last_game_check = monotonic()
            self._game_recheck = False
            with self._trigger_lock:
                self.scheduler.reset()
            self._worker = OCRWorker(
                self.storage, self.ocr, self._event, slot=self._ocr_slot,
                on_success=lambda: self._clear_error("ocr_queue_full", "ocr_failed"),
                privacy=self.privacy, frame_buffer=self.frame_buffer, **self.ocr_options,
            )
            self._worker.thread.start()
            self._state = CaptureState("running")
            self._thread = Thread(target=self._run, name="shiguang-capture", daemon=True)
            self._thread.start()
            if self.interactions is not None:
                self._listener = Thread(target=self._listen, name="shiguang-interactions", daemon=True)
                self._listener.start()
            return self._session

    def feed(self, interaction):
        if interaction == "window_change":
            with self._game_lock:
                self._game_recheck = True
        with self._trigger_lock:
            with self._lock:
                paused = self._paused
            if not self._stop.is_set():
                if not paused:
                    self.scheduler.feed(interaction)
                self._wake.set()

    def _listen(self):
        try:
            self.interactions.run(self._stop, self.feed)
        except Exception as error:
            self._event("capture_listener_failed", error=type(error).__name__)

    def stop(self, *, timeout=None):
        drain_timeout = (
            self.drain_timeout if timeout is None
            else max(0.0, float(timeout))
        )
        with self._lock:
            self._uia_warning_until = 0
            if self._state.state == "stopped":
                return True
            if self._state.state == "running":
                self._state = CaptureState("draining")
                self._deadline = monotonic() + drain_timeout
                self._worker.deadline = self._deadline
                self._stop.set()
                self._wake.set()
            self._close_all_privacy_intervals(self.clock())
            thread = self._thread
            remaining = max(0, self._deadline - monotonic())
        interactions = self.interactions
        if interactions is not None:
            try:
                interactions.set_raw_input_suspended(False)
            except Exception:
                pass
        thread.join(remaining)
        return not thread.is_alive()

    def _identity(self):
        try:
            return self.foreground()
        except Exception as error:
            self._event("foreground_failed", error=type(error).__name__)
            return None

    def _is_paused(self):
        with self._lock:
            return self._paused

    def _capture_display(self, display, kind):
        if self._is_paused():
            return
        before = self._identity()
        if before is not None and before.pid in self.excluded_pids:
            self._previous.pop(display.identifier, None)
            return
        if self._is_paused():
            return
        at_ms = self.clock()
        policy, redactor, revision = self.privacy.snapshot()
        decision = policy.decide(before)
        if decision.level == "deny":
            self._close_privacy_interval(display.identifier, at_ms)
            self._previous.pop(display.identifier, None)
            self._record_privacy_interval("*", at_ms)
            return
        self._close_privacy_interval("*", at_ms)
        if display.identifier in self._protected_displays:
            self._previous.pop(display.identifier, None)
            self._record_privacy_interval(display.identifier, at_ms)
            return
        if decision.level == "usage":
            self._close_privacy_interval(display.identifier, at_ms)
            self._record_observation_only(
                display, kind, at_ms, before, decision.level, revision, redactor,
                window_title=None, ui_text=None, text="", result="{}", status="skipped",
            )
            return
        if decision.level == "title":
            self._close_privacy_interval(display.identifier, at_ms)
            title = redactor.redact(
                before.window_title if before is not None else None, field="window_title"
            ).text
            self._record_observation_only(
                display, kind, at_ms, before, decision.level, revision, redactor,
                window_title=title or None, ui_text=None, text="", result="{}", status="skipped",
            )
            return
        self._close_privacy_interval(display.identifier, at_ms)
        frame = self.grabber.grab(
            display, on_fallback=lambda reason: self._record_grab_fallback(display.identifier, reason)
        )
        after = self._identity()
        if after is not None and after.pid in self.excluded_pids:
            self._previous.pop(display.identifier, None)
            return
        policy_after, redactor_after, revision_after = self.privacy.snapshot()
        if revision_after != revision:
            self._previous.pop(display.identifier, None)
            return
        decision_after = policy_after.decide(after) if after is not None else None
        if decision_after is not None and decision_after.level == "deny":
            self._record_privacy_interval("*", at_ms)
            self._previous.pop(display.identifier, None)
            return
        if decision_after is not None and decision_after.level != "content":
            self._previous.pop(display.identifier, None)
            return
        if self._frame_backend_changed(display.identifier, frame.backend, frame.fallback):
            self._event(
                "frame_backend", display=display.identifier,
                backend=frame.backend, fallback=frame.fallback,
            )
        matched = (before is not None and before == after
                   and (display.monitor is None or before.monitor == display.monitor))
        evidence = UIAEvidence(complete=False)
        if matched:
            self._mark_foreground_known(display.identifier)
            uia_started = monotonic()
            partial = UIAEvidence(complete=False, reason="call_timeout")

            def publish(result):
                nonlocal partial
                partial = result

            timeout = self.uia_budget.timeout
            deadline = uia_started + timeout - min(.05, timeout * .2)
            if isinstance(self.uia, WindowsUIA):
                partial = UIAEvidence(complete=False, reason="setup_timeout")
                operation = lambda: self.uia(after, self.uia_budget, deadline=deadline, publish=publish)
            else:
                operation = lambda: self.uia(after, self.uia_budget)
            try:
                evidence = self._uia_slot.invoke(operation, timeout)
            except TimeoutError:
                evidence = partial
            except Exception:
                evidence = UIAEvidence(complete=False, reason="call_error")
            reason = evidence.reason
            element_unavailable = reason == "hresult_0x80040201"
            failed = not element_unavailable and (
                reason in {"com_error", "call_error", "call_timeout", "setup_timeout"}
                or (reason or "").startswith("hresult_")
            )
            if failed:
                self._event("uia_failed", display=display.identifier, error=reason)
            identity_after_uia = self._identity()
            if identity_after_uia != after:
                evidence = UIAEvidence(complete=False, reason="foreground_changed", nodes=evidence.nodes)
                failed = False
            if identity_after_uia is not None:
                guard_decision = self.privacy.snapshot()[0].decide(identity_after_uia)
                if guard_decision.level != "content":
                    if guard_decision.level == "deny":
                        self._record_privacy_interval("*", at_ms)
                    self._previous.pop(display.identifier, None)
                    return
            with self._lock:
                self._uia_warning_until = (
                    monotonic() + _UIA_WARNING_SECONDS if failed and not self._stop.is_set() else 0
                )
            reason_value = reason if element_unavailable else evidence.reason
            if self._uia_result_changed(display.identifier, evidence, failed):
                self._event(
                    "uia_result", display=display.identifier, complete=evidence.complete,
                    has_text=bool(evidence.text), elapsed_ms=(monotonic() - uia_started) * 1000,
                    reason=reason_value, nodes=evidence.nodes,
                )
        else:
            if self._mark_foreground_unknown(display.identifier):
                self._event("foreground_unknown", display=display.identifier)
        decision = decide_ocr(matched, evidence, minimum_characters=self.minimum_characters)
        if self._is_paused():
            return
        policy_final, redactor_final, revision_final = self.privacy.snapshot()
        if revision_final != revision:
            self._previous.pop(display.identifier, None)
            return
        identity = after if matched else None
        title = redactor_final.redact(
            identity.window_title if identity else None, field="window_title"
        ).text
        ui_text = redactor_final.redact(evidence.text or None, field="ui_text").text
        image = frame.image if frame.image.mode == "RGB" else frame.image.convert("RGB")
        fingerprint = (image.size, _perceptual_fingerprint(image), identity,
                       ui_text if evidence.complete else None, decision)
        previous = self._previous.get(display.identifier)
        if previous and _fingerprint_matches(previous[0], fingerprint):
            with self.storage.write() as connection:
                updated = connection.execute(
                    """UPDATE observations SET end_ms=max(end_ms, ?),
                       ui_text=CASE WHEN length(?) > coalesce(length(ui_text), 0) THEN ? ELSE ui_text END,
                       redaction_version=?, policy_revision=?
                       WHERE id=? AND status != 'failed' AND policy_revision <= ?""",
                    (at_ms, ui_text, ui_text, redactor_final.rules_version, revision_final,
                     previous[1], revision_final),
                ).rowcount
            if updated:
                self._clear_error("frame_failed", "display_enumeration_failed")
                return
        with self._lock:
            save_original = self.storage_policy.image_retention_days > 0
        identifier = self.storage.record_frame(
            image if save_original else None, session=self._session, display=display.identifier, start_ms=at_ms,
            app_name=identity.app_name if identity else None, window_title=title or None,
            ui_text=ui_text or None, trigger_kind=kind, ocr_decision=decision,
            status="skipped" if decision == "skip" else "pending",
            capture_level="content", media_state="available" if save_original else "not_saved",
            redaction_version=redactor_final.rules_version, policy_revision=revision_final,
        )
        self._previous[display.identifier] = (fingerprint, identifier)
        if decision == "run":
            self._worker.submit(identifier, image)
        self._clear_error("frame_failed", "display_enumeration_failed")

    def _record_observation_only(self, display, kind, at_ms, identity, level, revision, redactor,
                                 *, window_title, ui_text, text, result, status):
        app_name = identity.app_name if identity is not None else None
        title = redactor.redact(window_title, field="window_title").text
        ui = redactor.redact(ui_text, field="ui_text").text
        clean_text = redactor.redact(text, field="ocr_text").text or ""
        clean_result = redact_result_json(redactor, result) if result else "{}"
        fingerprint = ("observation", level, app_name, title, ui, clean_text)
        previous = self._previous.get(display.identifier)
        if previous and previous[0] == fingerprint:
            with self.storage.write() as connection:
                updated = connection.execute(
                    """UPDATE observations SET end_ms=max(end_ms, ?), redaction_version=?, policy_revision=?
                       WHERE id=? AND status != 'failed' AND policy_revision <= ?""",
                    (at_ms, redactor.rules_version, revision, previous[1], revision),
                ).rowcount
            if updated:
                self._clear_error("frame_failed", "display_enumeration_failed")
                return
        identifier = self.storage.record_frame(
            None, session=self._session, display=display.identifier, start_ms=at_ms,
            app_name=app_name, window_title=title or None, ui_text=ui or None,
            text=clean_text, result=clean_result, trigger_kind=kind,
            ocr_decision="skip", status=status, capture_level=level,
            media_state="not_saved", redaction_version=redactor.rules_version,
            policy_revision=revision,
        )
        self._previous[display.identifier] = (fingerprint, identifier)
        self._clear_error("frame_failed", "display_enumeration_failed")

    def _run(self):
        try:
            while not self._stop.is_set():
                self._update_game_state()
                with self._lock:
                    paused = self._paused
                if paused:
                    self._enter_hibernation()
                    self._wake.wait(.1)
                    continue
                self._leave_hibernation()
                with self._trigger_lock:
                    self._wake.clear()
                    triggers = self.scheduler.due()
                for kind in triggers:
                    if self._stop.is_set():
                        break
                    if self._is_paused():
                        break
                    try:
                        displays = self.grabber.displays()
                    except Exception as error:
                        self._event("display_enumeration_failed", error=type(error).__name__)
                        continue
                    active_filter = self.display_filter
                    if active_filter.display_mode == "selected":
                        selected = set(active_filter.selected_displays)
                        displays = [display for display in displays if display.identifier in selected]
                    live_displays = {display.identifier for display in displays}
                    self._previous = {key: item for key, item in self._previous.items() if key in live_displays}
                    policy_snapshot, _, _ = self.privacy.snapshot()
                    if self._visible_windows is None:
                        protected_now = set()
                    else:
                        protected_now = self._detect_sensitive_displays(
                            displays, policy_snapshot, foreground=self._identity(),
                        )
                    for identifier in list(self._privacy_windows):
                        if identifier != "*" and identifier not in protected_now:
                            self._close_privacy_interval(identifier, self.clock())
                    self._protected_displays = protected_now
                    for display in displays:
                        if self._stop.is_set():
                            break
                        if self._is_paused():
                            break
                        try:
                            self._capture_display(display, kind)
                        except Exception as error:
                            self._previous.pop(display.identifier, None)
                            self._event("frame_failed", display=display.identifier, error=type(error).__name__)
                self._wake.wait(self._next_wait())
        finally:
            with self._lock:
                if self._state.state == "running":
                    self._state = CaptureState("draining")
                    self._deadline = monotonic() + self.drain_timeout
                    self._stop.set()
                listener = self._listener
                self._paused = False
                self._pause_reason = None
                self._paused_app = None
                self._paused_pid = None
                self._pause_until = None
                self._ignored_game_pids = set()
            self._close_all_privacy_intervals(self.clock())
            self._privacy_windows = {}
            self._protected_displays = set()
            self._privacy_active = False
            if self._hibernated:
                self._leave_hibernation()
            if listener is not None:
                listener.join()
                self._listener = None
            self._event("capture_draining")
            worker = self._worker
            if worker is not None:
                worker.close(self._deadline)
            self._event("capture_stopped", drain_deadline_exceeded=monotonic() > self._deadline)
            with self._lock:
                self._uia_warning_until = 0
                self._state = CaptureState("stopped")
                self._paused = False
                self._pause_reason = None
                self._paused_app = None
                self._paused_pid = None
                self._pause_until = None
                self._ignored_game_pids = set()

    def _next_wait(self):
        with self._trigger_lock:
            next_trigger = getattr(self.scheduler, "next_wait", None)
            trigger_wait = next_trigger() if callable(next_trigger) else 1.0
        with self._game_lock:
            game_enabled = self._game_mode_enabled
        game_wait = (
            self._game_check_interval - (monotonic() - self._last_game_check)
            if game_enabled else 1.0
        )
        return min(1.0, max(0.05, min(trigger_wait, max(0.0, game_wait))))
