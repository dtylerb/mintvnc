"""Screen capture: framebuffers from the root helper, composed per monitor layout."""
import json
import logging
import os
import re
import socket
import threading
import time

import numpy as np
from gi.repository import Gio

from .egl import Renderer
from .pixels import swap_red_blue

log = logging.getLogger("mintvnc")

SOCKET = "/run/mintvnc/capture.sock"  # must match helper.py

DC_NAME = "org.cinnamon.Muffin.DisplayConfig"
DC_PATH = "/org/cinnamon/Muffin/DisplayConfig"


def _key(connector):
    """The kernel says HDMI-A-1 where the compositor may say HDMI-1."""
    return re.sub(r"^HDMI-[AB]-", "HDMI-", connector)


class Capturer:
    def __init__(self, modifier=None):
        self.modifier = modifier
        self.lock = threading.Lock()
        self.renderer = None
        self.frame = None
        self.stamp = 0.0
        self.good_stamp = 0.0
        self.failure = None
        self.pointer = None  # (x, y) seen on screen, if the cursor is visible to us
        self.layout = {}
        self.layout_stamp = 0.0
        self.warned = False
        self.bus = None

    def _session_bus(self):
        """Connected on demand: a daemon starts before anyone has logged in."""
        if self.bus is None or self.bus.is_closed():
            address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            self.bus = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        return self.bus

    def _request(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
            sock.settimeout(5)
            sock.connect(SOCKET)
            sock.send(b"f")
            data, fds, _, _ = socket.recv_fds(sock, 65536, 64)
        if not data:
            raise RuntimeError("capture helper closed the connection")
        return json.loads(data), fds

    def _read_layout(self):
        """{connector: (x, y, w, h)} in desktop coordinates, from Cinnamon."""
        now = time.monotonic()
        if now - self.layout_stamp < 2:
            return self.layout
        self.layout_stamp = now
        try:
            _, monitors, logical, props = self._session_bus().call_sync(
                DC_NAME, DC_PATH, DC_NAME, "GetCurrentState", None, None,
                Gio.DBusCallFlags.NONE, 2000, None).unpack()
            modes = {}
            for spec, mode_list, _ in monitors:
                for mode in mode_list:
                    if mode[6].get("is-current"):
                        modes[spec[0]] = (mode[1], mode[2])
            layout = {}
            for x, y, scale, transform, _, specs, _ in logical:
                for spec in specs:
                    w, h = modes[spec[0]]
                    if transform % 2:
                        w, h = h, w
                    if props.get("layout-mode", 1) == 1:
                        w, h = round(w / scale), round(h / scale)
                    layout[_key(spec[0])] = (x, y, w, h)
            self.layout = layout
        except Exception as e:
            self.layout = {}  # logged out: do not keep the old arrangement
            if not self.warned:
                log.warning("cannot read monitor layout (%s); placing monitors "
                            "left to right", e)
                self.warned = True
        return self.layout

    def _place(self, outputs):
        """Return (width, height, [(output, rect)])."""
        layout = self._read_layout()
        if all(_key(o["name"]) in layout for o in outputs):
            placed = [(o, layout[_key(o["name"])]) for o in outputs]
        else:
            placed, x = [], 0
            for o in sorted(outputs, key=lambda o: o["name"]):
                p = o["planes"][0]
                placed.append((o, (x, 0, p["crtc"][2], p["crtc"][3])))
                x += p["crtc"][2]
        width = max(r[0] + r[2] for _, r in placed)
        height = max(r[1] + r[3] for _, r in placed)
        return width, height, placed

    def _compose(self):
        reply, fds = self._request()
        try:
            x11 = reply.get("x11")
            if x11:
                self.pointer = x11.get("cursor")
                w, h, stride = x11["width"], x11["height"], x11["stride"]
                bgrx = np.frombuffer(os.pread(fds[-1], stride * h, 0), np.uint8)
                return swap_red_blue(bgrx.reshape(h, stride // 4, 4)[:, :w])
            outputs = reply["outputs"]
            complete = outputs and all(
                any(p["kind"] == "primary" for p in o["planes"]) for o in outputs)
            if not complete:
                return None  # monitors asleep, or mid page-flip
            if self.renderer is None:
                self.renderer = Renderer(reply["card"], self.modifier)
            width, height, placed = self._place(outputs)
            quads = []
            pointer = None
            for output, (x, y, w, h) in placed:
                primary = output["planes"][0]
                # scale from monitor pixels to desktop coordinates
                kx, ky = w / primary["crtc"][2], h / primary["crtc"][3]
                for plane in output["planes"]:
                    cursor = plane["kind"] == "cursor"
                    cx, cy, cw, ch = plane["crtc"]
                    if cursor:
                        # top-left of the cursor image; the hotspot is not known
                        pointer = (round(x + cx * kx), round(y + cy * ky))
                    quads.append((plane, (x + cx * kx, y + cy * ky, cw * kx, ch * ky),
                                  cursor))
            self.pointer = pointer
            return self.renderer.render(width, height, quads, fds)
        finally:
            for fd in fds:
                os.close(fd)

    def grab(self, max_age=0.005):
        """Return the screen as a read-only HxWx4 RGBA array."""
        with self.lock:
            if self.frame is not None and time.monotonic() - self.stamp < max_age:
                return self.frame
            started = time.monotonic()
            try:
                frame = self._compose()
                self.failure = None
            except Exception as e:
                if self.frame is None:
                    raise
                # Expected while one display server hands over to another: keep
                # the viewer connected and try again on the next frame.
                if str(e) != self.failure:
                    self.failure = str(e)
                    log.warning("capture interrupted: %s", e)
                frame = None
            self.stamp = time.monotonic()
            if frame is None:
                if self.frame is None:
                    raise RuntimeError("nothing on screen to capture "
                                       "(monitor asleep, or helper not root?)")
                # Never leave an old picture up: clicks would land blind.
                if self.stamp - self.good_stamp > 2 and self.frame.any():
                    black = np.zeros_like(self.frame)
                    black.setflags(write=False)
                    self.frame = black
                return self.frame
            self.good_stamp = self.stamp
            frame.setflags(write=False)
            self.frame = frame
            log.debug("capture %.1f ms", (self.stamp - started) * 1000)
            return frame
