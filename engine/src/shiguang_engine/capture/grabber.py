import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Protocol

from PIL import Image

from .foreground import windows_dll


@dataclass(frozen=True)
class Display:
    identifier: str
    bounds: tuple[int, int, int, int]
    monitor: int | None = field(default=None, compare=False)
    primary: bool = False
    name: str = ""


@dataclass(frozen=True)
class GrabbedFrame:
    display: Display
    image: Image.Image
    backend: str
    fallback: str | None = None


class Grabber(Protocol):
    def displays(self) -> list[Display]: ...
    def grab(self, display: Display) -> Image.Image: ...


class FrameGrabber(Protocol):
    def displays(self) -> list[Display]: ...
    def grab(self, display: Display, on_fallback=None) -> GrabbedFrame: ...


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("monitor", wintypes.RECT), ("work", wintypes.RECT),
        ("flags", wintypes.DWORD), ("device", wintypes.WCHAR * 32),
    ]


class _BitmapHeader(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
        ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD), ("x_resolution", wintypes.LONG), ("y_resolution", wintypes.LONG),
        ("colors", wintypes.DWORD), ("important_colors", wintypes.DWORD),
    ]


class _DisplayDeviceW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class _Luid(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _DisplayConfigRational(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class _DisplayConfigPathSourceInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", _Luid),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("statusFlags", wintypes.UINT),
    ]


class _DisplayConfigPathTargetInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", _Luid),
        ("id", wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("rotation", wintypes.UINT),
        ("scaling", wintypes.UINT),
        ("refreshRate", _DisplayConfigRational),
        ("scanLineOrdering", wintypes.UINT),
        ("targetAvailable", wintypes.BOOL),
        ("statusFlags", wintypes.UINT),
    ]


class _DisplayConfigPathInfo(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", _DisplayConfigPathSourceInfo),
        ("targetInfo", _DisplayConfigPathTargetInfo),
        ("flags", wintypes.UINT),
    ]


class _DisplayConfigDeviceInfoHeader(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.UINT),
        ("size", wintypes.UINT),
        ("adapterId", _Luid),
        ("id", wintypes.UINT),
    ]


class _DisplayConfigSourceDeviceName(ctypes.Structure):
    _fields_ = [
        ("header", _DisplayConfigDeviceInfoHeader),
        ("viewGdiDeviceName", wintypes.WCHAR * 32),
    ]


class _DisplayConfigTargetDeviceName(ctypes.Structure):
    _fields_ = [
        ("header", _DisplayConfigDeviceInfoHeader),
        ("flags", wintypes.UINT),
        ("outputTechnology", wintypes.UINT),
        ("edidManufactureId", wintypes.WORD),
        ("edidProductCodeId", wintypes.WORD),
        ("connectorInstance", wintypes.UINT),
        ("monitorFriendlyDeviceName", wintypes.WCHAR * 64),
        ("monitorDevicePath", wintypes.WCHAR * 128),
    ]


_DISPLAY_CONFIG_GET_SOURCE_NAME = 1
_DISPLAY_CONFIG_GET_TARGET_NAME = 2
_QDC_ONLY_ACTIVE_PATHS = 0x00000002
_ERROR_INSUFFICIENT_BUFFER = 122
_MONITORINFOF_PRIMARY = 0x00000001
_DISPLAY_NAME_PLACEHOLDERS = frozenset({
    "generic pnp monitor",
    "generic non-pnp monitor",
    "generic pnp display",
    "generic non-pnp display",
    "通用即插即用监视器",
    "通用非即插即用监视器",
    "通用即插即用显示器",
    "通用非即插即用显示器",
    "default monitor",
    "默认监视器",
    "unknown monitor",
    "未知监视器",
})


def _clean_display_name(value: str) -> str:
    if not isinstance(value, str):
        return ""
    name = value.replace("\0", "").strip()
    if not name or name.casefold() in _DISPLAY_NAME_PLACEHOLDERS:
        return ""
    return name[:128]


def _display_sort_key(display: Display):
    left, top, _right, _bottom = display.bounds
    return (left, top, not display.primary, display.identifier)


def _query_display_config_names() -> dict[str, str]:
    user = windows_dll("user32", {
        "GetDisplayConfigBufferSizes": (wintypes.LONG, (
            wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
        )),
        "QueryDisplayConfig": (wintypes.LONG, (
            wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(_DisplayConfigPathInfo),
            ctypes.POINTER(wintypes.UINT), ctypes.c_void_p, ctypes.c_void_p,
        )),
        "DisplayConfigGetDeviceInfo": (wintypes.LONG, (ctypes.c_void_p,)),
    })
    names: dict[str, str] = {}
    for _attempt in range(2):
        path_count = wintypes.UINT()
        mode_count = wintypes.UINT()
        if user.GetDisplayConfigBufferSizes(
            _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(path_count), ctypes.byref(mode_count)
        ) != 0:
            return {}
        paths = (_DisplayConfigPathInfo * max(1, path_count.value))()
        modes = (ctypes.c_byte * max(64, mode_count.value * 64))()
        path_count.value = len(paths)
        result = user.QueryDisplayConfig(
            _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(path_count), paths,
            ctypes.byref(mode_count), ctypes.cast(modes, ctypes.c_void_p), None,
        )
        if result == _ERROR_INSUFFICIENT_BUFFER:
            continue
        if result != 0:
            return {}
        for index in range(path_count.value):
            path = paths[index]
            source = _DisplayConfigSourceDeviceName()
            source.header.type = _DISPLAY_CONFIG_GET_SOURCE_NAME
            source.header.adapterId.LowPart = path.sourceInfo.adapterId.LowPart
            source.header.adapterId.HighPart = path.sourceInfo.adapterId.HighPart
            source.header.id = path.sourceInfo.id
            source.header.size = ctypes.sizeof(source)
            if user.DisplayConfigGetDeviceInfo(ctypes.byref(source)) != 0:
                continue
            identifier = source.viewGdiDeviceName.strip()
            if not identifier:
                continue
            target = _DisplayConfigTargetDeviceName()
            target.header.type = _DISPLAY_CONFIG_GET_TARGET_NAME
            target.header.adapterId.LowPart = path.targetInfo.adapterId.LowPart
            target.header.adapterId.HighPart = path.targetInfo.adapterId.HighPart
            target.header.id = path.targetInfo.id
            target.header.size = ctypes.sizeof(target)
            if user.DisplayConfigGetDeviceInfo(ctypes.byref(target)) != 0:
                continue
            friendly = _clean_display_name(target.monitorFriendlyDeviceName)
            if friendly:
                names[identifier] = friendly
        return names
    return names


def _enum_display_device_name(identifier: str) -> str:
    user = windows_dll("user32", {
        "EnumDisplayDevicesW": (wintypes.BOOL, (
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DisplayDeviceW), wintypes.DWORD,
        )),
    })
    device = _DisplayDeviceW()
    device.cb = ctypes.sizeof(device)
    if user.EnumDisplayDevicesW(identifier, 0, ctypes.byref(device), 0):
        return _clean_display_name(device.DeviceString)
    return ""


class WindowsGDI:
    def displays(self):
        callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )
        user = windows_dll("user32", {
            "EnumDisplayMonitors": (wintypes.BOOL, (wintypes.HDC, ctypes.c_void_p, callback_type, wintypes.LPARAM)),
            "GetMonitorInfoW": (wintypes.BOOL, (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))),
            "SetThreadDpiAwarenessContext": (ctypes.c_void_p, (ctypes.c_void_p,)),
        })
        displays = []
        failed = False

        @callback_type
        def collect(handle, _dc, _rect, _data):
            nonlocal failed
            info = _MonitorInfo()
            info.size = ctypes.sizeof(info)
            if not user.GetMonitorInfoW(handle, ctypes.byref(info)):
                failed = True
                return False
            rect = info.monitor
            displays.append(Display(
                info.device, (rect.left, rect.top, rect.right, rect.bottom), handle,
                bool(info.flags & _MONITORINFOF_PRIMARY),
            ))
            return True

        previous = user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            if not previous or not user.EnumDisplayMonitors(None, None, collect, 0) or failed:
                raise OSError("Unable to enumerate physical display bounds")
        finally:
            if previous:
                user.SetThreadDpiAwarenessContext(previous)
        try:
            config_names = _query_display_config_names()
        except Exception:
            config_names = {}
        enriched = []
        for display in displays:
            name = _clean_display_name(config_names.get(display.identifier, ""))
            if not name:
                try:
                    name = _clean_display_name(_enum_display_device_name(display.identifier))
                except Exception:
                    name = ""
            enriched.append(Display(
                display.identifier, display.bounds, display.monitor, display.primary, name,
            ))
        return sorted(enriched, key=_display_sort_key)

    def grab(self, display):
        left, top, right, bottom = display.bounds
        width, height = right - left, bottom - top
        if min(width, height) <= 0:
            raise ValueError("Display bounds must have positive dimensions")
        dc, handle, integer = wintypes.HDC, wintypes.HANDLE, ctypes.c_int
        user = windows_dll("user32", {
            "GetDC": (dc, (wintypes.HWND,)),
            "ReleaseDC": (integer, (wintypes.HWND, dc)),
            "SetThreadDpiAwarenessContext": (ctypes.c_void_p, (ctypes.c_void_p,)),
        })
        gdi = windows_dll("gdi32", {
            "CreateCompatibleDC": (dc, (dc,)),
            "DeleteDC": (wintypes.BOOL, (dc,)),
            "CreateCompatibleBitmap": (handle, (dc, integer, integer)),
            "DeleteObject": (wintypes.BOOL, (handle,)),
            "SelectObject": (handle, (dc, handle)),
            "BitBlt": (wintypes.BOOL, (dc, integer, integer, integer, integer, dc, integer, integer, wintypes.DWORD)),
            "GetDIBits": (integer, (dc, handle, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                    ctypes.POINTER(_BitmapHeader), wintypes.UINT)),
        })
        previous = user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        if not previous:
            raise OSError("Unable to set capture DPI awareness")
        screen = memory = bitmap = None
        try:
            screen = user.GetDC(None)
            memory = gdi.CreateCompatibleDC(screen) if screen else None
            bitmap = gdi.CreateCompatibleBitmap(screen, width, height) if memory else None
            original = gdi.SelectObject(memory, bitmap) if bitmap else None
            if not original:
                raise OSError("Unable to create GDI capture bitmap")
            try:
                if not gdi.BitBlt(memory, 0, 0, width, height, screen, left, top, 0x40CC0020):
                    raise OSError("GDI BitBlt failed")
            finally:
                gdi.SelectObject(memory, original)
            header = _BitmapHeader(ctypes.sizeof(_BitmapHeader), width, -height, 1, 32)
            pixels = ctypes.create_string_buffer(width * height * 4)
            if gdi.GetDIBits(memory, bitmap, 0, height, pixels, ctypes.byref(header), 0) != height:
                raise OSError("GDI GetDIBits returned incomplete pixels")
            return Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")
        finally:
            if bitmap:
                gdi.DeleteObject(bitmap)
            if memory:
                gdi.DeleteDC(memory)
            if screen:
                user.ReleaseDC(None, screen)
            user.SetThreadDpiAwarenessContext(previous)


class FallbackGrabber:
    def __init__(self, gdi: Grabber, wgc: Grabber | None = None):
        self.gdi = gdi
        self.wgc = wgc

    def displays(self):
        return self.gdi.displays()

    def grab(self, display, on_fallback=None):
        reason = "wgc_unavailable"
        left, top, right, bottom = display.bounds
        size = (right - left, bottom - top)
        if self.wgc is not None:
            try:
                if display not in self.wgc.displays():
                    reason = "wgc_display_incompatible"
                else:
                    image = self.wgc.grab(display)
                    if image.size != size:
                        reason = "wgc_dimensions"
                    elif (image if image.mode == "RGB" else image.convert("RGB")).getbbox() is None:
                        reason = "wgc_black_frame"
                    else:
                        return GrabbedFrame(display, image, "wgc")
            except Exception:
                reason = "wgc_failed"
        if on_fallback is not None:
            on_fallback(reason)
        image = self.gdi.grab(display)
        if image.size != size:
            raise ValueError("GDI returned unexpected display dimensions")
        return GrabbedFrame(display, image, "gdi", reason)
