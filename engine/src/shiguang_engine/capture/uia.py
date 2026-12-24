import ctypes as ct
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from time import monotonic
from uuid import UUID


@dataclass(frozen=True)
class UIABudget:
    timeout: float = .5
    nodes: int = 256
    characters: int = 4000

    def __post_init__(self):
        if min(self.timeout, self.nodes, self.characters) <= 0:
            raise ValueError("UIA budgets must be positive")


@dataclass(frozen=True)
class UIAEvidence:
    text: str = ""
    visual: bool = False
    complete: bool = True
    reason: str | None = field(default=None, compare=False)
    nodes: int = field(default=0, compare=False)


def extract_tree(root, budget=UIABudget(), *, deadline=None, clock=monotonic, publish=None):
    if deadline is None:
        deadline = clock() + budget.timeout
    remaining = budget.characters
    nodes = 0
    parts = []
    visual = False
    stack = [iter((root,))]

    def evidence(reason=None):
        return UIAEvidence("\n".join(parts), visual, reason is None, reason, nodes)

    try:
        while stack:
            if clock() >= deadline:
                return evidence("deadline")
            if nodes >= budget.nodes or remaining <= 0:
                return evidence("nodes" if nodes >= budget.nodes else "characters")
            node = next(stack[-1], None)
            if node is None:
                stack.pop()
                continue
            nodes += 1
            if node.sensitive:
                continue
            visual |= node.visual
            text = node.text[:remaining].strip()
            if text:
                parts.append(text)
                remaining -= len(text) + 1
                if publish:
                    publish(evidence("call_timeout"))
            stack.append(iter(node.children()))
    finally:
        for iterator in reversed(stack):
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
    if clock() >= deadline:
        return evidence("deadline")
    return evidence()


def _method(interface, index, result, *arguments):
    vtable = ct.cast(interface, ct.POINTER(ct.POINTER(ct.c_void_p)))[0]
    return ct.WINFUNCTYPE(result, ct.c_void_p, *arguments)(vtable[index])


def _check(status):
    if status < 0:
        raise OSError(status & 0xffffffff, "UI Automation HRESULT")


def _out(interface, index, value_type, *inputs):
    value = value_type()
    method = _method(interface, index, ct.c_long, *(type(arg) for arg in inputs), ct.POINTER(value_type))
    _check(method(interface, *inputs, ct.byref(value)))
    return value.value


def _release(interface):
    if interface:
        _method(interface, 2, ct.c_ulong)(interface)


class _AutomationNode:
    def __init__(self, element, walker, oleaut):
        self.element, self.walker, self.oleaut = element, walker, oleaut

    def _string(self, index):
        pointer = _out(self.element, index, ct.c_void_p)
        try:
            return ct.wstring_at(pointer, self.oleaut.SysStringLen(pointer)) if pointer else ""
        finally:
            self.oleaut.SysFreeString(pointer)

    @cached_property
    def control_type(self):
        return _out(self.element, 21, ct.c_int)

    @property
    def sensitive(self):
        return bool(_out(self.element, 35, ct.c_int)) or self.control_type in (50003, 50004)

    @property
    def visual(self):
        if self.control_type in (50006, 50025):
            return True
        class_name = self._string(30).casefold()
        return any(marker in class_name for marker in ("canvas", "video", "renderwidget"))

    @property
    def text(self):
        if self.control_type == 50020:
            return self._string(23)
        return ""

    def children(self):
        child = _out(self.walker, 4, ct.c_void_p, ct.c_void_p(self.element))
        while child:
            try:
                yield _AutomationNode(child, self.walker, self.oleaut)
                sibling = _out(self.walker, 6, ct.c_void_p, ct.c_void_p(child))
            finally:
                _release(child)
            child = sibling


@contextmanager
def _automation():
    ole = ct.WinDLL("ole32")
    oleaut = ct.WinDLL("oleaut32")
    ole.CoInitializeEx.argtypes = (ct.c_void_p, ct.c_ulong)
    ole.CoInitializeEx.restype = ct.c_long
    ole.CoCreateInstance.argtypes = (ct.c_void_p, ct.c_void_p, ct.c_ulong, ct.c_void_p, ct.POINTER(ct.c_void_p))
    ole.CoCreateInstance.restype = ct.c_long
    ole.CoUninitialize.restype = None
    oleaut.SysStringLen.argtypes = (ct.c_void_p,)
    oleaut.SysStringLen.restype = ct.c_uint
    oleaut.SysFreeString.argtypes = (ct.c_void_p,)
    oleaut.SysFreeString.restype = None
    clsid = ct.create_string_buffer(UUID("ff48dba4-60ef-4201-aa87-54103eef594e").bytes_le)
    iid = ct.create_string_buffer(UUID("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee").bytes_le)
    _check(ole.CoInitializeEx(None, 0))
    automation = ct.c_void_p()
    try:
        _check(ole.CoCreateInstance(clsid, None, 1, iid, ct.byref(automation)))
        yield automation.value, oleaut
    finally:
        _release(automation.value)
        ole.CoUninitialize()


class WindowsUIA:
    def __call__(self, foreground, budget, *, deadline=None, publish=None):
        if deadline is None:
            deadline = monotonic() + budget.timeout
        try:
            with _automation() as (automation, oleaut):
                element = None
                walker = None
                try:
                    if monotonic() >= deadline:
                        return UIAEvidence(complete=False, reason="setup_timeout")
                    element = _out(automation, 6, ct.c_void_p, ct.c_void_p(foreground.handle))
                    if monotonic() >= deadline:
                        return UIAEvidence(complete=False, reason="setup_timeout")
                    if not element or _out(element, 20, ct.c_int) != foreground.pid:
                        return UIAEvidence(complete=False, reason="foreground_mismatch")
                    if monotonic() >= deadline:
                        return UIAEvidence(complete=False, reason="setup_timeout")
                    walker = _out(automation, 16, ct.c_void_p)
                    if monotonic() >= deadline:
                        return UIAEvidence(complete=False, reason="setup_timeout")
                    if not walker:
                        return UIAEvidence(complete=False, reason="no_walker")
                    if publish:
                        publish(UIAEvidence(complete=False, reason="call_timeout"))
                    return extract_tree(_AutomationNode(element, walker, oleaut), budget, deadline=deadline, publish=publish)
                finally:
                    _release(walker)
                    _release(element)
        except OSError as error:
            reason = f"hresult_0x{error.errno:08x}" if error.errno else "com_error"
            return UIAEvidence(complete=False, reason=reason)
        except AttributeError:
            if hasattr(ct, "WinDLL"):
                raise
            return UIAEvidence(complete=False, reason="unsupported_platform")
