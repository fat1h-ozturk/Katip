"""
Cross-Platform Global Hotkey Listener and IPC Server for Linux, Windows, and macOS.
Listens to global shortcuts (evdev on Linux / pynput on Windows / Quartz on macOS)
and provides an IPC trigger so CLI commands, scripts, or OS shortcuts can toggle recording.
"""

import os
import select
import socket
import stat
import sys
import threading
import time
from typing import Callable, List, Optional, Set
from .runtime import app_id, ipc_port

SOCKET_PATH = os.path.join(os.path.expanduser("~"), f".{app_id()}.sock")
TCP_PORT = ipc_port()

# macOS virtual key codes (US hardware positions). Reading these directly from
# CGEvents avoids pynput's Carbon keyboard-layout lookup, which can abort on
# recent macOS versions when it runs on the listener thread.
_MACOS_KEY_CODES = {
    "A": 0x00, "S": 0x01, "D": 0x02, "F": 0x03, "H": 0x04,
    "G": 0x05, "Z": 0x06, "X": 0x07, "C": 0x08, "V": 0x09,
    "B": 0x0B, "Q": 0x0C, "W": 0x0D, "E": 0x0E, "R": 0x0F,
    "Y": 0x10, "T": 0x11, "1": 0x12, "2": 0x13, "3": 0x14,
    "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18, "9": 0x19,
    "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E,
    "O": 0x1F, "U": 0x20, "[": 0x21, "I": 0x22, "P": 0x23,
    "L": 0x25, "J": 0x26, "'": 0x27, "K": 0x28, ";": 0x29,
    "\\": 0x2A, ",": 0x2B, "/": 0x2C, "N": 0x2D, "M": 0x2E,
    ".": 0x2F, "`": 0x32,
    "RETURN": 0x24, "ENTER": 0x4C, "TAB": 0x30, "SPACE": 0x31,
    "BACKSPACE": 0x33, "ESC": 0x35, "ESCAPE": 0x35,
    "CAPSLOCK": 0x39, "HOME": 0x73, "END": 0x77,
    "PAGEUP": 0x74, "PAGEDOWN": 0x79, "INSERT": 0x72,
    "PAUSE": 0x71, "SCROLLLOCK": 0x6B, "PRINTSCREEN": 0x69,
    "DELETE": 0x75, "UP": 0x7E, "DOWN": 0x7D,
    "LEFT": 0x7B, "RIGHT": 0x7C,
    # Turkish Q keyboard layout keys.
    "Ğ": 0x21, "Ü": 0x1E, "Ş": 0x29, "İ": 0x27,
    "Ö": 0x2B, "Ç": 0x2F,
    "!": 0x12, "@": 0x13, "#": 0x14, "$": 0x15, "%": 0x17,
    "^": 0x16, "&": 0x1A, "*": 0x1C, "(": 0x19, ")": 0x1D,
    "+": 0x18, "_": 0x1B, "{": 0x21, "}": 0x1E, ":": 0x29,
    '"': 0x27, "|": 0x2A, "<": 0x2B, ">": 0x2F, "?": 0x2C,
    "~": 0x32,
}
_MACOS_KEY_CODES.update({
    f"F{i}": code for i, code in enumerate(
        (0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D,
         0x67, 0x6F, 0x69, 0x6B, 0x71, 0x6A, 0x40, 0x4F, 0x50, 0x5A),
        start=1,
    )
})

_MACOS_MODIFIER_ALIASES = {
    "CTRL": "ctrl", "CONTROL": "ctrl",
    "ALT": "alt", "OPTION": "alt",
    "SHIFT": "shift",
    "CMD": "cmd", "COMMAND": "cmd", "SUPER": "cmd",
    "WIN": "cmd", "META": "cmd",
}

# CGEventFlags on the affected macOS/Qt combination can report the wrong
# modifier bit even though the modifier key event itself has the correct
# virtual key code. Track modifier key transitions directly so configured
# Command and Control shortcuts match the actual key events.
_MACOS_MODIFIER_KEY_CODES = {
    0x37: ("cmd", "cmd-left"), 0x36: ("cmd", "cmd-right"),
    0x3B: ("ctrl", "ctrl-left"), 0x3E: ("ctrl", "ctrl-right"),
    0x3A: ("alt", "alt-left"), 0x3D: ("alt", "alt-right"),
    0x38: ("shift", "shift-left"), 0x3C: ("shift", "shift-right"),
}

_MACOS_ENTER_KEY_CODES = frozenset({0x24, 0x4C})  # RETURN, keypad ENTER

_PYNPUT_MODIFIER_NAMES = frozenset({
    "ctrl", "ctrl_l", "ctrl_r",
    "alt", "alt_l", "alt_r", "alt_gr",
    "shift", "shift_l", "shift_r",
    "cmd", "cmd_l", "cmd_r",
})

# Safe optional imports
HAS_EVDEV = False
try:
    import evdev
    from evdev import ecodes
    HAS_EVDEV = True
except ImportError:
    evdev = None
    ecodes = None

HAS_PYNPUT = False
try:
    from pynput import keyboard as pynput_keyboard
    HAS_PYNPUT = True
except ImportError:
    pynput_keyboard = None


def _evdev_modifier_codes() -> Set[int]:
    if not HAS_EVDEV or ecodes is None:
        return set()
    return {
        ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL,
        ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT,
        ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT,
        ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA,
    }


def _evdev_enter_codes() -> Set[int]:
    if not HAS_EVDEV or ecodes is None:
        return set()
    return {ecodes.KEY_ENTER, ecodes.KEY_KPENTER}


def _evdev_escape_codes() -> Set[int]:
    if not HAS_EVDEV or ecodes is None:
        return set()
    code = getattr(ecodes, "KEY_ESC", None)
    return {code} if code is not None else set()


class EnterKeyWatcher:
    """Watches plain Enter (stop & process) and Esc (cancel & discard) only while recording."""

    _KDE_ENTER_ACTION = ["katip-recording", "stop_enter", "Kâtip", "Kaydı Enter ile bitir"]
    _KDE_ESCAPE_ACTION = ["katip-recording", "cancel_escape", "Kâtip", "Kaydı Esc ile iptal et"]

    def __init__(
        self,
        on_enter: Callable[[], None],
        on_cancel: Optional[Callable[[], None]] = None,
    ):
        self._on_enter = on_enter
        self._on_cancel = on_cancel
        self._lock = threading.Lock()
        self._stop_event: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._pynput_listener = None
        self._active = False

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def start(self) -> None:
        with self._lock:
            if self._active:
                return
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._active = True

            if sys.platform.startswith("linux"):
                if not HAS_EVDEV and not self._is_kde_session():
                    self._active = False
                    self._stop_event = None
                    return
                thread = threading.Thread(
                    target=self._run_linux_dispatch,
                    args=(stop_event,),
                    name="katip-enter-watcher",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
            elif sys.platform != "darwin" and HAS_PYNPUT:
                self._start_pynput(stop_event)

    @staticmethod
    def _is_kde_session() -> bool:
        desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
        return sys.platform.startswith("linux") and "KDE" in desktops and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))

    def _fire_if_current(self, stop_event: threading.Event, kind: str = "enter") -> None:
        should_fire = False
        with self._lock:
            if not stop_event.is_set() and self._stop_event is stop_event:
                self._active = False
                self._stop_event = None
                stop_event.set()
                should_fire = True
        if should_fire:
            cb = self._on_cancel if kind == "cancel" else self._on_enter
            if cb is None:
                return
            try:
                cb()
            except Exception as error:
                print(f"[Hotkey] Recording key ({kind}) callback error: {error}")

    def _run_linux_dispatch(self, stop_event: threading.Event) -> None:
        if self._is_kde_session():
            try:
                if self._run_kde_enter_grab(stop_event):
                    return
            except Exception as error:
                print(f"[Hotkey] KDE transient Enter/Esc grab unavailable, falling back to evdev: {error}")
        self._run_linux(stop_event)

    def _run_kde_enter_grab(self, stop_event: threading.Event) -> bool:
        """Temporarily swallow plain Return/Enter and Esc via KDE KGlobalAccel while recording.

        Uses a dedicated D-Bus connection with SetPresent|NoAutoloading (flags=6) so
        KWin intercepts Enter/Esc before the focused app sees them, never persists to
        kglobalshortcutsrc, and automatically deactivates on stop or process exit.
        """
        import asyncio
        from dbus_next import Message, MessageType
        from dbus_next.aio import MessageBus

        enter_action = list(self._KDE_ENTER_ACTION)
        esc_action = list(self._KDE_ESCAPE_ACTION)
        # Qt::Key_Return = 0x01000004, Qt::Key_Enter (keypad) = 0x01000005, Qt::Key_Escape = 0x01000000
        enter_keys = [0x01000004, 0x01000005]
        esc_keys = [0x01000000]
        triggered_kind: Optional[str] = None

        async def _session() -> bool:
            nonlocal triggered_kind
            bus = await asyncio.wait_for(MessageBus().connect(), timeout=1.5)
            registered_actions = []
            hit = asyncio.Event()

            def _on_msg(message):
                nonlocal triggered_kind
                if (
                    message.interface == "org.kde.kglobalaccel.Component"
                    and message.member == "globalShortcutPressed"
                    and len(message.body) >= 2
                    and message.body[0] == enter_action[0]
                ):
                    if message.body[1] == enter_action[1]:
                        triggered_kind = "enter"
                        hit.set()
                    elif self._on_cancel is not None and message.body[1] == esc_action[1]:
                        triggered_kind = "cancel"
                        hit.set()

            bus.add_message_handler(_on_msg)
            try:
                await asyncio.wait_for(
                    bus.call(Message(
                        destination="org.freedesktop.DBus",
                        path="/org/freedesktop/DBus",
                        interface="org.freedesktop.DBus",
                        member="AddMatch",
                        signature="s",
                        body=["type='signal',sender='org.kde.kglobalaccel',interface='org.kde.kglobalaccel.Component',member='globalShortcutPressed'"],
                    )),
                    timeout=1.5,
                )
                r1 = await asyncio.wait_for(
                    bus.call(Message(
                        destination="org.kde.kglobalaccel",
                        path="/kglobalaccel",
                        interface="org.kde.KGlobalAccel",
                        member="doRegister",
                        signature="as",
                        body=[enter_action],
                    )),
                    timeout=1.5,
                )
                if r1.message_type == MessageType.ERROR:
                    return False
                registered_actions.append(enter_action)
                r2 = await asyncio.wait_for(
                    bus.call(Message(
                        destination="org.kde.kglobalaccel",
                        path="/kglobalaccel",
                        interface="org.kde.KGlobalAccel",
                        member="setShortcut",
                        signature="asaiu",
                        body=[enter_action, enter_keys, 6],
                    )),
                    timeout=1.5,
                )
                if r2.message_type == MessageType.ERROR or not r2.body or not r2.body[0]:
                    return False

                if self._on_cancel is not None:
                    r3 = await asyncio.wait_for(
                        bus.call(Message(
                            destination="org.kde.kglobalaccel",
                            path="/kglobalaccel",
                            interface="org.kde.KGlobalAccel",
                            member="doRegister",
                            signature="as",
                            body=[esc_action],
                        )),
                        timeout=1.5,
                    )
                    if r3.message_type != MessageType.ERROR:
                        registered_actions.append(esc_action)
                        await asyncio.wait_for(
                            bus.call(Message(
                                destination="org.kde.kglobalaccel",
                                path="/kglobalaccel",
                                interface="org.kde.KGlobalAccel",
                                member="setShortcut",
                                signature="asaiu",
                                body=[esc_action, esc_keys, 6],
                            )),
                            timeout=1.5,
                        )

                while not stop_event.is_set() and bus.connected and not hit.is_set():
                    try:
                        await asyncio.wait_for(hit.wait(), timeout=0.03)
                    except asyncio.TimeoutError:
                        pass
                return True
            finally:
                if registered_actions and bus.connected:
                    for action in registered_actions:
                        try:
                            await asyncio.wait_for(
                                bus.call(Message(
                                    destination="org.kde.kglobalaccel",
                                    path="/kglobalaccel",
                                    interface="org.kde.KGlobalAccel",
                                    member="setInactive",
                                    signature="as",
                                    body=[action],
                                )),
                                timeout=1.0,
                            )
                            await asyncio.wait_for(
                                bus.call(Message(
                                    destination="org.kde.kglobalaccel",
                                    path="/kglobalaccel",
                                    interface="org.kde.KGlobalAccel",
                                    member="unregister",
                                    signature="ss",
                                    body=[action[0], action[1]],
                                )),
                                timeout=1.0,
                            )
                        except Exception:
                            pass
                try:
                    bus.disconnect()
                except Exception:
                    pass

        handled = asyncio.run(_session())
        if triggered_kind is not None:
            self._fire_if_current(stop_event, kind=triggered_kind)
        return handled

    def stop(self) -> None:
        with self._lock:
            self._active = False
            stop_event = self._stop_event
            self._stop_event = None
            listener = self._pynput_listener
            self._pynput_listener = None
            if stop_event is not None:
                stop_event.set()
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=0.5)

    @classmethod
    def cleanup_stale_kde_grab(cls) -> None:
        """Best-effort release of any leftover transient Enter grab from a crashed run."""
        if not cls._is_kde_session():
            return
        try:
            import asyncio
            from dbus_next import Message
            from dbus_next.aio import MessageBus

            actions = (list(cls._KDE_ENTER_ACTION), list(cls._KDE_ESCAPE_ACTION))

            async def _clean():
                bus = await asyncio.wait_for(MessageBus().connect(), timeout=1.0)
                try:
                    for action in actions:
                        await asyncio.wait_for(
                            bus.call(Message(
                                destination="org.kde.kglobalaccel",
                                path="/kglobalaccel",
                                interface="org.kde.KGlobalAccel",
                                member="setInactive",
                                signature="as",
                                body=[action],
                            )),
                            timeout=1.0,
                        )
                        await asyncio.wait_for(
                            bus.call(Message(
                                destination="org.kde.kglobalaccel",
                                path="/kglobalaccel",
                                interface="org.kde.KGlobalAccel",
                                member="unregister",
                                signature="ss",
                                body=[action[0], action[1]],
                            )),
                            timeout=1.0,
                        )
                finally:
                    try:
                        bus.disconnect()
                    except Exception:
                        pass

            asyncio.run(_clean())
        except Exception:
            pass

    @staticmethod
    def _open_linux_keyboards() -> dict:
        keyboards = {}
        if not HAS_EVDEV or evdev is None or ecodes is None:
            return keyboards
        try:
            paths = list(evdev.list_devices())
        except Exception:
            return keyboards
        for path in paths:
            device = None
            try:
                device = evdev.InputDevice(path)
                caps = device.capabilities().get(ecodes.EV_KEY, [])
                if "ydotool" in device.name.lower() or ecodes.KEY_A not in caps:
                    device.close()
                    continue
                keyboards[path] = device
            except Exception:
                if device is not None:
                    try:
                        device.close()
                    except Exception:
                        pass
        return keyboards

    @staticmethod
    def _process_evdev_event(
        code: int,
        value: int,
        active_modifiers: Set[int],
        modifier_codes: Set[int],
        enter_codes: Set[int],
    ) -> bool:
        """Processes one EV_KEY event; returns True on plain Enter key-down."""
        if code in modifier_codes:
            if value in (1, 2):
                active_modifiers.add(code)
            elif value == 0:
                active_modifiers.discard(code)
            return False
        if code in enter_codes and value == 1:
            return not active_modifiers
        return False

    def _run_linux(self, stop_event: threading.Event) -> None:
        if not HAS_EVDEV or evdev is None or ecodes is None:
            return
        modifier_codes = _evdev_modifier_codes()
        enter_codes = _evdev_enter_codes()
        escape_codes = _evdev_escape_codes() if self._on_cancel is not None else set()
        keyboards = self._open_linux_keyboards()
        if not keyboards:
            return

        active_modifiers: Set[int] = set()
        for device in keyboards.values():
            try:
                active_modifiers.update(set(device.active_keys()) & modifier_codes)
            except Exception:
                pass

        triggered_kind: Optional[str] = None
        try:
            while not stop_event.is_set() and keyboards and triggered_kind is None:
                try:
                    readable, _, _ = select.select(list(keyboards.values()), [], [], 0.1)
                except (OSError, ValueError):
                    break
                for device in readable:
                    if stop_event.is_set() or triggered_kind is not None:
                        break
                    try:
                        for event in device.read():
                            if event.type != ecodes.EV_KEY:
                                continue
                            if self._process_evdev_event(
                                event.code,
                                event.value,
                                active_modifiers,
                                modifier_codes,
                                enter_codes,
                            ):
                                triggered_kind = "enter"
                                break
                            if (
                                escape_codes
                                and event.code in escape_codes
                                and event.value == 1
                                and not active_modifiers
                            ):
                                triggered_kind = "cancel"
                                break
                    except OSError:
                        try:
                            device.close()
                        except Exception:
                            pass
                        keyboards = {p: d for p, d in keyboards.items() if d is not device}
                        active_modifiers.clear()
        finally:
            for device in keyboards.values():
                try:
                    device.close()
                except Exception:
                    pass

        if triggered_kind is not None:
            self._fire_if_current(stop_event, kind=triggered_kind)

    def _start_pynput(self, stop_event: threading.Event) -> None:
        if not HAS_PYNPUT or pynput_keyboard is None:
            return
        active_modifiers: Set[str] = set()
        triggered_kind: Optional[str] = None
        local_lock = threading.Lock()

        def on_press(key):
            nonlocal triggered_kind
            if stop_event.is_set():
                return False
            name = getattr(key, "name", None)
            with local_lock:
                if name in _PYNPUT_MODIFIER_NAMES:
                    active_modifiers.add(name)
                    return None
                is_enter = (
                    key == pynput_keyboard.Key.enter
                    or name == "enter"
                )
                is_esc = (
                    self._on_cancel is not None
                    and (key == getattr(pynput_keyboard.Key, "esc", None) or name == "esc")
                )
                if not active_modifiers and triggered_kind is None:
                    if is_enter:
                        triggered_kind = "enter"
                    elif is_esc:
                        triggered_kind = "cancel"
                    else:
                        return None
                else:
                    return None
            should_fire = False
            with self._lock:
                if not stop_event.is_set() and self._stop_event is stop_event:
                    self._active = False
                    self._stop_event = None
                    self._pynput_listener = None
                    stop_event.set()
                    should_fire = True
            if should_fire:
                cb = self._on_cancel if triggered_kind == "cancel" else self._on_enter
                if cb is not None:
                    try:
                        cb()
                    except Exception as error:
                        print(f"[Hotkey] Recording key ({triggered_kind}) callback error: {error}")
            return False

        def on_release(key):
            if stop_event.is_set():
                return False
            name = getattr(key, "name", None)
            if name in _PYNPUT_MODIFIER_NAMES:
                with local_lock:
                    active_modifiers.discard(name)
            return None

        try:
            listener = pynput_keyboard.Listener(on_press=on_press, on_release=on_release)
            self._pynput_listener = listener
            listener.start()
        except Exception as error:
            print(f"[Hotkey] Failed to start pynput Enter watcher: {error}")
            self._active = False
            self._stop_event = None


class HotkeyManager:
    """Manages system-wide hotkeys and IPC socket trigger across OS platforms."""

    def __init__(
        self,
        hotkey_str: str = "Ctrl+Alt+Space",
        trigger_mode: str = "toggle",
        on_toggle: Optional[Callable[[], None]] = None,
        on_press: Optional[Callable[[], None]] = None,
        on_release: Optional[Callable[[], None]] = None,
        on_notify_running: Optional[Callable[[], None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
        on_trigger=None,
        on_status=None,
    ):
        self.hotkey_str = hotkey_str
        self.trigger_mode = trigger_mode  # "toggle" or "push_to_talk"
        def wrapped(kind, callback):
            if callback is None and on_trigger is None:
                return None
            def invoke(source="hotkey"):
                if on_trigger:
                    on_trigger(kind, source)
                elif callback:
                    callback()
            return invoke
        self.on_toggle = wrapped("toggle", on_toggle)
        self.on_press = wrapped("start", on_press)
        self.on_release = wrapped("stop", on_release)
        self._on_trigger = on_trigger
        self.on_notify_running = on_notify_running
        self.on_open_settings = on_open_settings
        self.is_running = False
        self._stop_event = threading.Event()
        self.on_status = on_status
        self.hotkey_status = "idle"
        self._threads: List[threading.Thread] = []
        self._ipc_thread = None
        self._ipc_server = None
        self._ipc_lock_fd = None
        self._ipc_inode = None
        self._active_keys: Set[int] = set()
        self._lock = threading.Lock()
        self._combo_triggered = False
        self._pynput_listener = None
        self._macos_thread = None
        self._macos_run_loop = None
        self._macos_event_callback = None
        self._macos_pressed_keys: Set[int] = set()
        self._macos_pressed_modifiers: Set[int] = set()
        self._macos_combo = None
        self._macos_enter_armed = False
        self._enter_watcher = EnterKeyWatcher(
            self._trigger_enter_stop,
            on_cancel=self._trigger_escape_cancel,
        )
        EnterKeyWatcher.cleanup_stale_kde_grab()

    def _trigger_enter_stop(self) -> None:
        if self.on_release:
            self.on_release("enter")
        elif self.on_toggle:
            self.on_toggle("enter")

    def _trigger_escape_cancel(self) -> None:
        if self._on_trigger:
            self._on_trigger("cancel", "escape")

    def set_recording_active(self, active: bool) -> None:
        """Arms or disarms the passive Enter-to-stop watcher for the active recording."""
        if sys.platform == "darwin":
            with self._lock:
                self._macos_enter_armed = bool(active)
            return
        if active:
            self._enter_watcher.start()
        else:
            self._enter_watcher.stop()

    @property
    def hotkey_status(self):
        return self._hotkey_status

    @hotkey_status.setter
    def hotkey_status(self, value):
        changed = getattr(self, "_hotkey_status", None) != value
        self._hotkey_status = value
        if changed and self.on_status:
            self.on_status(value)

    def start(self) -> bool:
        """Starts the platform IPC server and background hotkey listener."""
        if self.is_running:
            return True
        if any(thread.is_alive() for thread in self._threads):
            return False

        # ASVS 15.4.2: reserve the single-instance endpoint before starting listeners.
        server = socket.socket(socket.AF_INET if sys.platform.startswith("win") else socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if sys.platform.startswith("win"):
                server.bind(("127.0.0.1", TCP_PORT))
            else:
                import fcntl
                lock_fd = os.open(SOCKET_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except Exception:
                    os.close(lock_fd)
                    raise
                self._ipc_lock_fd = lock_fd
                if os.path.exists(SOCKET_PATH):
                    os.remove(SOCKET_PATH)
                server.bind(SOCKET_PATH)
                os.chmod(SOCKET_PATH, 0o600)
                self._ipc_inode = os.stat(SOCKET_PATH).st_ino
            server.listen(5)
            server.settimeout(0.5)
        except Exception as error:
            server.close()
            if self._ipc_lock_fd is not None:
                os.close(self._ipc_lock_fd)
                self._ipc_lock_fd = None
            print(f"[Hotkey] Failed to start IPC server: {error}")
            return False

        self._ipc_server = server
        self._stop_event.clear()
        self.is_running = True

        # 1. Start IPC Server (TCP on Windows, Unix domain socket on Linux/macOS)
        ipc_thread = threading.Thread(target=self._run_ipc_server, args=(server,), daemon=True)
        ipc_thread.start()
        self._ipc_thread = ipc_thread
        self._threads.append(ipc_thread)

        # 2. Start Global Hotkey Listener
        if sys.platform.startswith("linux"):
            evdev_thread = threading.Thread(target=self._run_linux_listener, daemon=True)
            evdev_thread.start()
            self._threads.append(evdev_thread)
        elif sys.platform == "darwin":
            self._start_macos_listener()
        elif HAS_PYNPUT:
            self._start_pynput_listener()
        else:
            print("[Hotkey] Notice: Neither evdev nor pynput is available. Global shortcuts will rely on CLI IPC (--toggle).")
        return True

    def stop(self) -> None:
        self.is_running = False
        self._stop_event.set()
        self.set_recording_active(False)
        if self._pynput_listener:
            try:
                self._pynput_listener.stop()
            except Exception:
                pass
            self._pynput_listener = None

        if sys.platform == "darwin":
            run_loop = self._macos_run_loop
            if run_loop is not None:
                try:
                    from Quartz import CFRunLoopStop
                    CFRunLoopStop(run_loop)
                except Exception:
                    pass
            thread = self._macos_thread
            if thread and thread is not threading.current_thread():
                thread.join(timeout=1.0)
            self._macos_thread = None

        if self._ipc_server is not None:
            self._ipc_server.close()
        if self._ipc_thread and self._ipc_thread is not threading.current_thread():
            self._ipc_thread.join(timeout=2.0)
        for thread in self._threads:
            if thread is not self._ipc_thread and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._threads = [thread for thread in self._threads if thread.is_alive()]

    # --- IPC SERVER (TCP on Windows, Unix Domain Socket on POSIX) ---
    def _run_ipc_server(self, server: socket.socket) -> None:
        try:
            while self.is_running:
                try:
                    conn, _ = server.accept()
                    with conn:
                        # ASVS 16.5.2: a silent client must not block every IPC command.
                        conn.settimeout(1.0)
                        data = conn.recv(128).decode("utf-8").strip()
                        if sys.platform.startswith("win"):
                            prefix = f"{app_id()}:"
                            if not data.startswith(prefix):
                                conn.sendall(b"wrong-profile")
                                continue
                            data = data[len(prefix):]
                        if data == "toggle":
                            if self.on_toggle:
                                self.on_toggle("ipc")
                            conn.sendall(b"ok")
                        elif data == "start":
                            if self.on_press:
                                self.on_press("ipc")
                            elif self.on_toggle:
                                self.on_toggle("ipc")
                            conn.sendall(b"ok")
                        elif data == "stop":
                            if self.on_release:
                                self.on_release("ipc")
                            elif self.on_toggle:
                                self.on_toggle("ipc")
                            conn.sendall(b"ok")
                        elif data == "ping":
                            conn.sendall(b"pong")
                        elif data == "notify_running":
                            if self.on_notify_running:
                                self.on_notify_running()
                            conn.sendall(b"ok")
                        elif data == "open_settings":
                            if self.on_open_settings:
                                self.on_open_settings()
                            conn.sendall(b"ok")
                except socket.timeout:
                    continue
                except Exception as e:
                    if self.is_running:
                        print(f"[Hotkey] IPC connection error: {e}")
        finally:
            server.close()
            if self._ipc_inode is not None:
                try:
                    current = os.stat(SOCKET_PATH)
                    if stat.S_ISSOCK(current.st_mode) and current.st_ino == self._ipc_inode:
                        os.remove(SOCKET_PATH)
                except OSError as error:
                    print(f"[Hotkey] IPC socket cleanup failed: {error}")
            if self._ipc_lock_fd is not None:
                os.close(self._ipc_lock_fd)
                self._ipc_lock_fd = None
            self._ipc_server = None

    # --- macOS LISTENER (Quartz virtual key codes) ---
    def _start_macos_listener(self) -> None:
        """Starts a raw virtual-key listener that avoids Carbon layout APIs."""
        parts = [part.strip().upper() for part in self.hotkey_str.split("+") if part.strip()]
        modifiers = set()
        key_code = None
        key_seen = False
        for part in parts:
            modifier = _MACOS_MODIFIER_ALIASES.get(part)
            if modifier:
                modifiers.add(modifier)
            elif not key_seen:
                key_seen = True
                key_code = _MACOS_KEY_CODES.get(part)
                if key_code is None:
                    print(f"[Hotkey] Unsupported macOS key: {part}")
                    return
            else:
                print(f"[Hotkey] Invalid macOS shortcut: {self.hotkey_str}")
                return

        if not parts or (key_code is None and not modifiers):
            print(f"[Hotkey] Unsupported macOS shortcut: {self.hotkey_str}")
            return

        self._macos_combo = (frozenset(modifiers), key_code)
        self._macos_pressed_keys.clear()
        self._macos_pressed_modifiers.clear()
        print(
            f"[Hotkey] macOS kısayolu yapılandırıldı: {self.hotkey_str} "
            f"(modifier={','.join(sorted(modifiers)) or 'yok'}, keycode={key_code})"
        )
        self._macos_thread = threading.Thread(
            target=self._run_macos_listener,
            name="talk-to-write-macos-hotkey",
            daemon=True,
        )
        self._macos_thread.start()

    def _run_macos_listener(self) -> None:
        """Reads only CGEvent key codes and modifier flags on macOS."""
        try:
            from Quartz import (
                CFMachPortCreateRunLoopSource,
                CFRunLoopAddSource,
                CFRunLoopGetCurrent,
                CFRunLoopRunInMode,
                CGEventGetFlags,
                CGEventGetIntegerValueField,
                CGEventMaskBit,
                CGEventTapCreate,
                CGEventTapEnable,
                kCFRunLoopDefaultMode,
                kCGEventFlagsChanged,
                kCGEventKeyDown,
                kCGEventKeyUp,
                kCGHeadInsertEventTap,
                kCGSessionEventTap,
                kCGEventTapOptionListenOnly,
                kCGKeyboardEventKeycode,
                kCGEventTapDisabledByTimeout,
                kCGEventTapDisabledByUserInput,
            )
        except ImportError as error:
            print(f"[Hotkey] macOS global shortcut support unavailable: {error}")
            return

        event_mask = (
            CGEventMaskBit(kCGEventKeyDown)
            | CGEventMaskBit(kCGEventKeyUp)
            | CGEventMaskBit(kCGEventFlagsChanged)
        )

        def handle_event(proxy, event_type, event, refcon):
            if event_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                if tap is not None:
                    CGEventTapEnable(tap, True)
                return event

            key_code = int(CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))
            if event_type == kCGEventKeyDown:
                self._macos_pressed_keys.add(key_code)
            elif event_type == kCGEventKeyUp:
                self._macos_pressed_keys.discard(key_code)

            flags = CGEventGetFlags(event)
            modifier_info = _MACOS_MODIFIER_KEY_CODES.get(key_code)
            if event_type == kCGEventFlagsChanged and modifier_info:
                modifier_name, key_label = modifier_info
                if key_code in self._macos_pressed_modifiers:
                    self._macos_pressed_modifiers.remove(key_code)
                    action = "bırakıldı"
                else:
                    self._macos_pressed_modifiers.add(key_code)
                    action = "basıldı"
                print(
                    f"[Hotkey] macOS modifier tuşu {action}: {key_label} "
                    f"(keycode={key_code}, flags=0x{int(flags):x})"
                )

            # Modifier transitions are delivered as flags-changed events. Use
            # their virtual key codes to distinguish Command from Control even
            # when macOS reports a contradictory aggregate flag for key-down.
            active_modifiers = {
                name for code, (name, _label) in _MACOS_MODIFIER_KEY_CODES.items()
                if code in self._macos_pressed_modifiers
            }

            if (
                event_type == kCGEventKeyDown
                and (key_code in _MACOS_ENTER_KEY_CODES or key_code == 0x35)
                and not active_modifiers
            ):
                should_fire = False
                with self._lock:
                    if self._macos_enter_armed:
                        self._macos_enter_armed = False
                        should_fire = True
                if should_fire:
                    if key_code == 0x35:
                        self._trigger_escape_cancel()
                    else:
                        self._trigger_enter_stop()
                    return event

            required_modifiers, required_key = self._macos_combo
            if event_type == kCGEventKeyDown and key_code == required_key:
                actual = ",".join(sorted(active_modifiers)) or "yok"
                print(
                    f"[Hotkey] macOS hedef tuşu görüldü: keycode={key_code}, "
                    f"modifier={actual}, beklenen={','.join(sorted(required_modifiers)) or 'yok'}"
                )
            active = required_modifiers.issubset(active_modifiers)
            if required_key is not None:
                active = active and required_key in self._macos_pressed_keys

            if active and not self._combo_triggered:
                self._combo_triggered = True
                print(f"[Hotkey] macOS kısayolu tetiklendi: {self.hotkey_str}")
                if self.trigger_mode == "push_to_talk":
                    if self.on_press:
                        self.on_press()
                elif self.on_toggle:
                    self.on_toggle()
            elif not active and self._combo_triggered:
                self._combo_triggered = False
                if self.trigger_mode == "push_to_talk" and self.on_release:
                    self.on_release()
            return event

        self._macos_event_callback = handle_event
        tap = CGEventTapCreate(
            kCGSessionEventTap,
            kCGHeadInsertEventTap,
            kCGEventTapOptionListenOnly,
            event_mask,
            handle_event,
            None,
        )
        if tap is None:
            print(
                "[Hotkey] macOS keyboard monitoring is disabled. Grant Accessibility "
                "permission to Terminal (or Talk-to-Write) in System Settings."
            )
            return

        loop_source = CFMachPortCreateRunLoopSource(None, tap, 0)
        run_loop = CFRunLoopGetCurrent()
        self._macos_run_loop = run_loop
        CFRunLoopAddSource(run_loop, loop_source, kCFRunLoopDefaultMode)
        CGEventTapEnable(tap, True)
        print(f"[Hotkey] macOS kısayolu dinleniyor: {self.hotkey_str}")
        try:
            while self.is_running:
                CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.5, False)
        finally:
            CGEventTapEnable(tap, False)
            self._macos_run_loop = None
            self._macos_event_callback = None

    # --- PYNPUT LISTENER (Windows) ---
    def _start_pynput_listener(self) -> None:
        """Sets up cross-platform hotkey listener using pynput."""
        if not HAS_PYNPUT:
            return

        # Format "Ctrl+Alt+Space" into pynput syntax: "<ctrl>+<alt>+<space>"
        parts = [p.strip().lower() for p in self.hotkey_str.split("+")]
        pynput_parts = []
        for p in parts:
            if p in ("ctrl", "control"):
                pynput_parts.append("<ctrl>")
            elif p in ("alt", "option"):
                pynput_parts.append("<alt>")
            elif p in ("shift",):
                pynput_parts.append("<shift>")
            elif p in ("cmd", "command", "super", "win", "meta"):
                pynput_parts.append("<cmd>")
            elif p == "space":
                pynput_parts.append("<space>")
            elif p.startswith("f") and p[1:].isdigit():
                pynput_parts.append(f"<{p}>")
            elif p in ("enter", "return", "tab", "capslock", "pause", "scrolllock", "printscreen", "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right"):
                pynput_parts.append(f"<{p}>")
            else:
                pynput_parts.append(p)

        hotkey_combo = "+".join(pynput_parts)

        def on_activate():
            if self.on_toggle:
                self.on_toggle()

        try:
            if self.trigger_mode == "push_to_talk":
                parsed_keys = set(pynput_keyboard.HotKey.parse(hotkey_combo))
                active_keys = set()
                is_triggered = False
                lock = threading.Lock()

                def on_pynput_press(k):
                    nonlocal is_triggered
                    with lock:
                        canonical = listener.canonical(k)
                        if canonical in parsed_keys:
                            active_keys.add(canonical)
                            if active_keys == parsed_keys and not is_triggered:
                                is_triggered = True
                                if self.on_press:
                                    self.on_press()

                def on_pynput_release(k):
                    nonlocal is_triggered
                    with lock:
                        canonical = listener.canonical(k)
                        active_keys.discard(canonical)
                        if is_triggered and active_keys != parsed_keys:
                            is_triggered = False
                            if self.on_release:
                                self.on_release()

                listener = pynput_keyboard.Listener(
                    on_press=on_pynput_press,
                    on_release=on_pynput_release
                )
                self._pynput_listener = listener
                listener.start()
            else:
                self._pynput_listener = pynput_keyboard.GlobalHotKeys({
                    hotkey_combo: on_activate
                })
                self._pynput_listener.start()
        except Exception as e:
            print(f"[Hotkey] Failed to start pynput listener ({hotkey_combo}): {e}")

    # --- EVDEV LISTENER (Linux) ---
    def _run_evdev_listener(self) -> None:
        """Finds keyboards and listens for configured shortcut via evdev."""
        if not HAS_EVDEV:
            return

        key_map = {
            "CTRL": {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL},
            "ALT": {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT},
            "SHIFT": {ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT},
            "SUPER": {ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA},
            "SPACE": {ecodes.KEY_SPACE},
            "RETURN": {ecodes.KEY_ENTER},
            "ENTER": {ecodes.KEY_ENTER},
            "TAB": {ecodes.KEY_TAB},
            "CAPSLOCK": {ecodes.KEY_CAPSLOCK},
            "PAUSE": {ecodes.KEY_PAUSE},
            "SCROLLLOCK": {ecodes.KEY_SCROLLLOCK},
            "PRINTSCREEN": {ecodes.KEY_SYSRQ},
            "INSERT": {ecodes.KEY_INSERT},
            "HOME": {ecodes.KEY_HOME},
            "END": {ecodes.KEY_END},
            "PAGEUP": {ecodes.KEY_PAGEUP},
            "PAGEDOWN": {ecodes.KEY_PAGEDOWN},
            "UP": {ecodes.KEY_UP},
            "DOWN": {ecodes.KEY_DOWN},
            "LEFT": {ecodes.KEY_LEFT},
            "RIGHT": {ecodes.KEY_RIGHT},
        }
        # F1-F24 tuşları dinamik olarak eklenir
        for i in range(1, 25):
            attr = f"KEY_F{i}"
            if hasattr(ecodes, attr):
                key_map[f"F{i}"] = {getattr(ecodes, attr)}

        keyboards = {}
        parts = [part.strip().upper() for part in self.hotkey_str.split("+")]
        next_scan = 0.0
        try:
            while self.is_running:
                if time.monotonic() >= next_scan:
                    try:
                        paths = set(evdev.list_devices())
                    except Exception:
                        paths = set()
                    for path in set(keyboards) - paths:
                        keyboards.pop(path).close()
                        self._active_keys.clear()
                        if self._combo_triggered:
                            self._handle_evdev_key(-1, 0, parts, key_map)
                    for path in paths - set(keyboards):
                        device = None
                        try:
                            device = evdev.InputDevice(path)
                            caps = device.capabilities().get(ecodes.EV_KEY, [])
                            if "ydotool" in device.name.lower() or ecodes.KEY_A not in caps:
                                device.close()
                                continue
                            keyboards[path] = device
                        except Exception:
                            if device:
                                device.close()
                    next_scan = time.monotonic() + 2
                    self.hotkey_status = "evdev_active" if keyboards else "ipc_only"
                if not keyboards:
                    self._stop_event.wait(.25)
                    continue
                try:
                    readable, _, _ = select.select(list(keyboards.values()), [], [], .25)
                except (OSError, ValueError):
                    for device in keyboards.values():
                        device.close()
                    keyboards.clear()
                    self._active_keys.clear()
                    self._stop_event.wait(.25)
                    continue
                for device in readable:
                    try:
                        for event in device.read():
                            if event.type == ecodes.EV_KEY:
                                self._handle_evdev_key(event.code, event.value, parts, key_map)
                    except OSError:
                        device.close()
                        keyboards = {path: item for path, item in keyboards.items() if item is not device}
                        self._active_keys.clear()
                        if self._combo_triggered:
                            self._handle_evdev_key(-1, 0, parts, key_map)
        finally:
            for device in keyboards.values():
                device.close()
            self.hotkey_status = "stopped"

    def _run_linux_listener(self):
        if not self.hotkey_str:
            self.hotkey_status = "ipc_only"
            return
        if os.environ.get("XDG_SESSION_TYPE") == "wayland":
            if self._run_portal_listener():
                return  # Permission denial does not fall through to raw-device access.
            if self._stop_event.is_set():
                return
        if HAS_EVDEV and self.is_running:
            self._run_evdev_guarded()
        else:
            self.hotkey_status = "ipc_only"

    def _run_portal_listener(self) -> bool:
        """True when the portal settled the session (denied or stopped); False means fall back."""
        held = []
        try:
            import asyncio
            from .platform.shortcuts import ShortcutPortal, PortalLost
        except ImportError:
            return False
        def press():
            callback = self.on_press if self.trigger_mode == "push_to_talk" else self.on_toggle
            held[:] = [True]
            if callback:
                callback()
        def release():
            held.clear()
            if self.trigger_mode == "push_to_talk" and self.on_release:
                self.on_release()
        try:
            portal = ShortcutPortal(self.hotkey_str, press, release, self._stop_event,
                                    lambda status: setattr(self, "hotkey_status", status))
            asyncio.run(portal.run())
            return True
        except PortalLost:
            pass  # The portal already reported "portal_lost".
        except ImportError:
            return False
        except Exception as error:
            # Backend errors and unanswered permission requests are not a refusal.
            print(f"[Hotkey] Shortcut portal failed, falling back: {error}")
            self.hotkey_status = "portal_unavailable"
        if held:
            # The Deactivated signal died with the session; never leave push-to-talk recording.
            release()
        self._stop_event.wait(1.0)
        return False

    def _run_evdev_guarded(self) -> None:
        delay = 1.0
        while self.is_running:
            started = time.monotonic()
            try:
                self._run_evdev_listener()
                return
            except Exception as error:
                print(f"[Hotkey] evdev listener crashed, retrying in {delay:.0f}s: {error}")
                self.hotkey_status = "listener_error"
            if time.monotonic() - started > 60:
                delay = 1.0
            if self._stop_event.wait(delay):
                return
            delay = min(delay * 2, 30.0)

    def _handle_evdev_key(self, code: int, value: int, combo_parts: List[str], key_map: dict) -> None:
        with self._lock:
            if value == 1:
                self._active_keys.add(code)
            elif value == 0:
                self._active_keys.discard(code)

            all_satisfied = True
            for part in combo_parts:
                allowed_codes = key_map.get(part)
                if allowed_codes:
                    if not any(k in self._active_keys for k in allowed_codes):
                        all_satisfied = False
                        break
                else:
                    attr_name = f"KEY_{part}"
                    if hasattr(ecodes, attr_name):
                        target_code = getattr(ecodes, attr_name)
                        if target_code not in self._active_keys:
                            all_satisfied = False
                            break
                    else:
                        all_satisfied = False
                        break

            if all_satisfied and not self._combo_triggered:
                self._combo_triggered = True
                if self.trigger_mode == "push_to_talk":
                    if self.on_press:
                        self.on_press()
                else:
                    if self.on_toggle:
                        self.on_toggle()
            elif not all_satisfied and self._combo_triggered:
                self._combo_triggered = False
                if self.trigger_mode == "push_to_talk":
                    if self.on_release:
                        self.on_release()


def send_ipc_message(message: str, timeout: float = 1.0) -> Optional[str]:
    """Sends an arbitrary message to a running Katip instance and returns the reply."""
    if sys.platform.startswith("win"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.settimeout(timeout)
                client.connect(("127.0.0.1", TCP_PORT))
                client.sendall(f"{app_id()}:{message}".encode("utf-8"))
                return client.recv(128).decode("utf-8").strip()
        except Exception:
            return None
    else:
        if not os.path.exists(SOCKET_PATH):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(timeout)
                client.connect(SOCKET_PATH)
                client.sendall(message.encode("utf-8"))
                return client.recv(128).decode("utf-8").strip()
        except Exception:
            return None

def is_instance_running() -> bool:
    """Checks if another instance of Katip is actively running and responding."""
    return send_ipc_message("ping") == "pong"

def notify_running_instance() -> bool:
    """Notifies the running instance that the user attempted to launch it again."""
    return send_ipc_message("notify_running") == "ok"

def open_running_settings() -> bool:
    """Requests the running instance to open its Settings window."""
    return send_ipc_message("open_settings") == "ok"

def send_ipc_toggle() -> bool:
    """Sends a toggle trigger to a running Katip instance across OS platforms."""
    return send_ipc_message("toggle") == "ok"

def send_ipc_start() -> bool:
    """Sends a start recording trigger to a running Katip instance."""
    return send_ipc_message("start") == "ok"

def send_ipc_stop() -> bool:
    """Sends a stop recording trigger to a running Katip instance."""
    return send_ipc_message("stop") == "ok"
