import ctypes
import ntpath
import os
from ctypes import wintypes
from dataclasses import dataclass


def windows_dll(name, signatures):
    if os.name != "nt":
        raise OSError("This adapter requires Windows")
    library = ctypes.WinDLL(name, use_last_error=True)
    for function, (result, arguments) in signatures.items():
        method = getattr(library, function)
        method.restype = result
        method.argtypes = arguments
    return library


@dataclass(frozen=True)
class Foreground:
    handle: int
    pid: int
    app_name: str
    window_title: str
    monitor: int | None = None
    executable_path: str | None = None


class WindowsForeground:
    def __init__(self):
        self._enum_callback_type = (
            ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            if hasattr(ctypes, "WINFUNCTYPE") else None
        )
        self.user = windows_dll("user32", {
            "GetForegroundWindow": (wintypes.HWND, ()),
            "MonitorFromWindow": (wintypes.HMONITOR, (wintypes.HWND, wintypes.DWORD)),
            "GetWindowThreadProcessId": (wintypes.DWORD, (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))),
            "GetWindowTextW": (ctypes.c_int, (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)),
            "EnumWindows": (wintypes.BOOL, (self._enum_callback_type or ctypes.c_void_p, wintypes.LPARAM)),
            "IsWindowVisible": (wintypes.BOOL, (wintypes.HWND,)),
        })
        self.kernel = windows_dll("kernel32", {
            "OpenProcess": (wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
            "CloseHandle": (wintypes.BOOL, (wintypes.HANDLE,)),
            "QueryFullProcessImageNameW": (
                wintypes.BOOL, (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
            ),
        })

    def _window_identity(self, handle, pid, include_empty_title=False):
        process = self.kernel.OpenProcess(0x1000, False, pid)
        if not process:
            return None
        try:
            path = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path))
            if not self.kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
                return None
            title = ctypes.create_unicode_buffer(4096)
            self.user.GetWindowTextW(handle, title, len(title))
            if not include_empty_title and not title.value.strip():
                return None
            return Foreground(
                handle, pid, ntpath.basename(path.value), title.value,
                self.user.MonitorFromWindow(handle, 0), path.value,
            )
        finally:
            self.kernel.CloseHandle(process)

    def visible_windows(self):
        """Enumerate visible top-level windows with their display monitor for secondary-screen privacy."""

        if not hasattr(ctypes, "WINFUNCTYPE"):
            return []
        callback_type = self._enum_callback_type
        windows = []

        @callback_type
        def collect(handle, _data):
            try:
                if not self.user.IsWindowVisible(handle):
                    return True
                pid = wintypes.DWORD()
                if not self.user.GetWindowThreadProcessId(handle, ctypes.byref(pid)):
                    return True
                identity = self._window_identity(handle, pid.value, include_empty_title=True)
                if identity is not None and identity.app_name:
                    windows.append(identity)
            except Exception:
                pass
            return True

        try:
            self.user.EnumWindows(collect, 0)
        except Exception:
            return []
        return windows

    def __call__(self):
        handle = self.user.GetForegroundWindow()
        if not handle:
            return None
        pid = wintypes.DWORD()
        if not self.user.GetWindowThreadProcessId(handle, ctypes.byref(pid)):
            return None
        return self._window_identity(handle, pid.value, include_empty_title=True)
