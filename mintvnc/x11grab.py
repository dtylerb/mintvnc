"""X11 capture for the root helper, used where there is no KMS framebuffer to
read: NVIDIA on Xorg, both the login screen and X11 sessions. Standard library only.

A long-running child process keeps the X connection and the composed picture.
Each frame it re-reads only the horizontal bands that XDamage reports, plus a few
in rotation, since damage reports are not reliable with every driver.
"""
import ctypes as C
import glob
import json
import mmap
import os
import select
import signal
import socket
import time

vp, ul = C.c_void_p, C.c_ulong
BAND = 64      # rows per band
SWEEP = 3      # bands re-read every frame whether or not damage was reported
ALL_PLANES = ul(-1).value
ZPIXMAP = 2
SETTLE = 0.004  # pause before reading a changed band again
TRIES = 2       # re-reads within one frame
PATIENCE = 3    # frames a band may keep changing before it is shown anyway


class XImage(C.Structure):  # leading fields only
    _fields_ = [("width", C.c_int), ("height", C.c_int), ("xoffset", C.c_int),
                ("format", C.c_int), ("data", vp), ("byte_order", C.c_int),
                ("bitmap_unit", C.c_int), ("bitmap_bit_order", C.c_int),
                ("bitmap_pad", C.c_int), ("depth", C.c_int),
                ("bytes_per_line", C.c_int), ("bits_per_pixel", C.c_int)]


class CursorImage(C.Structure):  # XFixesCursorImage
    _fields_ = [("x", C.c_short), ("y", C.c_short),
                ("width", C.c_ushort), ("height", C.c_ushort),
                ("xhot", C.c_ushort), ("yhot", C.c_ushort),
                ("serial", ul), ("pixels", C.POINTER(ul))]


class ShmInfo(C.Structure):  # XShmSegmentInfo
    _fields_ = [("shmseg", ul), ("shmid", C.c_int), ("shmaddr", vp),
                ("readOnly", C.c_int)]


class XRectangle(C.Structure):
    _fields_ = [("x", C.c_short), ("y", C.c_short),
                ("width", C.c_ushort), ("height", C.c_ushort)]


ERROR_HANDLER = C.CFUNCTYPE(C.c_int, vp, vp)
_errors = []


def _on_error(display, event):
    _errors.append(True)
    return 0


_error_handler = ERROR_HANDLER(_on_error)


def _bind(lib, name, restype, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = restype, list(args)
    return fn


def _load():
    x = C.CDLL("libX11.so.6")
    fixes = C.CDLL("libXfixes.so.3")
    i, u, p = C.c_int, C.c_uint, C.POINTER
    _bind(x, "XOpenDisplay", vp, C.c_char_p)
    _bind(x, "XCloseDisplay", i, vp)
    _bind(x, "XDefaultScreen", i, vp)
    _bind(x, "XDefaultVisual", vp, vp, i)
    _bind(x, "XDefaultDepth", i, vp, i)
    _bind(x, "XDefaultRootWindow", ul, vp)
    _bind(x, "XGetGeometry", i, vp, ul, p(ul), p(i), p(i), p(u), p(u), p(u), p(u))
    _bind(x, "XGetImage", p(XImage), vp, ul, i, i, u, u, ul, i)
    _bind(x, "XSetErrorHandler", vp, ERROR_HANDLER)
    _bind(x, "XSync", i, vp, i)
    _bind(x, "XPending", i, vp)
    _bind(x, "XNextEvent", i, vp, vp)
    _bind(x, "XFree", i, vp)
    _bind(fixes, "XFixesGetCursorImage", p(CursorImage), vp)
    _bind(fixes, "XFixesCreateRegion", ul, vp, vp, i)
    _bind(fixes, "XFixesFetchRegion", p(XRectangle), vp, ul, p(i))
    x.XSetErrorHandler(_error_handler)
    return x, fixes


def _geometry(x11, display, root):
    other, x, y = ul(), C.c_int(), C.c_int()
    w, h, border, depth = C.c_uint(), C.c_uint(), C.c_uint(), C.c_uint()
    x11.XGetGeometry(display, root, C.byref(other), C.byref(x), C.byref(y),
                     C.byref(w), C.byref(h), C.byref(border), C.byref(depth))
    return w.value, h.value


class Screen:
    """One X display and the composed BGRX picture of it, kept in a memfd."""

    def __init__(self, x11, fixes, display, memfd):
        self.x11, self.fixes, self.display = x11, fixes, display
        self.root = x11.XDefaultRootWindow(display)
        self.width, self.height = _geometry(x11, display, self.root)
        self.stride = self.width * 4
        os.ftruncate(memfd, self.stride * self.height)
        self.map = mmap.mmap(memfd, self.stride * self.height)
        self.pixels = (C.c_ubyte * (self.stride * self.height)).from_buffer(self.map)
        self.address = C.addressof(self.pixels)
        self.band = min(BAND, self.height)
        self.bands = (self.height + self.band - 1) // self.band
        self.next_sweep = 0
        self.first = True
        self.held = {}  # band -> frames it has been kept back
        self.saved = []  # (offset, bytes) under the pointer drawn last time
        self.shm = self._init_shm()
        self.damage = self._init_damage()

    def _init_shm(self):
        """One shared-memory image a band high, or None to use XGetImage."""
        try:
            ext = C.CDLL("libXext.so.6")
            libc = C.CDLL(None)
            _bind(ext, "XShmQueryExtension", C.c_int, vp)
            _bind(ext, "XShmCreateImage", C.POINTER(XImage), vp, vp, C.c_uint,
                  C.c_int, vp, C.POINTER(ShmInfo), C.c_uint, C.c_uint)
            _bind(ext, "XShmAttach", C.c_int, vp, C.POINTER(ShmInfo))
            _bind(ext, "XShmGetImage", C.c_int, vp, ul, C.POINTER(XImage),
                  C.c_int, C.c_int, ul)
            _bind(libc, "shmget", C.c_int, C.c_int, C.c_size_t, C.c_int)
            _bind(libc, "shmat", vp, C.c_int, vp, C.c_int)
            _bind(libc, "shmctl", C.c_int, C.c_int, C.c_int, vp)
            if not ext.XShmQueryExtension(self.display):
                return None
            screen = self.x11.XDefaultScreen(self.display)
            info = ShmInfo()
            image = ext.XShmCreateImage(
                self.display, self.x11.XDefaultVisual(self.display, screen),
                self.x11.XDefaultDepth(self.display, screen), ZPIXMAP, None,
                C.byref(info), self.width, self.band)
            if not image or image.contents.bytes_per_line != self.stride:
                return None
            # IPC_PRIVATE, IPC_CREAT | 0600; the X server runs as root too
            info.shmid = libc.shmget(0, self.stride * self.band, 0o1600)
            if info.shmid < 0:
                return None
            info.shmaddr = libc.shmat(info.shmid, None, 0)
            attached = info.shmaddr not in (None, vp(-1).value)
            if attached:
                image.contents.data = info.shmaddr
                del _errors[:]
                ext.XShmAttach(self.display, C.byref(info))
                self.x11.XSync(self.display, 0)
                attached = not _errors
            libc.shmctl(info.shmid, 0, None)  # IPC_RMID: freed when we exit
            return (ext, image, info) if attached else None
        except (OSError, AttributeError):
            return None

    def _init_damage(self):
        try:
            lib = C.CDLL("libXdamage.so.1")
            _bind(lib, "XDamageQueryExtension", C.c_int, vp, C.POINTER(C.c_int),
                  C.POINTER(C.c_int))
            _bind(lib, "XDamageCreate", ul, vp, ul, C.c_int)
            _bind(lib, "XDamageSubtract", None, vp, ul, ul, ul)
            event, error = C.c_int(), C.c_int()
            if not lib.XDamageQueryExtension(self.display, C.byref(event),
                                             C.byref(error)):
                return None
            handle = lib.XDamageCreate(self.display, self.root, 3)  # NonEmpty
            region = self.fixes.XFixesCreateRegion(self.display, None, 0)
            return lib, handle, region
        except (OSError, AttributeError):
            return None

    def _damaged_bands(self):
        if not self.damage:
            return set(range(self.bands))
        lib, handle, region = self.damage
        event = (C.c_long * 24)()  # sizeof(XEvent)
        while self.x11.XPending(self.display):
            self.x11.XNextEvent(self.display, event)
        lib.XDamageSubtract(self.display, handle, 0, region)
        count = C.c_int()
        rects = self.fixes.XFixesFetchRegion(self.display, region, C.byref(count))
        found = set()
        for n in range(count.value if rects else 0):
            r = rects[n]
            top, bottom = max(0, r.y), min(self.height, r.y + r.height)
            if bottom > top:
                found.update(range(top // self.band, (bottom - 1) // self.band + 1))
        if rects:
            self.x11.XFree(rects)
        return found

    def _fetch(self, y):
        """The band starting at row y as bytes, or None."""
        size = self.stride * self.band
        if self.shm:
            ext, image, _ = self.shm
            if not ext.XShmGetImage(self.display, self.root, image, 0, y, ALL_PLANES):
                return None
            return C.string_at(image.contents.data, size)
        image = self.x11.XGetImage(self.display, self.root, 0, y, self.width,
                                   self.band, ALL_PLANES, ZPIXMAP)
        if not image:
            return None
        info = image.contents
        data = None
        if info.bytes_per_line == self.stride:
            data = C.string_at(info.data, size)
        self.x11.XFree(info.data)
        self.x11.XFree(image)
        return data

    def _top(self, index):
        # the last band overlaps the one above rather than running off the screen
        return min(index * self.band, self.height - self.band)

    def _show(self, index, data):
        start = self._top(index) * self.stride
        self.map[start:start + len(data)] = data
        self.held.pop(index, None)

    def _read_bands(self, wanted, confirm):
        """A read can catch the screen half painted, so a band that changed is
        shown only once two reads in a row agree."""
        pending = {}  # index -> latest unconfirmed read
        for index in sorted(wanted):
            data = self._fetch(self._top(index))
            if data is None:
                continue
            start = self._top(index) * self.stride
            if not confirm or self.map[start:start + len(data)] == data:
                self._show(index, data)
            else:
                pending[index] = data
        for _ in range(TRIES):
            if not pending:
                return
            time.sleep(SETTLE)
            for index, previous in list(pending.items()):
                data = self._fetch(self._top(index))
                if data == previous:
                    self._show(index, pending.pop(index))
                elif data is not None:
                    pending[index] = data
        # Still changing. Keep the old picture for now, but not for ever:
        # video never holds still.
        for index, data in pending.items():
            self.held[index] = self.held.get(index, 0) + 1
            if self.held[index] >= PATIENCE:
                self._show(index, data)

    def _draw_cursor(self):
        """Blend the pointer into the picture, remembering what it covered.
        Returns the pointer position, or None."""
        ptr = self.fixes.XFixesGetCursorImage(self.display)
        if not ptr:
            return None
        c = ptr.contents
        position = [c.x, c.y]
        left, top = c.x - c.xhot, c.y - c.yhot
        x0, x1 = max(0, left), min(self.width, left + c.width)
        y0, y1 = max(0, top), min(self.height, top + c.height)
        pixels = self.pixels
        for y in range(y0, y1) if x1 > x0 else ():
            start = y * self.stride + x0 * 4
            self.saved.append((start, self.map[start:start + (x1 - x0) * 4]))
            for x in range(x0, x1):
                argb = c.pixels[(y - top) * c.width + x - left] & 0xFFFFFFFF
                alpha = argb >> 24
                if not alpha:
                    continue
                at = y * self.stride + x * 4
                for i, shift in enumerate((0, 8, 16)):  # premultiplied
                    value = ((argb >> shift) & 0xFF) + pixels[at + i] * (255 - alpha) // 255
                    pixels[at + i] = min(255, value)
        self.x11.XFree(ptr)
        return position

    def frame(self):
        """Bring the picture up to date. None if the screen changed size."""
        if _geometry(self.x11, self.display, self.root) != (self.width, self.height):
            return None
        # take the old pointer out first, so no copy of it can stay behind
        for start, data in self.saved:
            self.map[start:start + len(data)] = data
        self.saved = []
        confirm = not self.first
        wanted = self._damaged_bands() | set(self.held)
        if self.first:
            self.first = False
            wanted = set(range(self.bands))
        for _ in range(SWEEP):
            wanted.add(self.next_sweep)
            self.next_sweep = (self.next_sweep + 1) % self.bands
        self._read_bands(wanted, confirm)
        return {"width": self.width, "height": self.height, "stride": self.stride,
                "cursor": self._draw_cursor()}


def _open(memfd):
    x11, fixes = _load()
    for cookie in sorted(glob.glob("/var/run/lightdm/root/:*")):
        os.environ["XAUTHORITY"] = cookie
        display = x11.XOpenDisplay(os.path.basename(cookie).encode())
        if not display:
            continue
        screen = x11.XDefaultScreen(display)
        if x11.XDefaultDepth(display, screen) in (24, 32):
            return Screen(x11, fixes, display, memfd)
        x11.XCloseDisplay(display)
    return None


def _serve(sock, memfd):
    """The child: one reply per request until the helper or the X server goes."""
    screen = None
    while sock.recv(1):
        signal.alarm(3)  # a dying X server can also just hang
        screen = screen or _open(memfd)
        info = screen.frame() if screen else None
        sock.send(json.dumps(info).encode())
        signal.alarm(0)
        if info is None:
            return  # start afresh next time


_worker = None  # (pid, socket, memfd)


def _start():
    memfd = os.memfd_create("mintvnc-x11")
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    pid = os.fork()
    if pid == 0:
        try:
            # drop the helper's sockets and device files
            for name in os.listdir("/proc/self/fd"):
                fd = int(name)
                if fd > 2 and fd not in (memfd, theirs.fileno()):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            _serve(theirs, memfd)
        except Exception as e:
            print(f"X11 capture failed: {e!r}", flush=True)
        finally:
            os._exit(0)
    theirs.close()
    return pid, ours, memfd


def stop():
    global _worker
    if not _worker:
        return
    pid, sock, memfd = _worker
    _worker = None
    sock.close()
    os.close(memfd)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    os.waitpid(pid, 0)


def grab(fds):
    """Update the X picture and append its memfd (BGRX) to fds. None if there is
    no X screen.

    The work is in a child process: Xlib calls exit() when the server goes away,
    as the greeter's does at every login, and that must not take the helper along.
    """
    global _worker
    if not glob.glob("/var/run/lightdm/root/:*"):
        return None
    for _ in range(2):  # once more with a fresh child if the old one is gone
        _worker = _worker or _start()
        _, sock, memfd = _worker
        try:
            sock.send(b"f")
            data = sock.recv(4096) if select.select([sock], [], [], 4)[0] else b""
        except OSError:
            data = b""
        info = json.loads(data) if data else None
        if info:
            fds.append(os.dup(memfd))
            return info
        stop()
    return None
