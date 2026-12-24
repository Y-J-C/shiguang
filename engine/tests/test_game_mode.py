import ctypes
from ctypes import wintypes
import json
import sqlite3
import sys
from contextlib import closing
from threading import Event, Lock, Thread, get_ident
from time import monotonic, sleep

import pytest
from PIL import Image

from shiguang_engine.capture import game_mode
from shiguang_engine.capture import foreground as foreground_module
from shiguang_engine.capture import pipeline as capture_module
from shiguang_engine.capture.foreground import Foreground
from shiguang_engine.capture.game_mode import GameDetector, is_process_alive
from shiguang_engine.capture.grabber import Display, FallbackGrabber
from shiguang_engine.capture.ocr_worker import AutoOCREngine, OCRWorker, PaddleOCREngine, RapidOCREngine
from shiguang_engine.capture.pipeline import CapturePipeline
from shiguang_engine.capture.triggers import TriggerScheduler
from shiguang_engine.capture.uia import UIAEvidence
from shiguang_engine.storage import Storage


DISPLAY = Display("synthetic-display", (0, 0, 6, 4))
EDITOR = Foreground(10, 100, "editor.exe", "Draft")
GAME = Foreground(
    20, 500, "cs2.exe", "Counter-Strike 2",
    executable_path=r"C:\SteamLibrary\steamapps\common\Counter-Strike Global Offensive\cs2.exe",
)
BROWSER = Foreground(30, 600, "chrome.exe", "Example", executable_path=r"C:\Program Files\Google\Chrome\chrome.exe")


def wait_until(predicate, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = predicate()
        if result:
            return result
        sleep(.01)
    pytest.fail("Timed out waiting for game mode evidence")


def test_foreground_executable_path_is_optional_and_populated(monkeypatch):
    assert Foreground(1, 2, "a.exe", "A") == Foreground(1, 2, "a.exe", "A", None, None)

    class FakeUser:
        def GetForegroundWindow(self):
            return 123

        def GetWindowThreadProcessId(self, _handle, pid):
            pid._obj.value = 42
            return 1

        def GetWindowTextW(self, _handle, title, _size):
            title.value = "Synthetic Game"
            return len(title.value)

        def MonitorFromWindow(self, _handle, _flags):
            return 99

    class FakeKernel:
        def OpenProcess(self, _access, _inherit, _pid):
            return 7

        def CloseHandle(self, _handle):
            return True

        def QueryFullProcessImageNameW(self, _process, _flags, path, _size):
            path.value = r"C:\Games\cs2.exe"
            return True

    libraries = {"user32": FakeUser(), "kernel32": FakeKernel()}
    monkeypatch.setattr(foreground_module, "windows_dll", lambda name, _signatures: libraries[name])
    result = foreground_module.WindowsForeground()()
    assert result == Foreground(123, 42, "cs2.exe", "Synthetic Game", 99, r"C:\Games\cs2.exe")


def test_game_detector_custom_apps_have_highest_priority_and_match_without_exe():
    called = []
    detector = GameDetector(
        enabled=True,
        apps=("CS2",),
        fullscreen_query=lambda: called.append(1) or 3,
    )
    assert detector.detect(GAME) == GAME
    assert called == []

    detector = GameDetector(enabled=True, apps=("cs2.exe",))
    bare = Foreground(1, 501, "CS2", "Counter-Strike 2")
    assert detector.detect(bare) == bare
    assert detector.detect(BROWSER) is None


def test_game_detector_library_paths_known_games_unreal_fullscreen_and_launchers():
    detector = GameDetector(enabled=True, fullscreen_query=lambda: 1)

    library_game = Foreground(
        1, 2, "SomeGame-Win64-Shipping.exe", "Synthetic",
        executable_path=r"D:\Epic Games\SomeGame\Binaries\Win64\SomeGame-Win64-Shipping.exe",
    )
    assert detector.detect(library_game) == library_game
    steam_game = Foreground(
        1, 2, "custom.exe", "Synthetic",
        executable_path=r"D:\SteamLibrary\steamapps\common\Synthetic\custom.exe",
    )
    assert detector.detect(steam_game) == steam_game

    for launcher in ("steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe",
                     "riotclientservices.exe", "riotclientux.exe", "wegame.exe",
                     "battle.net.exe", "eadesktop.exe", "upc.exe", "launcher.exe"):
        foreground = Foreground(
            1, 2, launcher, "Store",
            executable_path=rf"C:\SteamLibrary\steamapps\common\Store\{launcher}",
        )
        assert detector.detect(foreground) is None

    for name in ("VALORANT-Win64-Shipping.EXE", "R5APEX_DX12.EXE", "DeltaForceClient-Win64-Shipping.exe",
                 "League of Legends.exe", "genshinimpact.exe", "b1-win64-shipping.exe"):
        foreground = Foreground(1, 2, name, "Game")
        assert detector.detect(foreground) == foreground

    unreal = Foreground(1, 2, "UnknownTitle-Win64-Test.exe", "Game")
    assert GameDetector(enabled=True, monitor_info=lambda _foreground: True).detect(unreal) == unreal
    assert GameDetector(enabled=True, monitor_info=lambda _foreground: False,
                        fullscreen_query=lambda: 1).detect(unreal) is None


def test_game_detector_native_exclusive_fullscreen_exclusions_and_disable():
    detector = GameDetector(enabled=True, fullscreen_query=lambda: 3)
    unknown_game = Foreground(1, 2, "SyntheticGame.exe", "Synthetic")
    assert detector.detect(unknown_game) == unknown_game
    assert detector.detect(unknown_game, enabled=False) is None
    assert detector.detect(unknown_game, ignored_pids=frozenset({2})) is None

    for excluded in ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "vlc.exe",
                     "potplayermini64.exe", "mpv.exe", "explorer.exe", "dwm.exe",
                     "shiguang-desktop.exe"):
        assert detector.detect(Foreground(1, 2, excluded, "Excluded")) is None

    non_fullscreen = GameDetector(enabled=True, fullscreen_query=lambda: 5)
    assert non_fullscreen.detect(unknown_game) is None


class FakeKernel:
    def __init__(self, *, process=0, exit_code=259, last_error=0, pids=()):
        self.process, self.exit_code, self._last_error = process, exit_code, last_error
        self.pids = list(pids)
        self.closed = []
        self.snapshot_calls = 0

    def OpenProcess(self, *_args):
        return self.process

    def GetExitCodeProcess(self, _handle, pointer):
        ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = self.exit_code
        return True

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True

    def GetLastError(self):
        return self._last_error

    def CreateToolhelp32Snapshot(self, _flags, _pid):
        self.snapshot_calls += 1
        return 77 if self.pids else 0

    def Process32FirstW(self, _snapshot, pointer):
        self._index = 0
        return self._set(pointer)

    def Process32NextW(self, _snapshot, pointer):
        self._index += 1
        return self._set(pointer)

    def _set(self, pointer):
        if self._index >= len(self.pids):
            return False
        ctypes.cast(pointer, ctypes.POINTER(_PROCESS_ENTRY)).contents.th32ProcessID = self.pids[self._index]
        return True


class _PROCESS_ENTRY_HEAD(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD)]


# A wide enough prefix so FakeKernel can write th32ProcessID without copying the full layout.
class _PROCESS_ENTRY(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def test_is_process_alive_open_process_and_access_denied_snapshot_fallback(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows process API test")

    kernel = FakeKernel(process=55, exit_code=259)
    monkeypatch.setattr(game_mode, "windows_dll", lambda *_args: kernel)
    assert is_process_alive(1234) is True
    assert kernel.closed == [55]

    kernel = FakeKernel(process=55, exit_code=0)
    monkeypatch.setattr(game_mode, "windows_dll", lambda *_args: kernel)
    assert is_process_alive(1234) is False

    kernel = FakeKernel(process=0, last_error=5, pids=[100, 1234])
    monkeypatch.setattr(game_mode, "windows_dll", lambda *_args: kernel)
    assert is_process_alive(1234) is True
    assert kernel.snapshot_calls == 1 and kernel.closed == [77]

    kernel = FakeKernel(process=0, last_error=5, pids=[100])
    monkeypatch.setattr(game_mode, "windows_dll", lambda *_args: kernel)
    assert is_process_alive(1234) is False

    kernel = FakeKernel(process=0, last_error=87)
    monkeypatch.setattr(game_mode, "windows_dll", lambda *_args: kernel)
    assert is_process_alive(1234) is False
    assert kernel.snapshot_calls == 0

    assert is_process_alive(0) is False
    assert is_process_alive(True) is False


def test_ocr_engines_release_models_and_reload(tmp_path, monkeypatch):
    storage = Storage(tmp_path / "data")
    engine = RapidOCREngine("cpu")
    engine.model = object()
    engine.backend = engine.provider = "synthetic"
    engine.fallback_reason = "synthetic"
    released = []
    monkeypatch.setattr("shiguang_engine.capture.ocr_worker.gc.collect", lambda: released.append(1))
    engine.release()
    assert engine.model is None and engine.backend is None and engine.provider is None
    assert released == [1]

    auto = AutoOCREngine("cpu")
    inner = PaddleOCREngine("cpu")
    inner.model = object()
    auto.engine = inner
    auto.release()
    assert inner.model is None


class HibernatingOCR:
    def __init__(self):
        self.entered = Event()
        self.gate = Event()
        self.release_called = Event()
        self.release_threads = []
        self.calls = []

    def recognize(self, path):
        self.calls.append(path)
        if len(self.calls) == 1:
            self.entered.set()
            assert self.gate.wait(3)
        return {"text": "synthetic", "lines": []}

    def release(self):
        self.release_threads.append(get_ident())
        self.release_called.set()


def test_ocr_worker_hibernate_skips_queued_keeps_inflight_and_releases_on_worker_thread(tmp_path):
    storage = Storage(tmp_path)
    storage.add_session("session", 0, "synthetic", 0)
    ids = [storage.record_frame(Image.new("RGB", (6, 4)), session="session", display="display", start_ms=index)
           for index in range(4)]
    engine = HibernatingOCR()
    worker = OCRWorker(storage, engine, lambda *_args, **_kwargs: None, capacity=4, timeout=2)
    worker.thread.start()
    try:
        assert worker.submit(ids[0])
        assert engine.entered.wait(2)
        assert worker.submit(ids[1])
        assert worker.submit(ids[2])
        worker.hibernate()
        wait_until(lambda: storage.get_observation(ids[1]).status == "skipped")
        wait_until(lambda: storage.get_observation(ids[2]).status == "skipped")
        assert storage.get_observation(ids[0]).status == "running"
        engine.gate.set()
        wait_until(lambda: storage.get_observation(ids[0]).status == "done")
        assert engine.release_called.wait(2)
        assert engine.release_threads == [worker.thread.ident]

        worker.resume()
        assert worker.submit(ids[3])
        wait_until(lambda: storage.get_observation(ids[3]).status == "done")
        assert len(engine.calls) == 2
    finally:
        engine.gate.set()
        worker.close(monotonic() + 3)


class ManualScheduler:
    mode = "manual"

    def __init__(self):
        self.ready = False
        self.pending = {}
        self.resets = 0

    def reset(self):
        self.pending = {}
        self.resets += 1

    def feed(self, interaction):
        pass

    def due(self):
        if not self.ready:
            return ()
        self.ready = False
        return ("click",)


class Grab:
    def __init__(self):
        self.display_calls = 0
        self.grab_calls = 0

    def displays(self):
        self.display_calls += 1
        return [DISPLAY]

    def grab(self, display):
        self.grab_calls += 1
        return Image.new("RGB", (6, 4), "blue")


class Interactions:
    def __init__(self):
        self.calls = []

    def set_raw_input_suspended(self, suspended):
        self.calls.append(bool(suspended))
        return True


class Detector:
    def __init__(self):
        self.active = None
        self.detect_calls = []

    def detect(self, foreground, *, enabled=True, apps=(), ignored_pids=frozenset()):
        self.detect_calls.append((foreground, enabled, tuple(apps), frozenset(ignored_pids)))
        if not enabled or foreground is None or foreground.pid in ignored_pids:
            return None
        if self.active is not None and self.active.pid == foreground.pid:
            return foreground
        return None


class SimpleOCR:
    def __init__(self):
        self.calls = 0

    def recognize(self, path):
        self.calls += 1
        return {"text": "synthetic", "lines": []}


def events(storage):
    with closing(sqlite3.connect(storage.path)) as connection:
        return [(kind, json.loads(detail)) for kind, detail in connection.execute(
            "SELECT kind, detail FROM events ORDER BY id"
        )]


def make_pipeline(tmp_path, *, foreground, detector, alive_until):
    storage = Storage(tmp_path)
    grabber = Grab()
    interactions = Interactions()
    scheduler = ManualScheduler()
    pipeline = CapturePipeline(
        storage, FallbackGrabber(grabber), lambda: foreground[0], lambda *_: UIAEvidence(complete=False),
        SimpleOCR(), scheduler=scheduler, interactions=interactions,
        game_detector=detector, process_alive=lambda pid: pid in alive_until,
        game_check_interval=.05, game_mode_enabled=True,
    )
    return pipeline, storage, grabber, interactions, scheduler


def test_pipeline_game_pause_survives_alt_tab_and_resumes_after_game_exit(tmp_path):
    detector = Detector()
    detector.active = GAME
    foreground = [GAME]
    alive = {GAME.pid}
    pipeline, storage, grabber, interactions, scheduler = make_pipeline(
        tmp_path, foreground=foreground, detector=detector, alive_until=alive,
    )
    pipeline.start()
    try:
        wait_until(lambda: pipeline.state.paused)
        assert pipeline.state.pause_reason == "game"
        assert pipeline.state.paused_app == "cs2.exe"
        wait_until(lambda: interactions.calls == [True])
        assert grabber.display_calls == 0 and grabber.grab_calls == 0
        assert pipeline.ocr.calls == 0
        wait_until(lambda: any(
            kind == "capture_paused" and detail["reason"] == "game"
            for kind, detail in events(storage)
        ))

        # Alt+Tab to a browser while the game process remains alive: stay hibernated.
        foreground[0] = BROWSER
        scheduler.ready = True
        pipeline.feed("click")
        sleep(.12)
        assert pipeline.state.paused is True
        assert grabber.display_calls == 0 and grabber.grab_calls == 0
        assert pipeline.ocr.calls == 0

        # Only after the game process exits does capture resume.
        alive.clear()
        wait_until(lambda: not pipeline.state.paused)
        wait_until(lambda: interactions.calls == [True, False])
        wait_until(lambda: [kind for kind, _ in events(storage)
                            if kind in {"capture_paused", "capture_resumed"}] == [
            "capture_paused", "capture_resumed",
        ])
        scheduler.ready = True
        pipeline.feed("click")
        wait_until(lambda: grabber.grab_calls >= 1)
    finally:
        assert pipeline.stop()


def test_pipeline_resume_during_game_pause_ignores_pid_until_it_exits(tmp_path):
    detector = Detector()
    detector.active = GAME
    foreground = [GAME]
    alive = {GAME.pid}
    pipeline, _storage, grabber, interactions, _scheduler = make_pipeline(
        tmp_path, foreground=foreground, detector=detector, alive_until=alive,
    )
    pipeline.start()
    try:
        wait_until(lambda: pipeline.state.paused)
        state = pipeline.resume()
        assert state.paused is False
        wait_until(lambda: interactions.calls == [True, False])
        sleep(.12)
        assert pipeline.state.paused is False
        assert grabber.grab_calls == 0
        assert any(pid == GAME.pid for _fg, _enabled, _apps, pids in detector.detect_calls
                   for pid in pids)
    finally:
        assert pipeline.stop()


def test_pipeline_manual_pause_duration_disable_game_mode_and_stop_cleanup(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(capture_module, "monotonic", lambda: now)
    detector = Detector()
    detector.active = GAME
    foreground = [GAME]
    alive = {GAME.pid}
    pipeline, _storage, grabber, interactions, scheduler = make_pipeline(
        tmp_path, foreground=foreground, detector=detector, alive_until=alive,
    )
    pipeline.start()
    try:
        pipeline.pause(1)
        assert pipeline.state.paused and pipeline.state.pause_reason == "manual"
        wait_until(lambda: interactions.calls == [True])
        scheduler.ready = True
        pipeline.feed("click")
        sleep(.08)
        assert grabber.grab_calls == 0
        detector.active = None
        foreground[0] = EDITOR
        now += 61
        wait_until(lambda: not pipeline.state.paused)
        wait_until(lambda: interactions.calls == [True, False])

        # Turning game mode off immediately lifts a game pause.
        monkeypatch.setattr(capture_module, "monotonic", lambda: 1000.0)
        detector.active = GAME
        foreground[0] = GAME
        alive.add(GAME.pid)
        pipeline._last_game_check = 0
        wait_until(lambda: pipeline.state.paused and pipeline.state.pause_reason == "game")
        pipeline.set_game_mode(False)
        wait_until(lambda: not pipeline.state.paused)
        wait_until(lambda: interactions.calls[-1] is False)

        # Stopping while paused clears pause state and restores raw input.
        pipeline.set_game_mode(True)
        pipeline.pause(None)
        assert pipeline.state.paused
        assert pipeline.stop()
        assert pipeline.state.state == "stopped"
        assert pipeline.state.paused is False
        assert interactions.calls[-1] is False
    finally:
        pipeline.stop()


def test_pipeline_set_game_mode_hot_updates_apps(tmp_path):
    detector = Detector()
    foreground = [EDITOR]
    pipeline, _storage, _grabber, _interactions, _scheduler = make_pipeline(
        tmp_path, foreground=foreground, detector=detector, alive_until=set(),
    )
    pipeline.start()
    try:
        pipeline.set_game_mode(True, ("MyGame.exe",))
        wait_until(lambda: any(apps == ("MyGame.exe",) for *_rest, apps, _pids in detector.detect_calls))
        assert pipeline.game_mode() == {
            "enabled": True, "apps": ["MyGame.exe"], "paused": False,
            "pause_reason": None, "paused_app": None,
        }
    finally:
        assert pipeline.stop()


def test_windows_interactions_suspend_and_resume_raw_input(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows Raw Input test")
    from shiguang_engine.capture import triggers

    registered = []
    ready = Event()
    load_dll = triggers.windows_dll

    def monitored_dll(name, signatures):
        library = load_dll(name, signatures)
        if name == "user32":
            original = library.RegisterRawInputDevices

            def register(devices, count, size):
                result = original(devices, count, size)
                flags = int(devices[0].flags)
                if flags in (triggers._RIDEV_REMOVE, triggers._RIDEV_INPUTSINK):
                    registered.append(flags)
                    ready.set()
                return result

            library.RegisterRawInputDevices = register
        return library

    monkeypatch.setattr(triggers, "windows_dll", monitored_dll)
    interactions = triggers.WindowsInteractions()
    stop = Event()
    errors = []

    def listen():
        try:
            interactions.run(stop, lambda _interaction: None)
        except Exception as error:
            errors.append(error)

    listener = Thread(target=listen, daemon=True)
    listener.start()
    try:
        assert ready.wait(3), errors
        wait_until(lambda: registered and registered[-1] == triggers._RIDEV_INPUTSINK)
        assert interactions.set_raw_input_suspended(True)
        wait_until(lambda: registered[-1] == triggers._RIDEV_REMOVE)
        assert interactions.set_raw_input_suspended(False)
        wait_until(lambda: registered[-1] == triggers._RIDEV_INPUTSINK)
        assert registered == [
            triggers._RIDEV_INPUTSINK,
            triggers._RIDEV_REMOVE,
            triggers._RIDEV_INPUTSINK,
        ]
    finally:
        stop.set()
        listener.join(3)
    assert not listener.is_alive()
    assert not errors
