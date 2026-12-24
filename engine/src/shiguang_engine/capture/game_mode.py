"""Game detection and process-liveness helpers for capture hibernation."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import ntpath
import sys
from threading import Lock

from .foreground import Foreground, windows_dll


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_QUNS_RUNNING_D3D_FULL_SCREEN = 3

GAME_LIBRARY_MARKERS = (
    "\\steamapps\\common\\",
    "\\epic games\\",
    "\\riot games\\",
    "\\wegameapps\\",
    "\\rail_apps\\",
    "\\ubisoft game launcher\\games\\",
    "\\ea games\\",
    "\\origin games\\",
    "\\gog galaxy\\games\\",
    "\\xboxgames\\",
    "\\mihoyo\\",
    "\\hoyoverse\\",
    "\\battle.net\\",
    "\\kuro games\\",
)

LAUNCHER_EXECUTABLES = frozenset({
    "steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe",
    "riotclientservices.exe", "riotclientux.exe", "wegame.exe",
    "battle.net.exe", "eadesktop.exe", "upc.exe", "launcher.exe",
    "origin.exe", "goggalaxy.exe", "galaxyclient.exe",
    "ubisoftconnect.exe", "ubisoftgamelauncher.exe", "riotclient.exe",
})

KNOWN_GAME_EXECUTABLES = frozenset({
    "cs2.exe", "csgo.exe", "valorant-win64-shipping.exe",
    "r5apex.exe", "r5apex_dx12.exe", "tslgame.exe",
    "deltaforceclient-win64-shipping.exe", "league of legends.exe",
    "dota2.exe", "overwatch.exe", "narakabladepoint.exe", "cod.exe",
    "bf2042.exe", "rainbowsix.exe", "rainbowsix_be.exe",
    "rainbowsix_vulkan.exe", "escapefromtarkov.exe", "destiny2.exe",
    "helldivers2.exe", "marvel-win64-shipping.exe", "deadlock.exe",
    "yuanshen.exe", "genshinimpact.exe", "starrail.exe",
    "zenlesszonezero.exe", "client-win64-shipping.exe",
    "b1-win64-shipping.exe", "eldenring.exe", "cyberpunk2077.exe",
    "gta5.exe", "gtav.exe", "minecraft.windows.exe",
})

EXCLUDED_FULLSCREEN_EXECUTABLES = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "vlc.exe", "potplayermini64.exe", "mpv.exe", "explorer.exe",
    "dwm.exe", "shiguang-desktop.exe",
})


def _normalize_executable(value: str | None) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    name = ntpath.basename(value.strip()).lower()
    return name if name.endswith(".exe") else f"{name}.exe"


def _matches_app(executable: str, executable_path: str | None, app: str) -> bool:
    target = _normalize_executable(app)
    return bool(target) and target in {
        _normalize_executable(executable), _normalize_executable(executable_path),
    }


def _is_fullscreen_monitor(foreground: Foreground, monitor_info=None) -> bool:
    if monitor_info is not None:
        try:
            return bool(monitor_info(foreground)) if callable(monitor_info) else bool(monitor_info)
        except Exception:
            return False
    handle = getattr(foreground, "handle", None)
    if not handle:
        return False
    try:
        user = windows_dll("user32", {
            "GetWindowRect": (wintypes.BOOL, (wintypes.HWND, ctypes.POINTER(wintypes.RECT))),
            "MonitorFromWindow": (wintypes.HMONITOR, (wintypes.HWND, wintypes.DWORD)),
            "GetMonitorInfoW": (wintypes.BOOL, (wintypes.HMONITOR, ctypes.c_void_p)),
        })
        rect = wintypes.RECT()
        if not user.GetWindowRect(handle, ctypes.byref(rect)):
            return False
        monitor = user.MonitorFromWindow(handle, 2)
        if not monitor:
            return False

        class MonitorInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(info)
        if not user.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return False
        return (
            rect.left <= info.rcMonitor.left and rect.top <= info.rcMonitor.top
            and rect.right >= info.rcMonitor.right and rect.bottom >= info.rcMonitor.bottom
        )
    except Exception:
        return False


def _is_unreal_fullscreen(executable: str, foreground: Foreground, monitor_info=None) -> bool:
    lowered = _normalize_executable(executable)
    return (
        (lowered.endswith("-win64-shipping.exe") or lowered.endswith("-win64-test.exe"))
        and _is_fullscreen_monitor(foreground, monitor_info)
    )


def _in_game_library(executable_path: str | None) -> bool:
    if not isinstance(executable_path, str) or not executable_path:
        return False
    normalized = executable_path.replace("/", "\\").lower()
    return any(marker in normalized for marker in GAME_LIBRARY_MARKERS)


class GameDetector:
    """Three-layer game detector with injectable platform calls."""

    def __init__(self, *, enabled=True, apps=(), fullscreen_query=None,
                 monitor_info=None, covers_monitor=None):
        if type(enabled) is not bool:
            raise ValueError("Invalid game mode enabled")
        self._lock = Lock()
        self._enabled = enabled
        self._apps = tuple(apps)
        self._fullscreen_query = fullscreen_query
        self._monitor_info = covers_monitor if covers_monitor is not None else monitor_info

    def configure(self, enabled: bool, apps=()):
        if type(enabled) is not bool:
            raise ValueError("Invalid game mode enabled")
        with self._lock:
            self._enabled = enabled
            self._apps = tuple(apps)

    def _native_fullscreen(self) -> bool:
        if self._fullscreen_query is not None:
            try:
                return self._fullscreen_query() == _QUNS_RUNNING_D3D_FULL_SCREEN
            except Exception:
                return False
        try:
            shell = windows_dll("shell32", {
                "SHQueryUserNotificationState": (ctypes.c_long, (ctypes.POINTER(ctypes.c_int),)),
            })
            state = ctypes.c_int()
            result = shell.SHQueryUserNotificationState(ctypes.byref(state))
            return result == 0 and state.value == _QUNS_RUNNING_D3D_FULL_SCREEN
        except Exception:
            return False

    def detect(
        self,
        foreground: Foreground | None,
        *,
        enabled: bool | None = None,
        apps: tuple[str, ...] | None = None,
        ignored_pids: frozenset[int] = frozenset(),
    ) -> Foreground | None:
        if foreground is None or not isinstance(foreground, Foreground):
            return None
        with self._lock:
            if enabled is None:
                enabled = self._enabled
            if apps is None:
                apps = self._apps
        if not enabled:
            return None
        if foreground.pid in ignored_pids:
            return None

        executable = foreground.app_name
        executable_path = foreground.executable_path
        for app in apps:
            if _matches_app(executable, executable_path, app):
                return foreground

        normalized = _normalize_executable(executable)
        if normalized in KNOWN_GAME_EXECUTABLES:
            return foreground
        if normalized not in LAUNCHER_EXECUTABLES and _in_game_library(executable_path):
            return foreground
        if normalized not in LAUNCHER_EXECUTABLES and _is_unreal_fullscreen(
            executable, foreground, self._monitor_info
        ):
            return foreground

        if (
            normalized not in EXCLUDED_FULLSCREEN_EXECUTABLES
            and normalized not in LAUNCHER_EXECUTABLES
            and self._native_fullscreen()
        ):
            return foreground
        return None


def _open_process(kernel, pid: int):
    return kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)


def _exit_code_still_active(kernel, process) -> bool:
    code = wintypes.DWORD()
    if not kernel.GetExitCodeProcess(process, ctypes.byref(code)):
        return False
    return code.value == _STILL_ACTIVE


def is_process_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            import os
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel = windows_dll("kernel32", {
        "OpenProcess": (wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
        "CloseHandle": (wintypes.BOOL, (wintypes.HANDLE,)),
        "GetExitCodeProcess": (wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))),
        "GetLastError": (wintypes.DWORD, ()),
        "CreateToolhelp32Snapshot": (wintypes.HANDLE, (wintypes.DWORD, wintypes.DWORD)),
        "Process32FirstW": (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_void_p)),
        "Process32NextW": (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_void_p)),
    })
    process = _open_process(kernel, pid)
    if process:
        try:
            return _exit_code_still_active(kernel, process)
        finally:
            kernel.CloseHandle(process)
    last_error = kernel.GetLastError() if hasattr(kernel, "GetLastError") else ctypes.get_last_error()
    if last_error != _ERROR_ACCESS_DENIED:
        return False

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    snapshot = kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, 0, -1, _INVALID_HANDLE_VALUE):
        return False
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32ProcessID == pid:
                return True
            found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        return False
    finally:
        kernel.CloseHandle(snapshot)
