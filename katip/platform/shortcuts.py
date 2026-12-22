"""XDG GlobalShortcuts session on a dedicated asyncio/DBus thread."""

import asyncio
import os
import sys
from uuid import uuid4
from ..runtime import app_id, profile

_QT_MODIFIERS = {
    "ctrl": 0x04000000,
    "control": 0x04000000,
    "shift": 0x02000000,
    "alt": 0x08000000,
    "super": 0x10000000,
    "meta": 0x10000000,
    "logo": 0x10000000,
}

_QT_SPECIAL_KEYS = {
    "space": 0x20,
    "esc": 0x01000000,
    "escape": 0x01000000,
    "tab": 0x01000001,
    "backspace": 0x01000003,
    "return": 0x01000004,
    "enter": 0x01000004,
    "insert": 0x01000006,
    "delete": 0x01000007,
    "home": 0x01000010,
    "end": 0x01000011,
    "left": 0x01000012,
    "up": 0x01000013,
    "right": 0x01000014,
    "down": 0x01000015,
    "pageup": 0x01000016,
    "pagedown": 0x01000017,
}


def hotkey_to_qt_key(hotkey: str):
    """Convert a hotkey string like 'Ctrl+Alt+K' into a Qt combined keycode."""
    parts = [part.strip() for part in (hotkey or "").split("+") if part.strip()]
    if not parts:
        return None
    modifiers = 0
    key_code = None
    for part in parts:
        lower = part.lower()
        if lower in _QT_MODIFIERS:
            modifiers |= _QT_MODIFIERS[lower]
        elif key_code is not None:
            return None
        elif lower in _QT_SPECIAL_KEYS:
            key_code = _QT_SPECIAL_KEYS[lower]
        elif len(part) == 1 and part.isalnum():
            key_code = ord(part.upper())
        elif lower.startswith("f") and lower[1:].isdigit():
            num = int(lower[1:])
            if 1 <= num <= 24:
                key_code = 0x01000030 + (num - 1)
            else:
                return None
        else:
            return None
    if key_code is None:
        return None
    return modifiers | key_code


def bound_trigger_description(bind_values, shortcut_id: str = "dictation"):
    """Extract trigger_description from BindShortcuts response, or None if absent."""
    if not isinstance(bind_values, dict) or "shortcuts" not in bind_values:
        return None
    shortcuts_var = bind_values["shortcuts"]
    entries = getattr(shortcuts_var, "value", shortcuts_var)
    if not isinstance(entries, (list, tuple)):
        return None
    for item in entries:
        if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] == shortcut_id:
            props = item[1]
            if isinstance(props, dict) and "trigger_description" in props:
                trig = props["trigger_description"]
                return str(getattr(trig, "value", trig) or "").strip()
            return ""
    return ""


def _is_kde_wayland() -> bool:
    if profile():
        return False
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    return (
        sys.platform.startswith("linux")
        and os.environ.get("XDG_SESSION_TYPE") == "wayland"
        and "KDE" in desktops
    )


async def _try_kde_bind_on_bus(bus, hotkey: str, component: str | None = None) -> bool:
    """Bind hotkey via KDE's KGlobalAccel only if it is available (no conflict)."""
    from dbus_next import Message, MessageType

    qt_key = hotkey_to_qt_key(hotkey)
    if qt_key is None:
        return False
    action_id = [component or app_id(), "dictation", "Kâtip", "Kâtip dikte"]

    avail = await asyncio.wait_for(
        bus.call(Message(
            destination="org.kde.kglobalaccel",
            path="/kglobalaccel",
            interface="org.kde.KGlobalAccel",
            member="isGlobalShortcutAvailable",
            signature="is",
            body=[qt_key, action_id[0]],
        )),
        timeout=2,
    )
    if avail.message_type == MessageType.ERROR or not avail.body or not avail.body[0]:
        return False

    reply = await asyncio.wait_for(
        bus.call(Message(
            destination="org.kde.kglobalaccel",
            path="/kglobalaccel",
            interface="org.kde.KGlobalAccel",
            member="setForeignShortcut",
            signature="asai",
            body=[action_id, [qt_key]],
        )),
        timeout=2,
    )
    return reply.message_type != MessageType.ERROR


def sync_kde_shortcut(hotkey: str) -> bool | None:
    """Sync a user-changed hotkey into KDE KGlobalAccel.

    Returns True if updated, False if conflicted/unavailable, None if not KDE Wayland.
    """
    if not _is_kde_wayland():
        return None
    if hotkey_to_qt_key(hotkey) is None:
        return None

    async def _sync():
        from dbus_next.aio import MessageBus
        bus = await asyncio.wait_for(MessageBus().connect(), timeout=2)
        try:
            return await _try_kde_bind_on_bus(bus, hotkey)
        finally:
            try:
                bus.disconnect()
            except Exception:
                pass

    try:
        return asyncio.run(_sync())
    except Exception:
        return None


class PortalUnavailable(RuntimeError):
    """The portal could not serve the shortcut; the caller may use another backend."""


class PortalLost(PortalUnavailable):
    """An active shortcut session ended underneath us (bus loss or Session.Closed)."""


class ShortcutPortal:
    ROOT = "/org/freedesktop/portal/desktop"
    DEST = "org.freedesktop.portal.Desktop"
    INTERFACE = "org.freedesktop.portal.GlobalShortcuts"
    SESSION = "org.freedesktop.portal.Session"
    PERMISSION_WAIT = 30.0

    def __init__(self, hotkey, on_press, on_release, stop_event, status):
        self.hotkey = hotkey
        self.on_press = on_press
        self.on_release = on_release
        self.stop = stop_event
        self.status = status
        self.session = None
        self.closed = False
        self.pending = {}
        self.bus = None

    def _message(self, message):
        if message.interface == "org.freedesktop.portal.Request" and message.member == "Response":
            future = self.pending.get(message.path)
            if future and not future.done():
                future.set_result(message.body)
        elif message.interface == self.SESSION and message.member == "Closed":
            if self.session and message.path == self.session:
                self.closed = True
        elif message.interface == self.INTERFACE and self.session and len(message.body) >= 2:
            if message.body[0] == self.session and message.body[1] == "dictation":
                callback = {"Activated": self.on_press, "Deactivated": self.on_release}.get(message.member)
                if callback:
                    try:
                        callback()
                    except Exception as error:
                        # A trigger bug must not take the DBus reader down with it.
                        print(f"[Hotkey] Portal trigger failed: {error}")

    async def _call(self, path, interface, member, signature="", body=None):
        from dbus_next import Message, MessageType
        reply = await asyncio.wait_for(self.bus.call(Message(destination=self.DEST, path=path,
            interface=interface, member=member, signature=signature, body=body or [])), timeout=3)
        if reply.message_type == MessageType.ERROR:
            raise PortalUnavailable("Shortcut portal unavailable")
        return reply.body

    async def _request(self, member, signature, body, options):
        from dbus_next import Variant
        token = "katip" + uuid4().hex
        sender = self.bus.unique_name.lstrip(":").replace(".", "_")
        path = f"{self.ROOT}/request/{sender}/{token}"
        options["handle_token"] = Variant("s", token)
        future = asyncio.get_running_loop().create_future()
        self.pending[path] = future
        try:
            await self._call(self.ROOT, self.INTERFACE, member, signature, body + [options])
            # Waiting for permission is cancellable; never start a second backend in parallel.
            for _ in range(int(self.PERMISSION_WAIT * 10)):
                if self.stop.is_set():
                    raise asyncio.CancelledError()
                if future.done():
                    return future.result()
                await asyncio.sleep(.1)
            try:
                await self._call(path, "org.freedesktop.portal.Request", "Close")
            except Exception:
                pass
            # No answer is not a refusal; let the caller try another backend.
            raise PortalUnavailable(f"{member} timed out")
        finally:
            self.pending.pop(path, None)

    def _accepted(self, response):
        # 1 is the user's refusal; 2 (and anything unknown) is a backend failure.
        if response == 1:
            self.status("portal_denied")
            return False
        if response != 0:
            raise PortalUnavailable(f"portal response {response}")
        return True

    async def run(self):
        from dbus_next import Message, Variant
        from dbus_next.aio import MessageBus
        try:
            self.bus = await asyncio.wait_for(MessageBus().connect(), timeout=3)
            self.bus.add_message_handler(self._message)
            for interface in ("org.freedesktop.portal.Request", self.INTERFACE, self.SESSION):
                await asyncio.wait_for(self.bus.call(Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus", member="AddMatch", signature="s",
                    body=[f"type='signal',sender='{self.DEST}',interface='{interface}'"])), timeout=3)
            response, values = await self._request("CreateSession", "a{sv}", [],
                {"session_handle_token": Variant("s", "katip" + uuid4().hex)})
            if not self._accepted(response):
                return
            self.session = values["session_handle"].value
            accelerator = self.hotkey.replace("Ctrl", "CTRL").replace("Alt", "ALT").replace("Shift", "SHIFT").replace("Super", "LOGO")
            response, bind_values = await self._request("BindShortcuts", "oa(sa{sv})sa{sv}",
                [self.session, [["dictation", {"description": Variant("s", "Kâtip dikte"),
                    "preferred_trigger": Variant("s", accelerator)}]], ""], {})
            if not self._accepted(response):
                return
            bound = bound_trigger_description(bind_values, "dictation")
            if bound == "":
                rebound = False
                if _is_kde_wayland():
                    try:
                        rebound = await _try_kde_bind_on_bus(self.bus, self.hotkey)
                    except Exception:
                        rebound = False
                self.status("portal_active" if rebound else "portal_unbound")
            else:
                self.status("portal_active")
            while not self.stop.is_set() and self.bus.connected and not self.closed:
                await asyncio.sleep(.1)
            if not self.stop.is_set():
                self.status("portal_lost")
                raise PortalLost("Shortcut portal session ended")
        except asyncio.CancelledError:
            pass
        except PortalUnavailable:
            raise
        except Exception:
            raise PortalUnavailable("Shortcut portal unavailable") from None
        finally:
            if self.bus:
                if self.session and not self.closed and self.bus.connected:
                    try:
                        await self._call(self.session, self.SESSION, "Close")
                    except Exception:
                        pass
                try:
                    self.bus.disconnect()
                except Exception:
                    pass
