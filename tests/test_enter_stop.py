"""Unit tests for passive Enter-to-stop recording across platforms."""

import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtWidgets import QApplication

from katip import hotkey as hotkey_module
from katip.app import KatipApp
from katip.application.session import State
from katip.config import ConfigManager
from katip.hotkey import EnterKeyWatcher, HotkeyManager
from katip.platform.target import Target

_ORIGINAL_KDE_ENTER_GRAB = EnterKeyWatcher._run_kde_enter_grab


class _FakeEcodes:
    EV_KEY = 1
    KEY_A = 30
    KEY_ENTER = 28
    KEY_KPENTER = 96
    KEY_SPACE = 57
    KEY_LEFTCTRL = 29
    KEY_RIGHTCTRL = 97
    KEY_LEFTALT = 56
    KEY_RIGHTALT = 100
    KEY_LEFTSHIFT = 42
    KEY_RIGHTSHIFT = 54
    KEY_LEFTMETA = 125
    KEY_RIGHTMETA = 126


class _FakeDevice:
    def __init__(self, path, name, caps, events=None, initial_active=None):
        self.path = path
        self.name = name
        self._caps = caps
        self._batches = list(events or [])
        self._initial_active = list(initial_active or [])
        self.closed = False
        self.grabbed = False

    def capabilities(self):
        return {_FakeEcodes.EV_KEY: self._caps}

    def active_keys(self):
        return list(self._initial_active)

    def grab(self):
        self.grabbed = True
        raise AssertionError("EnterKeyWatcher must never grab keyboards exclusively")

    def read(self):
        if self._batches:
            return self._batches.pop(0)
        return []

    def close(self):
        self.closed = True


def _ev(code, value, ev_type=_FakeEcodes.EV_KEY):
    return SimpleNamespace(type=ev_type, code=code, value=value)


def test_process_evdev_event_plain_enter_and_kpenter():
    mods = {
        _FakeEcodes.KEY_LEFTCTRL, _FakeEcodes.KEY_RIGHTCTRL,
        _FakeEcodes.KEY_LEFTALT, _FakeEcodes.KEY_RIGHTALT,
        _FakeEcodes.KEY_LEFTSHIFT, _FakeEcodes.KEY_RIGHTSHIFT,
        _FakeEcodes.KEY_LEFTMETA, _FakeEcodes.KEY_RIGHTMETA,
    }
    enters = {_FakeEcodes.KEY_ENTER, _FakeEcodes.KEY_KPENTER}
    active = set()

    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_A, 1, active, mods, enters) is False
    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 0, active, mods, enters) is False
    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 2, active, mods, enters) is False
    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 1, active, mods, enters) is True
    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_KPENTER, 1, active, mods, enters) is True


def test_process_evdev_event_ignores_modifier_enter():
    mods = {
        _FakeEcodes.KEY_LEFTCTRL, _FakeEcodes.KEY_LEFTALT,
        _FakeEcodes.KEY_LEFTSHIFT, _FakeEcodes.KEY_LEFTMETA,
    }
    enters = {_FakeEcodes.KEY_ENTER, _FakeEcodes.KEY_KPENTER}
    active = set()

    for mod in (_FakeEcodes.KEY_LEFTSHIFT, _FakeEcodes.KEY_LEFTCTRL, _FakeEcodes.KEY_LEFTALT, _FakeEcodes.KEY_LEFTMETA):
        assert EnterKeyWatcher._process_evdev_event(mod, 1, active, mods, enters) is False
        assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 1, active, mods, enters) is False
        assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 0, active, mods, enters) is False
        assert EnterKeyWatcher._process_evdev_event(mod, 0, active, mods, enters) is False

    # Plain Enter after all modifiers are released must trigger.
    assert EnterKeyWatcher._process_evdev_event(_FakeEcodes.KEY_ENTER, 1, active, mods, enters) is True


def test_linux_enter_watcher_passive_ignores_ydotool_and_fires_once(monkeypatch):
    ydotool = _FakeDevice(
        "/dev/input/event0",
        "ydotoold virtual device",
        [_FakeEcodes.KEY_A, _FakeEcodes.KEY_ENTER],
        events=[[_ev(_FakeEcodes.KEY_ENTER, 1)]],
    )
    mouse = _FakeDevice(
        "/dev/input/event1",
        "USB Optical Mouse",
        [_FakeEcodes.KEY_ENTER],
        events=[[_ev(_FakeEcodes.KEY_ENTER, 1)]],
    )
    keyboard = _FakeDevice(
        "/dev/input/event2",
        "AT Translated Set 2 keyboard",
        [_FakeEcodes.KEY_A, _FakeEcodes.KEY_ENTER, _FakeEcodes.KEY_KPENTER],
        # Simulate Ctrl still held from hotkey start, Enter while Ctrl held (ignored),
        # Ctrl released, then two rapid Enter key-downs (only one fires).
        initial_active=[_FakeEcodes.KEY_LEFTCTRL],
        events=[
            [
                _ev(_FakeEcodes.KEY_ENTER, 1),
                _ev(_FakeEcodes.KEY_ENTER, 0),
                _ev(_FakeEcodes.KEY_LEFTCTRL, 0),
                _ev(_FakeEcodes.KEY_ENTER, 1),
                _ev(_FakeEcodes.KEY_ENTER, 1),
            ]
        ],
    )
    devices_by_path = {d.path: d for d in (ydotool, mouse, keyboard)}
    fake_evdev = SimpleNamespace(
        list_devices=lambda: list(devices_by_path.keys()),
        InputDevice=lambda path: devices_by_path[path],
    )

    monkeypatch.setattr(hotkey_module, "HAS_EVDEV", True)
    monkeypatch.setattr(hotkey_module, "evdev", fake_evdev)
    monkeypatch.setattr(hotkey_module, "ecodes", _FakeEcodes)
    monkeypatch.setattr(hotkey_module.select, "select", lambda r, w, x, t: (r, [], []))

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    stop_event = threading.Event()
    watcher._stop_event = stop_event
    watcher._active = True
    watcher._run_linux(stop_event)

    assert fired == ["enter"]
    assert watcher.is_active is False
    assert ydotool.closed is True
    assert mouse.closed is True
    assert keyboard.closed is True
    assert keyboard.grabbed is False


def test_linux_enter_watcher_does_not_fire_stale_callback_after_stop(monkeypatch):
    keyboard = _FakeDevice(
        "/dev/input/event2",
        "USB Keyboard",
        [_FakeEcodes.KEY_A, _FakeEcodes.KEY_ENTER],
        events=[[_ev(_FakeEcodes.KEY_ENTER, 1)]],
    )
    fake_evdev = SimpleNamespace(
        list_devices=lambda: [keyboard.path],
        InputDevice=lambda path: keyboard,
    )

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    stop_event = threading.Event()
    watcher._stop_event = stop_event
    watcher._active = True

    orig_close = keyboard.close

    def close_and_stop():
        # Simulate stop() arriving after Enter was read but before _on_enter runs.
        watcher.stop()
        orig_close()

    keyboard.close = close_and_stop

    monkeypatch.setattr(hotkey_module, "HAS_EVDEV", True)
    monkeypatch.setattr(hotkey_module, "evdev", fake_evdev)
    monkeypatch.setattr(hotkey_module, "ecodes", _FakeEcodes)
    monkeypatch.setattr(hotkey_module.select, "select", lambda r, w, x, t: (r, [], []))

    watcher._run_linux(stop_event)
    assert fired == []
    assert watcher.is_active is False


def test_linux_enter_watcher_stop_closes_devices_without_firing(monkeypatch):
    keyboard = _FakeDevice(
        "/dev/input/event2",
        "USB Keyboard",
        [_FakeEcodes.KEY_A, _FakeEcodes.KEY_ENTER],
        events=[],
    )
    fake_evdev = SimpleNamespace(
        list_devices=lambda: [keyboard.path],
        InputDevice=lambda path: keyboard,
    )
    select_entered = threading.Event()

    def fake_select(r, w, x, timeout):
        select_entered.set()
        time.sleep(0.02)
        return ([], [], [])

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(hotkey_module, "HAS_EVDEV", True)
    monkeypatch.setattr(hotkey_module, "evdev", fake_evdev)
    monkeypatch.setattr(hotkey_module, "ecodes", _FakeEcodes)
    monkeypatch.setattr(hotkey_module.select, "select", fake_select)

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    watcher.start()
    assert select_entered.wait(timeout=1.0)
    assert watcher.is_active is True

    watcher.stop()
    assert watcher.is_active is False
    if watcher._thread is not None:
        watcher._thread.join(timeout=1.0)
    assert keyboard.closed is True
    assert fired == []


def test_pynput_enter_watcher_modifier_and_single_fire(monkeypatch):
    enter_key = SimpleNamespace(name="enter")
    shift_key = SimpleNamespace(name="shift")
    created = {}

    class _FakeListener:
        def __init__(self, on_press, on_release):
            self.on_press = on_press
            self.on_release = on_release
            self.started = False
            self.stopped = False
            created["listener"] = self

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

    fake_pynput = SimpleNamespace(
        Key=SimpleNamespace(enter=enter_key),
        Listener=_FakeListener,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(hotkey_module, "HAS_PYNPUT", True)
    monkeypatch.setattr(hotkey_module, "pynput_keyboard", fake_pynput)

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    watcher.start()
    listener = created["listener"]
    assert listener.started is True

    # Shift+Enter must be ignored.
    assert listener.on_press(shift_key) is None
    assert listener.on_press(enter_key) is None
    assert listener.on_release(enter_key) is None
    assert listener.on_release(shift_key) is None
    assert fired == []

    # Plain Enter triggers once and asks pynput listener to stop (returns False).
    assert listener.on_press(enter_key) is False
    assert fired == ["enter"]
    assert watcher.is_active is False

    # A second Enter does not fire again.
    assert listener.on_press(enter_key) is False
    assert fired == ["enter"]


def test_pynput_enter_watcher_does_not_fire_stale_callback_after_stop(monkeypatch):
    enter_key = SimpleNamespace(name="enter")
    created = {}

    class _FakeListener:
        def __init__(self, on_press, on_release):
            self.on_press = on_press
            self.on_release = on_release
            created["listener"] = self

        def start(self):
            pass

        def stop(self):
            pass

    fake_pynput = SimpleNamespace(
        Key=SimpleNamespace(enter=enter_key),
        Listener=_FakeListener,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(hotkey_module, "HAS_PYNPUT", True)
    monkeypatch.setattr(hotkey_module, "pynput_keyboard", fake_pynput)

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    watcher.start()
    listener = created["listener"]

    # Stop (and even re-arm a new watcher session) before the old listener delivers Enter.
    watcher.stop()
    assert listener.on_press(enter_key) is False
    assert fired == []

    # Simulate stale listener whose stop_event was not yet checked before stop() replaced _stop_event.
    watcher.start()
    new_listener = created["listener"]
    watcher._stop_event = threading.Event()  # simulate newer session owning the watcher
    assert new_listener.on_press(enter_key) is False
    assert fired == []


def test_hotkey_manager_enter_trigger_and_macos_arming(monkeypatch):
    triggers = []
    mgr = HotkeyManager(on_trigger=lambda kind, source: triggers.append((kind, source)))
    mgr._trigger_enter_stop()
    assert triggers == [("stop", "enter")]

    monkeypatch.setattr(sys, "platform", "darwin")
    mgr.set_recording_active(True)
    assert mgr._macos_enter_armed is True
    mgr.set_recording_active(False)
    assert mgr._macos_enter_armed is False


def test_katip_app_arms_enter_watcher_only_while_recording(tmp_path, monkeypatch):
    qapp = QApplication.instance() or QApplication([])

    class _FakeRecorder:
        def __init__(self, **kwargs):
            self.device_index = -1
            self.device_name = ""
            self.vad_mode = 2
            self.is_recording = False
            self.is_capturing = False
            self.has_pending_audio = False
            self.last_error = ""

        def start_recording(self):
            self.is_recording = self.is_capturing = True

        def stop_recording(self):
            self.is_recording = self.is_capturing = False
            self.has_pending_audio = True
            return b"RIFF" + b"\0" * 10000

        def discard_audio(self):
            self.has_pending_audio = False

        def terminate(self):
            pass

    armed_calls = []
    captured_on_trigger = {}

    class _FakeHotkeyManager:
        def __init__(self, **kwargs):
            captured_on_trigger["fn"] = kwargs.get("on_trigger")

        def start(self):
            return True

        def stop(self):
            pass

        def set_recording_active(self, active):
            armed_calls.append(active)

    monkeypatch.setattr("katip.app.AudioRecorder", _FakeRecorder)
    monkeypatch.setattr("katip.app.SoundPlayer", Mock)
    monkeypatch.setattr("katip.app.HotkeyManager", _FakeHotkeyManager)
    monkeypatch.setattr("katip.app.TrayIcon", Mock)
    monkeypatch.setattr("katip.app.TextInjector", lambda **kw: Mock(inject_text=Mock(return_value=True), last_error=""))
    monkeypatch.setattr("katip.ui.pill.ensure_overlay_rule", lambda: True)
    monkeypatch.setattr("katip.app.QTimer.singleShot", lambda *args: None)
    monkeypatch.setattr("katip.platform.target.capture_target", lambda: Target("fake", "editor"))
    monkeypatch.setattr("katip.platform.target.target_unchanged", lambda _: True)

    config = ConfigManager(tmp_path / "config.json")
    config.set("provider", "groq")
    config.set("sound_effects", False)
    app = KatipApp(qapp, config=config)

    try:
        # Pressing Enter when NOT recording must do nothing.
        app._handle_trigger("stop", "enter")
        assert app.session.state == State.IDLE
        assert armed_calls == []

        # Start recording arms the watcher.
        app.start_recording()
        assert app.session.state == State.RECORDING
        assert armed_calls == [True]

        # Enter trigger stops recording and disarms the watcher with source="enter".
        stop_sources = []
        orig_stop = app.stop_recording_and_process

        def tracked_stop(source="hotkey"):
            stop_sources.append(source)
            return orig_stop(source)

        app.stop_recording_and_process = tracked_stop
        captured_on_trigger["fn"]("stop", "enter")
        qapp.processEvents()

        assert stop_sources == ["enter"]
        assert armed_calls == [True, False]
        assert any(
            entry.get("event") == "stop_requested" and entry.get("source") == "enter"
            for entry in app.diagnostics.snapshot()
        )
    finally:
        app._pool.shutdown(wait=True, cancel_futures=True)
        app.pill.close()
        app.tray.hide()


def test_kde_transient_enter_grab_swallows_and_unregisters(monkeypatch):
    import asyncio
    from dbus_next import Message, MessageType

    class FakeKdeBus:
        def __init__(self):
            self.connected = True
            self.calls = []
            self.handler = None

        def add_message_handler(self, handler):
            self.handler = handler

        async def connect(self):
            return self

        def disconnect(self):
            self.connected = False

        async def call(self, message):
            self.calls.append((message.member, list(message.body)))
            if message.member == "setShortcut":
                # Emit globalShortcutPressed right after registration
                def emit_press():
                    self.handler(Message(
                        message_type=MessageType.SIGNAL,
                        path="/component/katip_recording",
                        interface="org.kde.kglobalaccel.Component",
                        member="globalShortcutPressed",
                        signature="ssx",
                        body=["katip-recording", "stop_enter", 12345],
                    ))
                asyncio.get_running_loop().call_later(0.01, emit_press)
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[[0x01000004, 0x01000005]])
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[True])

    fake_bus = FakeKdeBus()
    monkeypatch.setattr("dbus_next.aio.MessageBus", lambda: fake_bus)

    fired = []
    watcher = EnterKeyWatcher(lambda: fired.append("enter"))
    stop_event = threading.Event()
    watcher._stop_event = stop_event
    watcher._active = True

    handled = _ORIGINAL_KDE_ENTER_GRAB(watcher, stop_event)
    assert handled is True
    assert fired == ["enter"]
    members = [m for m, _ in fake_bus.calls]
    assert "doRegister" in members
    assert "setShortcut" in members
    assert "setInactive" in members
    assert "unregister" in members
    assert not fake_bus.connected


def test_kde_transient_escape_cancels_and_unregisters_both(monkeypatch):
    import asyncio
    from dbus_next import Message, MessageType

    class FakeKdeBus:
        def __init__(self):
            self.connected = True
            self.calls = []
            self.handler = None

        def add_message_handler(self, handler):
            self.handler = handler

        async def connect(self):
            return self

        def disconnect(self):
            self.connected = False

        async def call(self, message):
            self.calls.append((message.member, list(message.body)))
            if message.member == "setShortcut" and message.body[0][1] == "cancel_escape":
                def emit_esc():
                    self.handler(Message(
                        message_type=MessageType.SIGNAL,
                        path="/component/katip_recording",
                        interface="org.kde.kglobalaccel.Component",
                        member="globalShortcutPressed",
                        signature="ssx",
                        body=["katip-recording", "cancel_escape", 67890],
                    ))
                asyncio.get_running_loop().call_later(0.01, emit_esc)
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[[0x01000000]])
            if message.member == "setShortcut":
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[[0x01000004, 0x01000005]])
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[True])

    fake_bus = FakeKdeBus()
    monkeypatch.setattr("dbus_next.aio.MessageBus", lambda: fake_bus)

    fired = []
    watcher = EnterKeyWatcher(
        lambda: fired.append("enter"),
        on_cancel=lambda: fired.append("cancel"),
    )
    stop_event = threading.Event()
    watcher._stop_event = stop_event
    watcher._active = True

    assert _ORIGINAL_KDE_ENTER_GRAB(watcher, stop_event) is True
    assert fired == ["cancel"]
    unreg = [body[1] for m, body in fake_bus.calls if m == "unregister"]
    assert set(unreg) == {"stop_enter", "cancel_escape"}


def test_app_abort_recording_discards_audio_without_stt_or_paste(monkeypatch, tmp_path):
    qapp = QApplication.instance() or QApplication([])
    monkeypatch.setattr("katip.ui.pill.ensure_overlay_rule", lambda: True)
    monkeypatch.setattr("katip.app.QTimer.singleShot", lambda *args: None)
    monkeypatch.setattr("katip.platform.target.capture_target", lambda: Target("fake", "editor"))
    monkeypatch.setattr("katip.platform.target.target_unchanged", lambda _: True)

    config = ConfigManager(tmp_path / "config.json")
    config.set("provider", "groq")
    config.set("sound_effects", False)
    app = KatipApp(qapp, config=config)
    service = Mock()
    app._get_groq_service = lambda **kw: service
    aborted = []

    class FakeRecorder:
        device_index = -1
        device_name = ""
        vad_mode = 2
        last_error = ""
        is_recording = False
        is_capturing = False
        has_pending_audio = False

        def start_recording(self):
            self.is_recording = True
            self.has_pending_audio = True

        def abort_recording(self):
            aborted.append(True)
            self.is_recording = False
            self.has_pending_audio = False

        def terminate(self):
            pass

    app.recorder = FakeRecorder()
    try:
        app.start_recording()
        assert app.session.state == State.RECORDING
        app._handle_trigger("cancel", "escape")
        deadline = time.monotonic() + 2.0
        while app.session.state != State.ERROR and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert aborted == [True]
        assert app.session.state == State.ERROR
        assert app.pending_audio == b""
        assert app.pill.fallback.state == "hidden"
        service.transcribe_and_format.assert_not_called()
        # Next recording can start immediately without any recovery popup
        app.start_recording()
        assert app.session.state == State.RECORDING
    finally:
        app._pool.shutdown(wait=True, cancel_futures=True)
        app.pill.close()
        app.tray.hide()
