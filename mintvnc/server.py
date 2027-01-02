"""Minimal RFB (VNC) server: optional VNC password, Raw and ZRLE encodings."""
import logging
import os
import socket
import struct
import threading
import time
import zlib

import numpy as np

from . import auth, pixels
from .clipboard import LIMIT as CLIPBOARD_LIMIT, clipboard
from .redraw import redraws

log = logging.getLogger("mintvnc")

ENC_RAW = 0
ENC_ZRLE = 16
ENC_DESKTOP_SIZE = -223
ENC_POINTER_POS = -232
ENC_CURSOR = -239
ENC_EXT_CLIPBOARD = 0xC0A1E5CE - (1 << 32)  # UTF-8 clipboard
# flags of the extended clipboard messages
CLIP_TEXT = 1
CLIP_CAPS, CLIP_REQUEST, CLIP_PEEK = 1 << 24, 1 << 25, 1 << 26
CLIP_NOTIFY, CLIP_PROVIDE = 1 << 27, 1 << 28
TILE = 64


class Client:
    def __init__(self, sock, addr, capturer, device, fps):
        self.interval = 1 / fps
        self.next_frame = 0.0
        self.sock = sock
        self.addr = addr
        self.capturer = capturer
        self.device = device
        self.cond = threading.Condition()
        self.requested = False
        self.full = True
        self.closed = False
        self.encodings = set()
        self.fmt = pixels.DEFAULT
        self.fmt_changed = False
        self.width = self.height = 0
        self.held = {}
        self.buttons = 0
        self.buttons_down = {}
        self.cursor_hidden = False
        self.position_sent = False
        self.zlib = zlib.compressobj(1)
        self.send_lock = threading.Lock()  # three threads send messages

    def recv(self, n):
        data = bytearray()
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("client disconnected")
            data += chunk
        return bytes(data)

    def send(self, data):
        with self.send_lock:
            self.sock.sendall(data)

    def send_ext_clipboard(self, flags, data=b""):
        body = struct.pack(">I", flags) + data
        self.send(struct.pack(">B3xi", 3, -len(body)) + body)

    def send_clipboard(self, text):
        """Give the viewer what was copied on the desktop."""
        try:
            if ENC_EXT_CLIPBOARD in self.encodings:
                # Bare "\n" and no closing NUL, unlike the specification: some
                # viewers keep a "\r" or the NUL as part of the pasted text.
                raw = text.encode("utf-8", "replace")
                self.send_ext_clipboard(
                    CLIP_PROVIDE | CLIP_TEXT,
                    zlib.compress(struct.pack(">I", len(raw)) + raw))
            else:
                raw = text.encode("latin-1", "replace")
                self.send(struct.pack(">B3xI", 3, len(raw)) + raw)
        except OSError:
            pass  # the viewer is going away; its own threads notice

    def receive_clipboard(self):
        length = struct.unpack(">3xi", self.recv(7))[0]
        if abs(length) > 16 * 1024 * 1024:
            raise ConnectionError("clipboard message too large")
        data = self.recv(abs(length))
        if length >= 0:                          # the original, Latin-1 only
            clipboard.set(data.decode("latin-1").replace("\r\n", "\n"))
            return
        if len(data) < 4:
            raise ValueError("short clipboard message")
        flags = struct.unpack(">I", data[:4])[0]
        if flags & CLIP_CAPS or not flags & CLIP_TEXT:
            return
        if flags & CLIP_PROVIDE:
            try:
                # a size and the text; never unpack more than that may be
                raw = zlib.decompressobj().decompress(data[4:], CLIPBOARD_LIMIT + 5)
            except zlib.error as e:
                raise ValueError(f"bad clipboard data: {e}")
            if len(raw) < 4 or struct.unpack(">I", raw[:4])[0] > len(raw) - 4:
                return  # cut short: too large
            raw = raw[4:4 + struct.unpack(">I", raw[:4])[0]].rstrip(b"\0")
            clipboard.set(raw.decode("utf-8", "replace").replace("\r\n", "\n"))
        elif flags & CLIP_NOTIFY:
            self.send_ext_clipboard(CLIP_REQUEST | CLIP_TEXT)
        elif flags & CLIP_PEEK:
            self.send_ext_clipboard(CLIP_NOTIFY | CLIP_TEXT)
        elif flags & CLIP_REQUEST:
            text = clipboard.current()
            if text:
                self.send_clipboard(text)

    def handshake(self):
        self.sock.sendall(b"RFB 003.008\n")
        version = self.recv(12)
        if not version.startswith(b"RFB 003."):
            raise ConnectionError("not a VNC client")
        minor = int(version[8:11])
        password = auth.load()
        security = 1 if password is None else 2      # None or VNC password
        if minor >= 7:
            self.sock.sendall(bytes([1, security]))  # offer exactly one type
            if self.recv(1) != bytes([security]):
                raise ConnectionError("client refused the security type")
        else:
            self.sock.sendall(struct.pack(">I", security))  # 3.3: server dictates
        if password is not None:
            challenge = os.urandom(16)
            self.sock.sendall(challenge)
            if not auth.check(password, challenge, self.recv(16)):
                reason = b"Wrong password"
                self.sock.sendall(struct.pack(">I", 1) + (
                    struct.pack(">I", len(reason)) + reason if minor >= 8 else b""))
                raise ConnectionError("wrong password")
        if password is not None or minor >= 8:
            self.sock.sendall(struct.pack(">I", 0))  # SecurityResult: OK
        self.recv(1)                                 # ClientInit (shared flag)

        frame = self.capturer.grab()
        self.height, self.width = frame.shape[:2]
        name = socket.gethostname().encode()
        self.sock.sendall(struct.pack(">HH", self.width, self.height)
                          + pixels.DEFAULT.pack()
                          + struct.pack(">I", len(name)) + name)

    def run(self):
        writer = None
        counted = False
        try:
            self.sock.settimeout(60)  # time to type a password
            self.handshake()
            redraws.connect()  # only for viewers that got past the password
            counted = True
            self.sock.settimeout(None)
            clipboard.add(self)
            writer = threading.Thread(target=self.write_loop, daemon=True)
            writer.start()
            self.read_loop()
        except (OSError, ConnectionError, ValueError) as e:
            log.info("%s: %s", self.addr, e)
        except Exception:
            log.exception("%s: client error", self.addr)
        finally:
            if counted:
                redraws.disconnect()
            clipboard.remove(self)
            self.close()
            self.device.release(self.held, self.buttons_down)
            if writer:
                writer.join(timeout=2)
            self.sock.close()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def read_loop(self):
        while True:
            kind = self.recv(1)[0]
            if kind == 0:                              # SetPixelFormat
                fmt = pixels.PixelFormat.unpack(self.recv(19)[3:])
                log.info("%s: viewer pixel format %d bpp, shifts r%d g%d b%d",
                         self.addr, fmt.bpp, fmt.rshift, fmt.gshift, fmt.bshift)
                with self.cond:
                    self.fmt = fmt
                    self.fmt_changed = True
                    self.full = True
            elif kind == 2:                            # SetEncodings
                _, count = struct.unpack(">BH", self.recv(3))
                encodings = set(struct.unpack(f">{count}i", self.recv(4 * count)))
                first = (ENC_EXT_CLIPBOARD in encodings
                         and ENC_EXT_CLIPBOARD not in self.encodings)
                with self.cond:
                    self.encodings = encodings
                if first:  # what we can do, and the largest text we take
                    self.send_ext_clipboard(
                        CLIP_CAPS | CLIP_REQUEST | CLIP_PEEK | CLIP_NOTIFY
                        | CLIP_PROVIDE | CLIP_TEXT,
                        struct.pack(">I", CLIPBOARD_LIMIT))
            elif kind == 3:                            # FramebufferUpdateRequest
                incremental = struct.unpack(">BHHHH", self.recv(9))[0]
                with self.cond:
                    self.requested = True
                    if not incremental:
                        self.full = True
                    self.cond.notify_all()
            elif kind == 4:                            # KeyEvent
                down, keysym = struct.unpack(">B2xI", self.recv(7))
                self.device.key(keysym, bool(down), self.held)
            elif kind == 5:                            # PointerEvent
                mask, x, y = struct.unpack(">BHH", self.recv(5))
                self.device.pointer_event(x, y, self.width, self.height,
                                          mask, self.buttons, self.buttons_down)
                self.buttons = mask
            elif kind == 6:                            # ClientCutText
                self.receive_clipboard()
            else:
                raise ConnectionError(f"unsupported message type {kind}")

    def write_loop(self):
        previous = None
        try:
            while True:
                with self.cond:
                    self.cond.wait_for(lambda: self.requested or self.closed)
                    if self.closed:
                        return
                    fmt, full, encodings = self.fmt, self.full, self.encodings
                    self.full = False  # a request made from now on is kept
                    if self.fmt_changed:
                        self.fmt_changed = False
                        previous = None

                # at most --fps frames per second
                time.sleep(max(0.0, self.next_frame - time.monotonic()))
                started = time.monotonic()
                self.next_frame = started + self.interval

                frame = self.capturer.grab()
                height, width = frame.shape[:2]
                if ENC_CURSOR in encodings and not self.cursor_hidden:
                    self.hide_viewer_cursor(fmt)
                    self.cursor_hidden = True
                if ENC_POINTER_POS in encodings and not self.position_sent:
                    self.send_pointer_position(width, height)
                    self.position_sent = True
                resized = (width, height) != (self.width, self.height)
                if resized:
                    if ENC_DESKTOP_SIZE not in encodings:
                        log.info("%s: screen size changed, please reconnect", self.addr)
                        self.close()
                        return
                    self.width, self.height = width, height
                    previous = None
                    with self.cond:
                        self.requested = False
                        self.full = True
                    self.send(struct.pack(">BxHHHHHi", 0, 1, 0, 0,
                                                  width, height, ENC_DESKTOP_SIZE))
                    continue

                if full or previous is None:
                    rects = [(0, 0, width, height)]
                else:
                    rects = dirty_rects(previous, frame)
                if not rects:
                    continue

                with self.cond:
                    self.requested = False
                self.send_update(frame, rects, fmt, ENC_ZRLE in encodings)
                previous = frame
                log.debug("update %.1f ms (capture, compare, send)",
                          (time.monotonic() - started) * 1000)
        except (OSError, ConnectionError) as e:
            log.info("%s: %s", self.addr, e)
            self.close()
        except Exception:
            log.exception("%s: update failed", self.addr)
            self.close()

    def hide_viewer_cursor(self, fmt):
        """The pointer is already in the picture, so give the viewer an invisible
        1x1 shape to draw instead of its own."""
        self.send(struct.pack(">BxHHHHHi", 0, 1, 0, 0, 1, 1, ENC_CURSOR)
                          + bytes(fmt.bpp // 8)   # one pixel
                          + b"\x00")              # mask: transparent

    def send_pointer_position(self, width, height):
        """Start the viewer's pointer where ours is, not at 0,0."""
        position = self.capturer.pointer or self.device.position
        if position is None:
            return
        x = max(0, min(width - 1, position[0]))
        y = max(0, min(height - 1, position[1]))
        self.send(struct.pack(">BxHHHHHi", 0, 1, x, y, 0, 0, ENC_POINTER_POS))

    def send_update(self, frame, rects, fmt, use_zrle):
        out = [struct.pack(">BxH", 0, len(rects))]
        for x, y, w, h in rects:
            raw = fmt.convert(frame[y:y + h, x:x + w])
            encoding = ENC_ZRLE if use_zrle else ENC_RAW
            out.append(struct.pack(">HHHHi", x, y, w, h, encoding))
            if use_zrle:
                data = self.zlib.compress(zrle_tiles(raw, fmt))
                data += self.zlib.flush(zlib.Z_SYNC_FLUSH)
                out.append(struct.pack(">I", len(data)))
                out.append(data)
            else:
                out.append(raw.tobytes())
        self.send(b"".join(out))


def zrle_tiles(raw, fmt):
    """raw is HxWxbytes-per-pixel. Each tile is sent solid (1) or uncompressed (0)."""
    raw = raw[:, :, fmt.cpixel]
    parts = []
    for y in range(0, raw.shape[0], TILE):
        for x in range(0, raw.shape[1], TILE):
            tile = raw[y:y + TILE, x:x + TILE]
            if (tile == tile[0, 0]).all():
                parts.append(b"\x01" + tile[0, 0].tobytes())
            else:
                parts.append(b"\x00" + tile.tobytes())
    return b"".join(parts)


def dirty_rects(old, new):
    """Changed 64x64 tiles, with horizontal neighbours merged."""
    # compare whole pixels as one 32-bit word each: far faster than per channel
    diff = old.view(np.uint32)[:, :, 0] != new.view(np.uint32)[:, :, 0]
    height, width = diff.shape
    grid = np.logical_or.reduceat(diff, np.arange(0, height, TILE), axis=0)
    grid = np.logical_or.reduceat(grid, np.arange(0, width, TILE), axis=1)
    rects = []
    for row, line in enumerate(grid):
        col = 0
        while col < len(line):
            if not line[col]:
                col += 1
                continue
            start = col
            while col < len(line) and line[col]:
                col += 1
            x, y = start * TILE, row * TILE
            rects.append((x, y, min(col * TILE, width) - x, min(TILE, height - y)))
    return rects


def serve(host, port, capturer, device, fps):
    with socket.create_server((host, port)) as listener:
        while True:
            sock, addr = listener.accept()
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            log.info("%s: connected", addr[0])
            client = Client(sock, addr[0], capturer, device, fps)
            threading.Thread(target=client.run, daemon=True).start()
