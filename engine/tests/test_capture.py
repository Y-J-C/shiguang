import ctypes
import inspect
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from shiguang_engine.capture.foreground import Foreground
from shiguang_engine.capture import grabber as grabber_module
from shiguang_engine.capture.grabber import Display, FallbackGrabber
from shiguang_engine.capture.ocr_gate import decide_ocr
from shiguang_engine.capture.ocr_worker import OCRWorker
from shiguang_engine.capture.pipeline import CapturePipeline, _perceptual_fingerprint, _perceptually_similar
from shiguang_engine.capture.triggers import TriggerScheduler, TriggerTiming
from shiguang_engine.capture import pipeline as capture_module, triggers, uia
from shiguang_engine.capture.uia import UIABudget, UIAEvidence, WindowsUIA, extract_tree
from shiguang_engine.mcp_config import CaptureConfig
from shiguang_engine.storage import Storage


DISPLAY = Display("synthetic-display", (-6, 0, 0, 4))
EDITOR = Foreground(10, 100, "editor.exe", "Draft")
BROWSER = Foreground(11, 200, "browser.exe", "Example")


def test_raw_input_layout():
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    assert ctypes.sizeof(triggers._RawInputHeader) == 8 + 2 * pointer_size
    assert triggers._RawInputHeader.device.offset == 8
    assert triggers._RawInputHeader.param.offset == 8 + pointer_size
    assert triggers._RawInput.payload.offset == 8 + 2 * pointer_size
    assert ctypes.sizeof(triggers._RawInputDevice) == 8 + pointer_size
    assert triggers._RawInputDevice.target.offset == 8
    assert ctypes.sizeof(triggers._RawMouse) == 24
    assert triggers._RawMouse.button_flags.offset == 4
    assert triggers._RawMouse.last_x.offset == 12
    assert ctypes.sizeof(triggers._RawKeyboard) == 16
    assert triggers._RawKeyboard.flags.offset == 2
    assert triggers._RawKeyboard.message.offset == 8


@pytest.mark.parametrize(("flags", "expected"), [
    (0, ()), (0x02, ()), (0x01, ("click",)), (0x04, ("click",)),
    (0x10, ("click",)), (0x40, ("click",)), (0x100, ("click",)),
    (0x400, ("scroll",)), (0x800, ("scroll",)), (0x801, ("click", "scroll")),
])
def test_raw_mouse_events(flags, expected):
    packet = triggers._RawInput()
    packet.payload.mouse.last_x = 100
    packet.payload.mouse.button_flags = flags
    assert tuple(triggers._raw_interactions(packet, ctypes.sizeof(packet))) == expected


@pytest.mark.parametrize(("flags", "expected"), [(0, ("input",)), (2, ("input",)), (1, ()), (3, ())])
def test_raw_keyboard_events_expose_only_interaction_kind(flags, expected):
    packet = triggers._RawInput()
    packet.header.type = 1
    packet.payload.keyboard.flags = flags
    packet.payload.keyboard.make_code = 42
    packet.payload.keyboard.virtual_key = 65
    size = triggers._RAW_HEADER_SIZE + ctypes.sizeof(triggers._RawKeyboard)
    assert tuple(triggers._raw_interactions(packet, size)) == expected
    assert tuple(triggers._raw_interactions(packet, size - 1)) == ()


def test_foreground_events_deduplicate_and_ignore_missing_windows():
    events = []
    on_foreground = triggers._foreground_events(10, events.append)
    for hwnd in (10, 11, 11, None, 11, 10):
        on_foreground(hwnd)
    assert events == ["window_change", "window_change"]
    assert "SetWindowsHookExW" not in inspect.getsource(triggers)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows Raw Input")
@pytest.mark.parametrize("stop_path", ["window_message", "thread_message", "already_stopped"])
def test_windows_interactions_real_message_pump(monkeypatch, stop_path):
    already_stopped = stop_path == "already_stopped"
    ready = Event()
    stop = Event()
    calls = []
    errors = []
    load_dll = triggers.windows_dll

    def observe(name, method):
        def call(*args):
            if name == "GetMessageW":
                ready.set()
            result = method(*args)
            if name != "GetMessageW":
                calls.append((name, bool(result)))
            return result
        return call

    def monitored_dll(name, signatures):
        library = load_dll(name, signatures)
        if name == "user32":
            for function in ("RegisterClassW", "CreateWindowExW", "RegisterRawInputDevices",
                             "SetWinEventHook", "GetMessageW", "UnhookWinEvent", "DestroyWindow",
                             "UnregisterClassW"):
                setattr(library, function, observe(function, getattr(library, function)))
            if stop_path == "thread_message":
                library.PostMessageW = lambda *args: False
                library.PostThreadMessageW = observe("PostThreadMessageW", library.PostThreadMessageW)
        return library

    def listen():
        try:
            triggers.WindowsInteractions().run(stop, lambda interaction: None)
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(triggers, "windows_dll", monitored_dll)
    if already_stopped:
        stop.set()
    listener = Thread(target=listen, daemon=True)
    listener.start()
    try:
        if not already_stopped:
            assert ready.wait(3), errors
    finally:
        stop.set()
        listener.join(1)
    assert not listener.is_alive()
    assert not errors
    expected = ["RegisterClassW", "CreateWindowExW", "RegisterRawInputDevices", "SetWinEventHook"]
    if stop_path == "thread_message":
        expected.append("PostThreadMessageW")
    expected.extend(["RegisterRawInputDevices", "UnhookWinEvent", "DestroyWindow", "UnregisterClassW"])
    assert calls == ([] if already_stopped else [(function, True) for function in expected])


def wait_until(predicate):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        result = predicate()
        if result:
            return result
        sleep(.01)
    pytest.fail("Timed out waiting for capture evidence")


def test_capture_defaults():
    assert UIABudget().timeout == .5
    assert CapturePipeline(None, None, None, None, None).ocr_options["capacity"] == 32
    assert TriggerTiming() == TriggerTiming(debounce=.5, input_pause=.7, scroll_pause=.7, idle=30, timer=5)


def test_debounce_pause_idle_timer_and_input_shape():
    now = 0
    timing = TriggerTiming(debounce=2, input_pause=4, scroll_pause=3, idle=20, timer=5)
    scheduler = TriggerScheduler(clock=lambda: now, timing=timing)
    scheduler.feed("window_change")
    now = 1
    scheduler.feed("click")
    scheduler.feed("input")
    assert scheduler.due() == ()
    now = 2
    scheduler.feed("scroll")
    now = 3
    assert scheduler.due() == ("window_change",)
    scheduler.feed("input")
    now = 5
    assert scheduler.due() == ("scroll_idle",)
    now = 7
    assert scheduler.due() == ("input_idle",)
    now = 27
    assert scheduler.due() == ("idle",)
    assert scheduler.due() == ()
    with pytest.raises(TypeError):
        scheduler.feed("input", "secret")
    with pytest.raises(KeyError):
        scheduler.feed("secret")
    assert scheduler.pending == {}
    timer = TriggerScheduler(mode="timer", clock=lambda: now, timing=timing)
    timer.feed("click")
    now = 32
    assert timer.due() == ("timer",)


def test_trigger_next_wait_caps_delays_and_separates_window_and_click_debounce():
    now = 0.0
    timing = TriggerTiming(
        debounce=.4, click_debounce=1.2, input_pause=1.2,
        scroll_pause=1.2, idle=30,
    )
    scheduler = TriggerScheduler(clock=lambda: now, timing=timing)
    assert scheduler.next_wait() == 1.0

    scheduler.feed("window_change")
    assert scheduler.next_wait() == pytest.approx(.4)
    now = .3
    assert scheduler.next_wait() == pytest.approx(.1)
    now = .4
    assert scheduler.due() == ("window_change",)

    scheduler.feed("click")
    assert scheduler.next_wait() == 1.0
    now = 1.2
    assert scheduler.next_wait() == pytest.approx(.4)
    now = 1.6
    assert scheduler.due() == ("click",)

    scheduler.feed("window_change")
    now = 1.7
    scheduler.feed("click")
    assert scheduler.pending["direct"][1] == "window_change"
    assert scheduler.next_wait() == pytest.approx(.3)


def test_pipeline_windows_uses_gentle_production_timing(tmp_path):
    pipeline = CapturePipeline.windows(Storage(tmp_path), ocr_backend="rapidocr")
    assert pipeline.scheduler.timing == TriggerTiming(
        debounce=.4, click_debounce=1.2, input_pause=1.2,
        scroll_pause=1.2, idle=30,
    )


def test_perceptual_fingerprint_merges_tiny_noise_but_keeps_content_changes():
    same = Image.new("RGB", (640, 360), "white")
    tiny_noise = same.copy()
    tiny_noise.putpixel((639, 359), (0, 0, 0))
    different_color = Image.new("RGB", (640, 360), "black")
    text_change = same.copy()
    ImageDraw.Draw(text_change).rectangle((250, 150, 390, 210), fill="black")

    def signature(image):
        return image.size, _perceptual_fingerprint(image)

    assert _perceptually_similar(signature(same), signature(same))
    assert _perceptually_similar(signature(same), signature(tiny_noise))
    assert not _perceptually_similar(signature(same), signature(different_color))
    assert not _perceptually_similar(signature(same), signature(text_change))


def test_pipeline_dedupes_repeated_telemetry_but_records_state_changes(tmp_path):
    storage = Storage(tmp_path)
    grabber = FallbackGrabber(Grab())
    uia_result = [UIAEvidence(complete=False, reason="call_timeout")]
    pipeline = CapturePipeline(
        storage, grabber, lambda: EDITOR, lambda *_: uia_result[0], OCR(),
        scheduler=ManualScheduler(), minimum_characters=5,
    )
    pipeline.start()
    try:
        for _ in range(3):
            pipeline._capture_display(DISPLAY, "click")
        recorded = events(storage)
        assert sum(kind == "frame_backend" for kind, _ in recorded) == 1
        assert sum(kind == "uia_result" for kind, _ in recorded) == 1

        uia_result[0] = UIAEvidence("synthetic complete", complete=True)
        pipeline._capture_display(DISPLAY, "click")
        pipeline._capture_display(DISPLAY, "click")
        assert sum(kind == "uia_result" for kind, _ in events(storage)) == 2

        uia_result[0] = UIAEvidence(complete=False, reason="call_timeout")
        pipeline._capture_display(DISPLAY, "click")
        assert sum(kind == "uia_result" for kind, _ in events(storage)) == 3

        grabber.wgc = Grab("blue")
        pipeline._capture_display(DISPLAY, "click")
        assert sum(kind == "frame_backend" for kind, _ in events(storage)) == 2
    finally:
        assert pipeline.stop()


def test_foreground_unknown_is_deduplicated_until_foreground_recovers(tmp_path):
    storage = Storage(tmp_path)
    current = [None]
    pipeline = CapturePipeline(
        storage, FallbackGrabber(Grab()), lambda: current[0],
        lambda *_: UIAEvidence("synthetic complete", complete=True), OCR(),
        scheduler=ManualScheduler(), minimum_characters=5,
    )
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        pipeline._capture_display(DISPLAY, "click")
        assert sum(kind == "foreground_unknown" for kind, _ in events(storage)) == 1
        current[0] = EDITOR
        pipeline._capture_display(DISPLAY, "click")
        current[0] = None
        pipeline._capture_display(DISPLAY, "click")
        assert sum(kind == "foreground_unknown" for kind, _ in events(storage)) == 2
    finally:
        assert pipeline.stop()


@dataclass
class Node:
    text: str
    descendants: tuple = ()
    sensitive: bool = False
    visual: bool = False

    def children(self):
        return iter(self.descendants)


def test_uia_prunes_sensitive_subtree_before_reading_and_enforces_budgets():
    class Sensitive:
        sensitive = True

        def __getattr__(self, name):
            pytest.fail(f"Sensitive node must not access {name}")

    root = Node("public", (Sensitive(), Node("readable", visual=True)))
    assert extract_tree(root) == UIAEvidence("public\nreadable", True)
    assert extract_tree(root, UIABudget(nodes=2)) == UIAEvidence("public", False, False)
    assert extract_tree(root, UIABudget(characters=9)) == UIAEvidence("public\nre", True, False)
    ticks = iter((0, 0, 1))
    partial = extract_tree(root, clock=lambda: next(ticks))
    assert partial == UIAEvidence("public", complete=False)
    assert partial.reason == "deadline" and partial.nodes == 1


def test_uia_releases_interfaces_on_budget_and_com_error(monkeypatch):
    released = []

    @contextmanager
    def automation():
        try:
            yield 1, None
        finally:
            released.append(1)

    def output(interface, index, value_type, *args):
        values = {(1, 6): 2, (2, 20): EDITOR.pid, (1, 16): 3, (2, 35): 0,
                  (2, 21): 50006, (3, 4): 4, (4, 35): 1}
        if (interface, index) == (3, 6):
            raise OSError("test COM error")
        return values[interface, index]

    monkeypatch.setattr(uia, "_automation", automation)
    monkeypatch.setattr(uia, "_out", output)
    monkeypatch.setattr(uia, "_release", released.append)
    assert WindowsUIA()(EDITOR, UIABudget(nodes=2)) == UIAEvidence("", True, False)
    assert released == [4, 3, 2, 1]
    released.clear()
    assert WindowsUIA()(EDITOR, UIABudget()) == UIAEvidence(complete=False)
    assert released == [4, 3, 2, 1]


@pytest.mark.parametrize(("identity", "evidence", "decision"), [
    (True, UIAEvidence("readable"), "skip"),
    (False, UIAEvidence("readable"), "run"),
    (True, UIAEvidence("!"), "run"),
    (True, UIAEvidence("readable", visual=True), "run"),
    (True, UIAEvidence("readable", complete=False), "run"),
])
def test_ocr_gate(identity, evidence, decision):
    assert decide_ocr(identity, evidence, minimum_characters=5) == decision


class Grab:
    def __init__(self, outcome="blue", displays=(DISPLAY,)):
        self.outcome, self.monitors = outcome, displays

    def displays(self):
        return list(self.monitors)

    def grab(self, display):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return Image.new("RGB", (6, 4), self.outcome)


@pytest.mark.parametrize(("primary", "backend", "reason"), [
    (Grab("blue"), "wgc", None),
    (Grab("black"), "gdi", "wgc_black_frame"),
    (Grab(OSError()), "gdi", "wgc_failed"),
    (Grab(displays=()), "gdi", "wgc_display_incompatible"),
    (None, "gdi", "wgc_unavailable"),
])
def test_fallback(primary, backend, reason):
    fallbacks = []
    frame = FallbackGrabber(Grab(), primary).grab(DISPLAY, fallbacks.append)
    assert (frame.display, frame.backend, frame.fallback) == (DISPLAY, backend, reason)
    assert fallbacks == ([reason] if reason else [])


def test_display_metadata_defaults_and_stable_sorting():
    legacy = Display("legacy", (10, 20, 30, 40), 5)
    assert (legacy.primary, legacy.name) == (False, "")
    assert Display("legacy", (10, 20, 30, 40)) == Display("legacy", (10, 20, 30, 40), None, False, "")
    ordered = sorted([
        Display("\\\\.\\DISPLAY2", (1920, 0, 3840, 1080)),
        Display("\\\\.\\DISPLAY3", (-1280, 200, 0, 1224)),
        Display("\\\\.\\DISPLAY1", (0, 0, 1920, 1080), primary=True),
        Display("\\\\.\\DISPLAY0", (-1280, 0, 0, 1024)),
    ], key=grabber_module._display_sort_key)
    assert [item.identifier for item in ordered] == [
        "\\\\.\\DISPLAY0", "\\\\.\\DISPLAY3", "\\\\.\\DISPLAY1", "\\\\.\\DISPLAY2",
    ]
    for value in ("Generic PnP Monitor", "通用即插即用监视器", " ", "Unknown Monitor"):
        assert grabber_module._clean_display_name(value) == ""
    assert grabber_module._clean_display_name("SKY2711") == "SKY2711"


def test_windows_gdi_displays_primary_order_and_friendly_name_fallback(monkeypatch):
    monitors = {
        101: ("\\\\.\\DISPLAY2", (1920, 0, 4480, 1440), 0),
        102: ("\\\\.\\DISPLAY1", (0, 0, 1920, 1080), 1),
        103: ("\\\\.\\DISPLAY3", (-1280, 0, 0, 1024), 0),
    }

    class FakeUser:
        def SetThreadDpiAwarenessContext(self, _value):
            return 1

        def EnumDisplayMonitors(self, _hdc, _clip, callback, _data):
            for handle in monitors:
                callback(handle, None, None, 0)
            return True

        def GetMonitorInfoW(self, handle, info):
            target = ctypes.cast(info, ctypes.POINTER(grabber_module._MonitorInfo)).contents
            device, bounds, primary = monitors[handle]
            target.device = device
            target.monitor.left, target.monitor.top, target.monitor.right, target.monitor.bottom = bounds
            target.flags = 1 if primary else 0
            return True

    monkeypatch.setattr(grabber_module, "windows_dll", lambda _name, _signatures: FakeUser())
    monkeypatch.setattr(grabber_module, "_query_display_config_names", lambda: {
        "\\\\.\\DISPLAY1": "DELL U2723QE",
        "\\\\.\\DISPLAY3": "Generic PnP Monitor",
    })
    monkeypatch.setattr(grabber_module, "_enum_display_device_name", lambda identifier: (
        "MISMATCH" if identifier == "\\\\.\\DISPLAY2" else "通用即插即用监视器"
    ))

    displays = grabber_module.WindowsGDI().displays()
    assert [display.identifier for display in displays] == [
        "\\\\.\\DISPLAY3", "\\\\.\\DISPLAY1", "\\\\.\\DISPLAY2",
    ]
    assert [display.primary for display in displays] == [False, True, False]
    assert [display.name for display in displays] == ["", "DELL U2723QE", "MISMATCH"]


def test_windows_gdi_display_name_failures_never_break_enumeration(monkeypatch):
    class FakeUser:
        def SetThreadDpiAwarenessContext(self, _value):
            return 1

        def EnumDisplayMonitors(self, _hdc, _clip, callback, _data):
            callback(7, None, None, 0)
            return True

        def GetMonitorInfoW(self, _handle, info):
            target = ctypes.cast(info, ctypes.POINTER(grabber_module._MonitorInfo)).contents
            target.device = "\\\\.\\DISPLAY1"
            target.monitor.left, target.monitor.top, target.monitor.right, target.monitor.bottom = (0, 0, 1920, 1080)
            target.flags = 1
            return True

    monkeypatch.setattr(grabber_module, "windows_dll", lambda _name, _signatures: FakeUser())
    monkeypatch.setattr(grabber_module, "_query_display_config_names", lambda: (_ for _ in ()).throw(OSError("injected")))
    monkeypatch.setattr(grabber_module, "_enum_display_device_name", lambda _identifier: (_ for _ in ()).throw(OSError("injected")))
    displays = grabber_module.WindowsGDI().displays()
    assert len(displays) == 1
    assert (displays[0].identifier, displays[0].primary, displays[0].name) == ("\\\\.\\DISPLAY1", True, "")


def test_query_display_config_names_matches_gdi_source_to_target(monkeypatch):
    class FakeUser:
        def GetDisplayConfigBufferSizes(self, flags, path_count, mode_count):
            assert flags == 2
            path_count._obj.value = 1
            mode_count._obj.value = 1
            return 0

        def QueryDisplayConfig(self, flags, path_count, paths, mode_count, _modes, _topology):
            assert flags == 2 and path_count._obj.value == 1 and mode_count._obj.value == 1
            paths[0].sourceInfo.adapterId.LowPart = 7
            paths[0].sourceInfo.adapterId.HighPart = 0
            paths[0].sourceInfo.id = 2
            paths[0].targetInfo.adapterId.LowPart = 7
            paths[0].targetInfo.adapterId.HighPart = 0
            paths[0].targetInfo.id = 9
            return 0

        def DisplayConfigGetDeviceInfo(self, pointer):
            header = ctypes.cast(pointer, ctypes.POINTER(grabber_module._DisplayConfigDeviceInfoHeader)).contents
            if header.type == 1:
                source = ctypes.cast(pointer, ctypes.POINTER(grabber_module._DisplayConfigSourceDeviceName)).contents
                assert source.header.size == ctypes.sizeof(grabber_module._DisplayConfigSourceDeviceName)
                assert (source.header.adapterId.LowPart, source.header.id) == (7, 2)
                source.viewGdiDeviceName = "\\\\.\\DISPLAY1"
                return 0
            if header.type == 2:
                target = ctypes.cast(pointer, ctypes.POINTER(grabber_module._DisplayConfigTargetDeviceName)).contents
                assert target.header.size == ctypes.sizeof(grabber_module._DisplayConfigTargetDeviceName)
                assert (target.header.adapterId.LowPart, target.header.id) == (7, 9)
                target.monitorFriendlyDeviceName = "SKY2711"
                return 0
            return 87

    monkeypatch.setattr(grabber_module, "windows_dll", lambda _name, _signatures: FakeUser())
    assert grabber_module._query_display_config_names() == {"\\\\.\\DISPLAY1": "SKY2711"}


class OCR:
    def recognize(self, path):
        with Image.open(path) if isinstance(path, (str, Path)) else path as image:
            assert image.size == (6, 4)
        return {"text": "synthetic recognition", "lines": [{"box": [[1, 1], [3, 1], [3, 2], [1, 2]]}]}


def events(storage):
    with closing(sqlite3.connect(storage.path)) as connection:
        return [(kind, json.loads(detail)) for kind, detail in connection.execute(
            "SELECT kind, detail FROM events ORDER BY id"
        )]


def observation_ids(storage):
    with closing(sqlite3.connect(storage.path)) as connection:
        return [row[0] for row in connection.execute("SELECT id FROM observations ORDER BY id")]


class ManualScheduler:
    mode = "manual"

    def __init__(self):
        self.ready = False
        self.pending = {}

    def reset(self):
        pass

    def feed(self, interaction):
        pass

    def due(self):
        if not self.ready:
            return ()
        self.ready = False
        return ("click",)


def test_pipeline_applies_selected_displays_from_start(tmp_path):
    storage = Storage(tmp_path)
    first = Display("display-a", (0, 0, 6, 4))
    second = Display("display-b", (6, 0, 12, 4))
    third = Display("display-c", (12, 0, 18, 4))
    scheduler = ManualScheduler()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(Grab(displays=(third, first, second))),
        lambda: EDITOR, lambda *_: UIAEvidence("synthetic document"), OCR(),
        scheduler=scheduler, minimum_characters=5,
        display_mode="selected", selected_displays=(first.identifier, second.identifier),
    )
    assert pipeline.display_filter == CaptureConfig("selected", (first.identifier, second.identifier))
    pipeline.start()
    try:
        scheduler.ready = True
        pipeline.feed("click")
        wait_until(lambda: len(observation_ids(storage)) == 2)
        ids = observation_ids(storage)
        assert [storage.get_observation(identifier).display for identifier in ids] == [
            first.identifier, second.identifier,
        ]
    finally:
        assert pipeline.stop()


def test_pipeline_hot_switch_filter_and_selected_display_replug(tmp_path):
    storage = Storage(tmp_path)
    first = Display("display-a", (0, 0, 6, 4))
    second = Display("display-b", (6, 0, 12, 4))
    grabber = Grab("blue", displays=(first, second))
    scheduler = ManualScheduler()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(grabber), lambda: EDITOR,
        lambda *_: UIAEvidence("synthetic document"), OCR(),
        scheduler=scheduler, minimum_characters=5,
    )
    pipeline.start()
    try:
        scheduler.ready = True
        pipeline.feed("click")
        wait_until(lambda: len(observation_ids(storage)) == 2)
        assert [storage.get_observation(identifier).display for identifier in observation_ids(storage)] == [
            first.identifier, second.identifier,
        ]

        pipeline.set_display_filter("selected", (second.identifier,))
        assert pipeline.display_filter == CaptureConfig("selected", (second.identifier,))
        grabber.outcome = "green"
        scheduler.ready = True
        pipeline.feed("click")
        wait_until(lambda: len(observation_ids(storage)) == 3)
        assert storage.get_observation(3).display == second.identifier

        grabber.monitors = ()
        scheduler.ready = True
        pipeline.feed("click")
        sleep(.08)
        assert observation_ids(storage) == [1, 2, 3]
        assert pipeline.state.error is None

        grabber.monitors = (first, second)
        grabber.outcome = "orange"
        scheduler.ready = True
        pipeline.feed("click")
        wait_until(lambda: len(observation_ids(storage)) == 4)
        assert storage.get_observation(4).display == second.identifier
        assert pipeline.state.error is None
    finally:
        assert pipeline.stop()
    with pytest.raises(ValueError):
        pipeline.set_display_filter("selected", ())
    with pytest.raises(ValueError):
        pipeline.set_display_filter("invalid", (first.identifier,))


def test_pipeline_records_grab_fallback_once_per_session_display_and_reason(tmp_path):
    storage = Storage(tmp_path)
    other_display = Display("other-display", (0, 0, 6, 4))
    grabber = FallbackGrabber(Grab(displays=(DISPLAY, other_display)))
    pipeline = CapturePipeline(storage, grabber, lambda: EDITOR,
                               lambda *_: UIAEvidence("synthetic document"),
                               OCR(), scheduler=TriggerScheduler(clock=lambda: 0), minimum_characters=5)

    session = pipeline.start()
    try:
        for _ in range(2):
            pipeline._capture_display(DISPLAY, "click")
            pipeline._capture_display(other_display, "click")
        grabber.wgc = Grab(OSError())
        for _ in range(2):
            pipeline._capture_display(DISPLAY, "click")
    finally:
        assert pipeline.stop()

    grabber.wgc = None
    next_session = pipeline.start()
    try:
        for _ in range(2):
            pipeline._capture_display(DISPLAY, "click")
    finally:
        assert pipeline.stop()

    assert next_session != session
    recorded = events(storage)
    assert [detail for kind, detail in recorded if kind == "grab_fallback"] == [
        {"session": session, "display": DISPLAY.identifier, "reason": "wgc_unavailable"},
        {"session": session, "display": other_display.identifier, "reason": "wgc_unavailable"},
        {"session": session, "display": DISPLAY.identifier, "reason": "wgc_failed"},
        {"session": next_session, "display": DISPLAY.identifier, "reason": "wgc_unavailable"},
    ]
    assert sum(kind == "frame_backend" for kind, _ in recorded) == 4
    assert sum(kind == "uia_result" for kind, _ in recorded) == 3


@pytest.mark.parametrize(("interaction", "trigger_kind"), [
    ("click", "click"), ("window_change", "window_change"), ("input", "input_idle"), ("scroll", "scroll_idle"),
])
def test_pipeline_records_interaction_trigger(tmp_path, interaction, trigger_kind):
    storage = Storage(tmp_path)
    scheduler = TriggerScheduler(timing=TriggerTiming(debounce=.001, input_pause=.001, scroll_pause=.001))
    pipeline = CapturePipeline(storage, FallbackGrabber(Grab()), lambda: EDITOR,
                               lambda *_: UIAEvidence("synthetic document"),
                               OCR(), scheduler=scheduler, minimum_characters=5)
    pipeline.start()
    try:
        pipeline.feed(interaction)
        assert wait_until(lambda: storage.get_observation(1)).trigger_kind == trigger_kind
    finally:
        assert pipeline.stop()


@pytest.mark.parametrize("excluded_after_grab", [False, True])
def test_pipeline_excludes_own_foreground_and_resumes(tmp_path, excluded_after_grab):
    storage = Storage(tmp_path)
    desktop = Foreground(12, 300, "shiguang-desktop.exe", "拾光")
    foreground = Mock(side_effect=[EDITOR, desktop] if excluded_after_grab else [desktop])
    grabber = FallbackGrabber(Grab())
    grabber.grab = Mock(wraps=grabber.grab)
    read_uia = Mock(return_value=UIAEvidence(complete=False))
    pipeline = CapturePipeline(storage, grabber, foreground, read_uia, OCR(), excluded_pids=[300, 300])
    assert pipeline.excluded_pids == frozenset({300})
    pipeline._previous = {}
    pipeline._session = "synthetic-session"
    storage.add_session(pipeline._session, 0, "synthetic", 0)
    pipeline._worker = Mock()

    pipeline._capture_display(DISPLAY, "window_change")
    assert grabber.grab.call_count == int(excluded_after_grab)
    read_uia.assert_not_called()
    pipeline._worker.submit.assert_not_called()
    assert storage.get_observation(1) is None
    assert not list(tmp_path.rglob("*.jpg"))

    foreground.side_effect = [EDITOR] * 6
    for _ in range(2):
        pipeline._capture_display(DISPLAY, "click")
    assert storage.get_observation(1).app_name == EDITOR.app_name
    assert storage.get_observation(2) is None
    assert len(list(tmp_path.rglob("*.sgimg"))) == 1
    pipeline._worker.submit.assert_called_once()
    submitted = pipeline._worker.submit.call_args.args
    assert submitted[0] == 1 and isinstance(submitted[1], Image.Image)


@pytest.mark.parametrize("pid", [0, -1, "300", 300.0, True])
def test_pipeline_rejects_invalid_excluded_pid(pid):
    with pytest.raises(ValueError, match="positive integers"):
        CapturePipeline(None, None, None, None, None, excluded_pids=[pid])


def test_pipeline_sqlite_jpeg_fts_foreground_conflict_dedupe_and_drain(tmp_path):
    storage = Storage(tmp_path)
    identities = iter([EDITOR] * 6 + [EDITOR, BROWSER])
    scheduler = TriggerScheduler(timing=TriggerTiming(debounce=.001))
    pipeline = CapturePipeline(storage, FallbackGrabber(Grab(), Grab(OSError())),
                               lambda: next(identities), lambda *_: UIAEvidence("synthetic document"),
                               OCR(), scheduler=scheduler, minimum_characters=5)
    session = pipeline.start()
    try:
        pipeline.feed("click")
        first = wait_until(lambda: storage.get_observation(1))
        assert first.session == session and first.ocr_decision == "skip"
        assert first.status == "skipped" and first.trigger_kind == "click"
        assert storage.search_observations("document").items[0].source == "uia"
        pipeline.feed("window_change")
        wait_until(lambda: storage.get_observation(1).end_ms > first.end_ms)
        pipeline.feed("click")
        second = wait_until(lambda: storage.get_observation(2))
        assert (second.app_name, second.window_title, second.ui_text, second.ocr_decision) == (None, None, None, "run")
    finally:
        assert pipeline.stop()
    assert pipeline.state.state == "stopped"
    second = storage.get_observation(2)
    assert second.status == "done" and second.attempts == 1
    assert json.loads(second.result)["lines"][0]["box"][1] == [3, 1]
    assert storage.search_observations("recognition").items[0].source == "ocr"
    assert storage.check_fts_integrity()
    assert len(list(tmp_path.rglob("*.sgimg"))) == 2
    recorded = events(storage)
    assert ("grab_fallback", {"session": session, "display": DISPLAY.identifier, "reason": "wgc_failed"}) in recorded
    assert any(kind == "foreground_unknown" for kind, _ in recorded)
    assert [kind for kind, _ in recorded][-2:] == ["capture_draining", "capture_stopped"]


def test_ocr_queue_backpressure_timeout_retry_and_recovery(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "synthetic", 0)
    ids = [storage.record_frame(Image.new("RGB", (6, 4)), session="session", display="display", start_ms=index)
           for index in range(4)]
    entered, release, returned = Event(), Event(), Event()
    recorded = []

    class Engine(OCR):
        calls = 0

        def recognize(self, path):
            self.calls += 1
            if self.calls == 1:
                entered.set()
                release.wait(3)
                returned.set()
            if self.calls == 2:
                raise ValueError("synthetic OCR exception")
            return super().recognize(path)

    worker = OCRWorker(storage, Engine(), lambda kind, **detail: recorded.append(kind), capacity=1, timeout=.15)
    worker.thread.start()
    try:
        assert worker.submit(ids[0])
        assert entered.wait(2)
        assert worker.submit(ids[1])
        assert not worker.submit(ids[2])
        wait_until(lambda: storage.get_observation(ids[1]).status == "failed")
        assert storage.get_observation(ids[0]).error == "ocr_timeout"
        assert storage.get_observation(ids[1]).error == "ocr_backend_busy"
        assert storage.get_observation(ids[2]).error == "ocr_queue_full"
        release.set()
        assert returned.wait(2)
        wait_until(lambda: worker.slot.future.done())
        assert worker.submit(ids[3])
    finally:
        release.set()
        worker.close(monotonic() + 3)
    assert storage.get_observation(ids[3]).attempts == 2
    assert storage.get_observation(ids[3]).status == "done"
    assert {"ocr_queue_full", "ocr_timeout", "ocr_attempt_failed"} <= set(recorded)


@pytest.mark.parametrize("fatal_error", [None, "capture_listener_failed", "ocr_worker_error"])
def test_pipeline_recovers_from_full_ocr_queue_and_keeps_fatal_errors(tmp_path, fatal_error):
    storage = Storage(tmp_path)
    grabber = Grab("red")
    entered, release = Event(), Event()

    class PausedOCR(OCR):
        def recognize(self, path):
            entered.set()
            release.wait(10)
            return super().recognize(path)

    pipeline = CapturePipeline(storage, FallbackGrabber(grabber), lambda: None, None, PausedOCR(),
                               ocr_capacity=2, scheduler=TriggerScheduler(clock=lambda: 0))
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        assert entered.wait(2)
        grabber.outcome = "blue"
        pipeline._capture_display(DISPLAY, "click")
        grabber.outcome = "green"
        pipeline._capture_display(DISPLAY, "click")
        assert storage.get_observation(3).error == "ocr_queue_full"
        assert pipeline.state.error == "ocr_queue_full"
        if fatal_error:
            pipeline._event(fatal_error)
            grabber.outcome = "yellow"
            pipeline._capture_display(DISPLAY, "click")
            assert storage.get_observation(4).error == "ocr_queue_full"
            assert pipeline.state.error == fatal_error
        release.set()
        wait_until(lambda: storage.get_observation(2).status == "done")
    finally:
        release.set()
        assert pipeline.stop()
    assert pipeline.state.error == fatal_error


def test_drain_deadline_rejects_late_ocr_result(tmp_path):
    storage = Storage(tmp_path)
    entered, release = Event(), Event()

    class SlowOCR(OCR):
        def recognize(self, path):
            entered.set()
            release.wait(3)
            return super().recognize(path)

    pipeline = CapturePipeline(storage, FallbackGrabber(Grab()), lambda: EDITOR,
                               lambda *_: UIAEvidence(visual=True), SlowOCR(),
                               scheduler=TriggerScheduler(timing=TriggerTiming(debounce=.001)),
                               ocr_timeout=2, drain_timeout=.1)
    pipeline.start()
    try:
        pipeline.feed("click")
        assert entered.wait(2)
        started = monotonic()
        pipeline.stop()
        assert monotonic() - started < 1
        wait_until(lambda: pipeline.state.state == "stopped")
        assert storage.get_observation(1).status == "failed"
        pipeline.feed("click")
        assert pipeline.scheduler.pending == {}
    finally:
        release.set()
        pipeline.stop()
    assert storage.search_observations("recognition").items == []


def test_unknown_static_idle_frame_extends_observation_without_repeating_ocr(tmp_path):
    storage = Storage(tmp_path)
    now = 0
    scheduler = TriggerScheduler(clock=lambda: now, timing=TriggerTiming(idle=1))
    ocr_calls = []

    class CountingOCR(OCR):
        def recognize(self, path):
            ocr_calls.append(path)
            return super().recognize(path)

    pipeline = CapturePipeline(storage, FallbackGrabber(Grab()), lambda: None,
                               lambda *_: pytest.fail("Unknown foreground cannot supply UIA"),
                               CountingOCR(), scheduler=scheduler, clock=lambda: now * 1000)
    pipeline.start()
    try:
        now = 1
        wait_until(lambda: storage.get_observation(1) and storage.get_observation(1).status == "done")
        now = 2
        wait_until(lambda: storage.get_observation(1).end_ms == 2000)
    finally:
        assert pipeline.stop()
    first = storage.get_observation(1)
    assert (first.app_name, first.trigger_kind, first.ocr_decision) == (None, "idle", "run")
    assert storage.get_observation(2) is None
    assert len(ocr_calls) == len(list(tmp_path.rglob("*.sgimg"))) == 1


@pytest.mark.parametrize(("reason", "expected_error"), [
    ("hresult_0x80040201", None),
    ("hresult_0x80004005", "uia_failed"),
])
def test_uia_hresult_reports_only_failures(tmp_path, reason, expected_error):
    storage = Storage(tmp_path)
    pipeline = CapturePipeline(storage, FallbackGrabber(Grab()), lambda: EDITOR,
                               lambda *_: UIAEvidence(complete=False, reason=reason), OCR(),
                               scheduler=TriggerScheduler(clock=lambda: 0))
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        assert pipeline.state.error == expected_error
    finally:
        assert pipeline.stop()
    assert pipeline.state.error is None
    recorded = events(storage)
    assert [detail["reason"] for kind, detail in recorded if kind == "uia_result"] == [reason]
    assert [detail["error"] for kind, detail in recorded if kind == "uia_failed"] == (
        [reason] if expected_error else []
    )


def test_uia_restart_recovers_and_bounds_stuck_calls(tmp_path):
    release = Event()
    calls = []

    def blocked(*args):
        calls.append(1)
        release.wait(10)
        return UIAEvidence("late")

    pipeline = CapturePipeline(Storage(tmp_path), FallbackGrabber(Grab()), lambda: EDITOR,
                               blocked, OCR(), scheduler=TriggerScheduler(clock=lambda: 0),
                               uia_budget=UIABudget(timeout=.1))
    pending = []
    try:
        for attempt in range(5):
            pipeline.start()
            pipeline._capture_display(DISPLAY, "click")
            assert pipeline.state.error == "uia_failed"
            if attempt < 2:
                pending.append(pipeline._uia_slot.future)
            assert pipeline.stop()
            assert pipeline.state.error is None
            if attempt == 0:
                pipeline.uia = Mock(return_value=UIAEvidence("recovered"))
                pipeline.start()
                pipeline._capture_display(DISPLAY, "click")
                pipeline.uia.assert_called_once()
                assert pipeline.state.error is None
                assert pipeline.stop()
                pipeline.uia = blocked
        assert len(calls) == 2
    finally:
        release.set()
        for future in pending:
            future.result(2)
        assert pipeline.stop()
    pipeline.start()
    try:
        pipeline._capture_display(DISPLAY, "click")
        assert len(calls) == 3
        assert pipeline.state.error is None
    finally:
        assert pipeline.stop()


def test_uia_warning_expires_and_clears_on_new_window(tmp_path, monkeypatch):
    now = 100
    foreground = EDITOR
    read = Mock(side_effect=[OSError(), OSError(), UIAEvidence(complete=False, reason="hresult_0x80040201")])
    pipeline = CapturePipeline(Storage(tmp_path), FallbackGrabber(Grab()), lambda: foreground,
                               read, OCR(), scheduler=TriggerScheduler(clock=lambda: 0))
    pipeline.start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(capture_module, "monotonic", lambda: now)
            pipeline._capture_display(DISPLAY, "click")
            assert pipeline.state.error == "uia_failed"
            now += 31
            assert pipeline.state.error is None
            pipeline._capture_display(DISPLAY, "click")
            assert pipeline.state.error == "uia_failed"
            foreground = BROWSER
            pipeline._capture_display(DISPLAY, "window_change")
            assert pipeline.state.error is None
    finally:
        assert pipeline.stop()


def test_uia_timeout_preserves_partial_text_and_recovers_without_duplicate_ocr(tmp_path):
    storage = Storage(tmp_path)
    now = 0

    class TestUIA(WindowsUIA):
        def __call__(self, foreground, budget, *, deadline, publish):
            assert foreground == EDITOR and deadline <= monotonic() + budget.timeout
            if now == 1:
                publish(UIAEvidence("partial", complete=False, reason="call_timeout", nodes=4))
                raise TimeoutError
            if now == 2:
                return UIAEvidence("partial longer", complete=False, reason="deadline", nodes=8)
            return UIAEvidence("complete synthetic document")

    scheduler = TriggerScheduler(clock=lambda: now, timing=TriggerTiming(idle=1))
    pipeline = CapturePipeline(storage, FallbackGrabber(Grab()), lambda: EDITOR, TestUIA(),
                               OCR(), scheduler=scheduler, clock=lambda: now * 1000, minimum_characters=5)
    pipeline.start()
    try:
        now = 1
        wait_until(lambda: storage.get_observation(1) and storage.get_observation(1).status == "done")
        assert storage.get_observation(1).ui_text == "partial"
        assert pipeline.state.error == "uia_failed"
        now = 2
        wait_until(lambda: storage.get_observation(1).end_ms == 2000)
        assert pipeline.state.error is None
        assert storage.get_observation(1).ui_text == "partial longer"
        assert storage.get_observation(2) is None
        now = 3
        wait_until(lambda: storage.get_observation(2))
        assert pipeline.state.error is None
        assert storage.get_observation(2).ocr_decision == "skip"
    finally:
        assert pipeline.stop()
