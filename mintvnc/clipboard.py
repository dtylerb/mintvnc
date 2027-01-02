"""Keeps the desktop's clipboard and the viewers' in step (plain text only).

Goes through Cinnamon's Eval D-Bus method, which works the same on Wayland and
X11 and needs no window of our own. There is none at the login screen.
"""
import json
import logging
import threading

from gi.repository import Gio, GLib

log = logging.getLogger("mintvnc")

LIMIT = 1024 * 1024  # bytes of text
POLL = 1             # seconds between looks at the desktop's clipboard

CLIP = "imports.gi.St.Clipboard.get_default()"
KIND = "imports.gi.St.ClipboardType.CLIPBOARD"
# Cinnamon answers a read later, so each look returns what the one before found.
READ = (f"{CLIP}.get_text({KIND}, (c, t) => {{ global.mintvncClipboard = t; }}); "
        "global.mintvncClipboard")


class Clipboard:
    def __init__(self):
        self.viewers = set()
        self.changed = threading.Condition()
        self.lock = threading.Lock()  # guards last, and one Eval at a time
        self.last = None              # the text both sides are known to have
        self.bus = None
        self.thread = None

    def _eval(self, script):
        """The script's value, or None if there is none or no Cinnamon."""
        try:
            if self.bus is None or self.bus.is_closed():
                # our own connection: a shared one ends the daemon on logout
                self.bus = Gio.DBusConnection.new_for_address_sync(
                    Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None),
                    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                    | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
            ok, result = self.bus.call_sync(
                "org.Cinnamon", "/org/Cinnamon", "org.Cinnamon", "Eval",
                GLib.Variant("(s)", (script,)), None,
                Gio.DBusCallFlags.NONE, 2000, None).unpack()
            return json.loads(result) if ok else None
        except (GLib.Error, ValueError) as e:
            log.debug("clipboard: %s", e)
            return None

    def add(self, viewer):
        with self.changed:
            self.viewers.add(viewer)
            if self.thread is None:
                self.thread = threading.Thread(target=self._watch, daemon=True)
                self.thread.start()
            self.changed.notify()

    def remove(self, viewer):
        with self.changed:
            self.viewers.discard(viewer)

    def current(self):
        with self.lock:
            return self.last

    def set(self, text):
        """A viewer copied something."""
        if len(text.encode("utf-8", "replace")) > LIMIT:
            return
        with self.lock:
            self.last = text
            self._eval(f"{CLIP}.set_text({KIND}, {json.dumps(text)}); "
                       f"global.mintvncClipboard = {json.dumps(text)}; true")

    def _watch(self):
        primed = 0  # looks taken since the viewers or Cinnamon appeared
        while True:
            with self.changed:
                if not self.viewers:
                    primed = 0
                    self.changed.wait_for(lambda: self.viewers)
                self.changed.wait(POLL)
                viewers = list(self.viewers)
            if not viewers:
                continue
            with self.lock:
                text = self._eval(READ)
                # Only what is copied from now on is sent: not what was there
                # before, which would overwrite the viewer's own clipboard.
                if primed < 2:
                    primed += 1
                    self.last = text
                    continue
                if not isinstance(text, str) or text == self.last:
                    continue
                self.last = text
            if text and len(text.encode("utf-8", "replace")) <= LIMIT:
                for viewer in viewers:
                    viewer.send_clipboard(text)


clipboard = Clipboard()
