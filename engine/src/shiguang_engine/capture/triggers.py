import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from threading import Lock, Thread
from time import monotonic
from typing import Literal
from uuid import uuid4

from .foreground import windows_dll

TriggerKind = Literal["window_change", "click", "input_idle", "scroll_idle", "idle", "timer"]
Interaction = Literal["window_change", "click", "input", "scroll"]


@dataclass(frozen=True)
class TriggerTiming:
    debounce: float = .5
    input_pause: float = .7
    scroll_pause: float = .7
    idle: float = 30
    timer: float = 5
    click_debounce: float | None = None

    def __post_init__(self):
        if self.click_debounce is None:
            object.__setattr__(self, "click_debounce", self.debounce)


class TriggerScheduler:
    def __init__(self, *, mode="events", timing=TriggerTiming(), clock=monotonic):
        if mode not in ("events", "timer"):
            raise ValueError("Unknown trigger mode")
        if min(
            timing.debounce, timing.click_debounce, timing.input_pause,
            timing.scroll_pause, timing.idle, timing.timer,
        ) <= 0:
            raise ValueError("Trigger intervals must be positive")
        self.mode, self.timing, self.clock = mode, timing, clock
        self.reset()

    def reset(self):
        now = self.clock()
        self.last_activity = self.last_sample = now
        self.pending = {}

    def feed(self, interaction: Interaction):
        delays = {
            "window_change": ("direct", "window_change", self.timing.debounce),
            "click": ("direct", "click", self.timing.click_debounce),
            "input": ("input", "input_idle", self.timing.input_pause),
            "scroll": ("scroll", "scroll_idle", self.timing.scroll_pause),
        }
        group, kind, delay = delays[interaction]
        if self.mode == "events":
            now = self.clock()
            self.last_activity = now
            previous = self.pending.get(group)
            if previous and previous[1] == "window_change":
                kind = "window_change"
                deadline = min(previous[0], now + delay)
            else:
                deadline = now + delay
            self.pending[group] = (deadline, kind)

    def next_wait(self) -> float:
        now = self.clock()
        if self.mode == "timer":
            remaining = self.last_sample + self.timing.timer - now
        elif self.pending:
            remaining = min(deadline - now for deadline, _kind in self.pending.values())
        else:
            remaining = max(self.last_activity, self.last_sample) + self.timing.idle - now
        return min(1.0, max(0.0, remaining))

    def due(self) -> tuple[TriggerKind, ...]:
        now = self.clock()
        if self.mode == "timer":
            if now - self.last_sample >= self.timing.timer:
                self.last_sample = now
                return ("timer",)
            return ()
        ready = [group for group, (deadline, _) in self.pending.items() if deadline <= now]
        if ready:
            self.last_sample = now
            return tuple(self.pending.pop(group)[1] for group in ready)
        if not self.pending and now - max(self.last_activity, self.last_sample) >= self.timing.idle:
            self.last_sample = now
            return ("idle",)
        return ()


class _RawInputHeader(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32), ("size", ctypes.c_uint32),
        ("device", ctypes.c_void_p), ("param", ctypes.c_size_t),
    ]


class _RawMouse(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint16), ("padding", ctypes.c_uint16),
        ("button_flags", ctypes.c_uint16), ("button_data", ctypes.c_uint16),
        ("raw_buttons", ctypes.c_uint32), ("last_x", ctypes.c_int32),
        ("last_y", ctypes.c_int32), ("extra_information", ctypes.c_uint32),
    ]


class _RawKeyboard(ctypes.Structure):
    _fields_ = [
        ("make_code", ctypes.c_uint16), ("flags", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16), ("virtual_key", ctypes.c_uint16),
        ("message", ctypes.c_uint32), ("extra_information", ctypes.c_uint32),
    ]


class _RawInputPayload(ctypes.Union):
    _fields_ = [("mouse", _RawMouse), ("keyboard", _RawKeyboard)]


class _RawInput(ctypes.Structure):
    _fields_ = [("header", _RawInputHeader), ("payload", _RawInputPayload)]


class _RawInputDevice(ctypes.Structure):
    _fields_ = [
        ("usage_page", ctypes.c_uint16), ("usage", ctypes.c_uint16),
        ("flags", ctypes.c_uint32), ("target", wintypes.HWND),
    ]


_WM_INPUT = 0x00FF
_WM_QUIT = 0x0012
_WM_APP_STOP = 0x8001
_WM_APP_SUSPEND_RAW = 0x8002
_WM_APP_RESUME_RAW = 0x8003
_EVENT_SYSTEM_FOREGROUND = 0x0003
_RIDEV_INPUTSINK = 0x00000100
_RIDEV_REMOVE = 0x00000001
_RID_INPUT = 0x10000003
_RI_KEY_BREAK = 0x0001
_MOUSE_BUTTON_DOWN = 0x0155
_MOUSE_WHEEL = 0x0C00
_RAW_HEADER_SIZE = ctypes.sizeof(_RawInputHeader)


def _raw_interactions(packet, size):
    if packet.header.type == 0 and size >= _RAW_HEADER_SIZE + ctypes.sizeof(_RawMouse):
        flags = packet.payload.mouse.button_flags
        if flags & _MOUSE_BUTTON_DOWN:
            yield "click"
        if flags & _MOUSE_WHEEL:
            yield "scroll"
    elif packet.header.type == 1 and size >= _RAW_HEADER_SIZE + ctypes.sizeof(_RawKeyboard):
        if not (packet.payload.keyboard.flags & _RI_KEY_BREAK):
            yield "input"


def _foreground_events(previous, feed):
    def on_foreground(current):
        nonlocal previous
        if current and current != previous:
            previous = current
            feed("window_change")
    return on_foreground


class WindowsInteractions:
    def __init__(self):
        self._suspend_lock = Lock()
        self._suspended = False
        self._hwnd = None
        self._thread_id = None
        self._user = None

    def set_raw_input_suspended(self, suspended: bool) -> bool:
        target = bool(suspended)
        with self._suspend_lock:
            self._suspended = target
            hwnd = self._hwnd
            user = self._user
            message = _WM_APP_SUSPEND_RAW if target else _WM_APP_RESUME_RAW
        if not hwnd or user is None:
            return True
        try:
            return bool(user.PostMessageW(hwnd, message, 0, 0))
        except Exception:
            return False

    def run(self, stop, feed):
        if stop.is_set():
            return
        result_type = ctypes.c_ssize_t
        window_proc = ctypes.WINFUNCTYPE(result_type, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        event_proc = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                       wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)

        class WindowClass(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT), ("procedure", window_proc),
                ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
                ("instance", wintypes.HINSTANCE), ("icon", wintypes.HICON),
                ("cursor", wintypes.HANDLE), ("background", wintypes.HBRUSH),
                ("menu_name", wintypes.LPCWSTR), ("class_name", wintypes.LPCWSTR),
            ]

        message_pointer = ctypes.POINTER(wintypes.MSG)
        user = windows_dll("user32", {
            "RegisterClassW": (wintypes.ATOM, (ctypes.POINTER(WindowClass),)),
            "CreateWindowExW": (wintypes.HWND, (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                              wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                              wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)),
            "DefWindowProcW": (result_type, (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)),
            "DestroyWindow": (wintypes.BOOL, (wintypes.HWND,)),
            "UnregisterClassW": (wintypes.BOOL, (wintypes.LPCWSTR, wintypes.HINSTANCE)),
            "RegisterRawInputDevices": (wintypes.BOOL, (ctypes.POINTER(_RawInputDevice), wintypes.UINT, wintypes.UINT)),
            "GetRawInputData": (wintypes.UINT, (wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                               ctypes.POINTER(wintypes.UINT), wintypes.UINT)),
            "SetWinEventHook": (wintypes.HANDLE, (wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                                                event_proc, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)),
            "UnhookWinEvent": (wintypes.BOOL, (wintypes.HANDLE,)),
            "GetMessageW": (wintypes.BOOL, (message_pointer, wintypes.HWND, wintypes.UINT, wintypes.UINT)),
            "DispatchMessageW": (result_type, (message_pointer,)),
            "PostMessageW": (wintypes.BOOL, (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)),
            "PostThreadMessageW": (wintypes.BOOL, (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)),
            "PostQuitMessage": (None, (ctypes.c_int,)),
            "GetForegroundWindow": (wintypes.HWND, ()),
        })
        kernel = windows_dll("kernel32", {
            "GetModuleHandleW": (wintypes.HMODULE, (wintypes.LPCWSTR,)),
            "GetCurrentThreadId": (wintypes.DWORD, ()),
        })
        callback_error = None

        @window_proc
        def dispatch(hwnd, message, param, payload):
            nonlocal callback_error, raw_registered
            if message == _WM_APP_STOP:
                user.PostQuitMessage(0)
                return 0
            if message == _WM_APP_SUSPEND_RAW:
                if raw_registered:
                    register_raw(_RIDEV_REMOVE, None)
                    raw_registered = False
                return 0
            if message == _WM_APP_RESUME_RAW:
                if not raw_registered and not stop.is_set():
                    raw_registered = bool(register_raw(_RIDEV_INPUTSINK, hwnd))
                return 0
            if message == _WM_INPUT and not stop.is_set() and callback_error is None:
                try:
                    packet = _RawInput()
                    size = wintypes.UINT(ctypes.sizeof(packet))
                    copied = user.GetRawInputData(payload, _RID_INPUT, ctypes.byref(packet),
                                                  ctypes.byref(size), _RAW_HEADER_SIZE)
                    interactions = ()
                    if _RAW_HEADER_SIZE <= copied <= ctypes.sizeof(packet):
                        interactions = tuple(_raw_interactions(packet, copied))
                    ctypes.memset(ctypes.byref(packet), 0, ctypes.sizeof(packet))
                    for interaction in interactions:
                        feed(interaction)
                except Exception as error:
                    callback_error = error
            return user.DefWindowProcW(hwnd, message, param, payload)

        foreground = _foreground_events(user.GetForegroundWindow(), feed)

        @event_proc
        def on_event(hook, event, hwnd, object_id, child_id, thread_id, event_time):
            nonlocal callback_error
            if not stop.is_set() and callback_error is None:
                try:
                    foreground(hwnd)
                except Exception as error:
                    callback_error = error

        def register_raw(flags, target):
            devices = (_RawInputDevice * 2)(
                _RawInputDevice(1, 2, flags, target),
                _RawInputDevice(1, 6, flags, target),
            )
            return user.RegisterRawInputDevices(devices, len(devices), ctypes.sizeof(_RawInputDevice))

        instance = kernel.GetModuleHandleW(None)
        thread_id = kernel.GetCurrentThreadId()
        class_name = f"ShiguangRawInput-{uuid4().hex}"
        window_class = WindowClass(procedure=dispatch, instance=instance, class_name=class_name)
        if not user.RegisterClassW(ctypes.byref(window_class)):
            raise ctypes.WinError(ctypes.get_last_error())
        hwnd = hook = None
        raw_registered = False
        bridge = None
        bridge_lock = Lock()
        active = True

        def wake_on_stop():
            stop.wait()
            with bridge_lock:
                if active and not user.PostMessageW(hwnd, _WM_APP_STOP, 0, 0):
                    user.PostThreadMessageW(thread_id, _WM_QUIT, 0, 0)

        try:
            hwnd = user.CreateWindowExW(0, class_name, None, 0, 0, 0, 0, 0, -3, None, instance, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            with self._suspend_lock:
                self._hwnd = hwnd
                self._thread_id = thread_id
                self._user = user
                suspended = self._suspended
            if not suspended:
                raw_registered = register_raw(_RIDEV_INPUTSINK, hwnd)
                if not raw_registered:
                    raise ctypes.WinError(ctypes.get_last_error())
            hook = user.SetWinEventHook(_EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_FOREGROUND, None, on_event, 0, 0, 0)
            if not hook:
                raise ctypes.WinError(ctypes.get_last_error())
            bridge = Thread(target=wake_on_stop, name="shiguang-interactions-stop", daemon=True)
            bridge.start()
            message = wintypes.MSG()
            while True:
                status = user.GetMessageW(ctypes.byref(message), None, 0, 0)
                if status == -1:
                    raise ctypes.WinError(ctypes.get_last_error())
                if status == 0:
                    break
                user.DispatchMessageW(ctypes.byref(message))
                if stop.is_set() and message.message != _WM_APP_STOP:
                    break
            if callback_error is not None:
                raise callback_error
        finally:
            with bridge_lock:
                active = False
            with self._suspend_lock:
                if self._hwnd == hwnd:
                    self._hwnd = None
                    self._thread_id = None
                    self._user = None
            if bridge is not None and stop.is_set():
                bridge.join()
            if raw_registered:
                register_raw(_RIDEV_REMOVE, None)
            if hook:
                user.UnhookWinEvent(hook)
            if hwnd:
                user.DestroyWindow(hwnd)
            user.UnregisterClassW(class_name, instance)
