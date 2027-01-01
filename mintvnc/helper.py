"""Root helper: exports the framebuffers currently on screen as DMA-BUF fds.

Standalone on purpose (standard library only) and does nothing else. It never
reads network data; it answers one local user over a UNIX socket.
"""
import argparse
import ctypes as C
import glob
import json
import os
import socket
import struct
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import x11grab  # noqa: E402

SOCKET = "/run/mintvnc/capture.sock"
u32, u64, P = C.c_uint32, C.c_uint64, C.POINTER

CAP_UNIVERSAL_PLANES, CAP_ATOMIC = 2, 3
OBJ_CONNECTOR, OBJ_PLANE = 0xC0C0C0C0, 0xEEEEEEEE
FB_MODIFIERS = 1 << 1
CONNECTORS = {1: "VGA", 2: "DVI-I", 3: "DVI-D", 4: "DVI-A", 7: "LVDS", 10: "DP",
              11: "HDMI-A", 12: "HDMI-B", 14: "eDP", 15: "Virtual", 16: "DSI",
              17: "DPI", 20: "USB"}


class Res(C.Structure):
    _fields_ = [("count_fbs", C.c_int), ("fbs", P(u32)),
                ("count_crtcs", C.c_int), ("crtcs", P(u32)),
                ("count_connectors", C.c_int), ("connectors", P(u32))]


class Connector(C.Structure):  # leading fields only
    _fields_ = [("connector_id", u32), ("encoder_id", u32),
                ("connector_type", u32), ("connector_type_id", u32)]


class PlaneRes(C.Structure):
    _fields_ = [("count", u32), ("planes", P(u32))]


class Plane(C.Structure):
    _fields_ = [("count_formats", u32), ("formats", P(u32)), ("plane_id", u32),
                ("crtc_id", u32), ("fb_id", u32)]


class ObjectProps(C.Structure):
    _fields_ = [("count", u32), ("props", P(u32)), ("values", P(u64))]


class Prop(C.Structure):  # leading fields only
    _fields_ = [("prop_id", u32), ("flags", u32), ("name", C.c_char * 32)]


class FB2(C.Structure):
    _fields_ = [("fb_id", u32), ("width", u32), ("height", u32),
                ("pixel_format", u32), ("modifier", u64), ("flags", u32),
                ("handles", u32 * 4), ("pitches", u32 * 4), ("offsets", u32 * 4)]


drm = C.CDLL("libdrm.so.2", use_errno=True)


def _sig(name, restype, *argtypes):
    fn = getattr(drm, name)
    fn.restype, fn.argtypes = restype, list(argtypes)


_sig("drmSetClientCap", C.c_int, C.c_int, u64, u64)
_sig("drmDropMaster", C.c_int, C.c_int)
_sig("drmModeGetResources", P(Res), C.c_int)
_sig("drmModeFreeResources", None, P(Res))
_sig("drmModeGetConnectorCurrent", P(Connector), C.c_int, u32)
_sig("drmModeFreeConnector", None, P(Connector))
_sig("drmModeGetPlaneResources", P(PlaneRes), C.c_int)
_sig("drmModeFreePlaneResources", None, P(PlaneRes))
_sig("drmModeGetPlane", P(Plane), C.c_int, u32)
_sig("drmModeFreePlane", None, P(Plane))
_sig("drmModeObjectGetProperties", P(ObjectProps), C.c_int, u32, u32)
_sig("drmModeFreeObjectProperties", None, P(ObjectProps))
_sig("drmModeGetProperty", P(Prop), C.c_int, u32)
_sig("drmModeFreeProperty", None, P(Prop))
_sig("drmModeGetFB2", P(FB2), C.c_int, u32)
_sig("drmModeFreeFB2", None, P(FB2))
_sig("drmPrimeHandleToFD", C.c_int, C.c_int, u32, u32, P(C.c_int))
_sig("drmCloseBufferHandle", C.c_int, C.c_int, u32)


_names = {}  # (fd, property id) -> name; they never change


def properties(fd, obj, kind):
    out = {}
    res = drm.drmModeObjectGetProperties(fd, obj, kind)
    if not res:
        return out
    for i in range(res.contents.count):
        key = (fd, res.contents.props[i])
        if key not in _names:
            prop = drm.drmModeGetProperty(*key)
            if not prop:
                continue
            _names[key] = prop.contents.name.decode()
            drm.drmModeFreeProperty(prop)
        out[_names[key]] = res.contents.values[i]
    drm.drmModeFreeObjectProperties(res)
    return out


def signed(value):
    return C.c_int32(value & 0xFFFFFFFF).value


def outputs(fd):
    """{crtc_id: connector name} for every lit connector."""
    found = {}
    res = drm.drmModeGetResources(fd)
    if not res:
        return found
    for i in range(res.contents.count_connectors):
        cid = res.contents.connectors[i]
        conn = drm.drmModeGetConnectorCurrent(fd, cid)
        if not conn:
            continue
        c = conn.contents
        name = f"{CONNECTORS.get(c.connector_type, 'Unknown')}-{c.connector_type_id}"
        drm.drmModeFreeConnector(conn)
        crtc = properties(fd, cid, OBJ_CONNECTOR).get("CRTC_ID", 0)
        if crtc:
            found[crtc] = name
    drm.drmModeFreeResources(res)
    return found


def export_fb(fd, fb_id, fds):
    """Describe a framebuffer and append its DMA-BUF fds to fds."""
    ptr = drm.drmModeGetFB2(fd, fb_id)
    if not ptr:
        return None
    fb = ptr.contents
    exported = {}
    layers = []
    try:
        for i in range(4):
            handle = fb.handles[i]
            if not handle:
                break
            if handle not in exported:
                out = C.c_int(-1)
                if drm.drmPrimeHandleToFD(fd, handle, os.O_CLOEXEC, C.byref(out)):
                    return None
                exported[handle] = len(fds)
                fds.append(out.value)
            layers.append([exported[handle], fb.offsets[i], fb.pitches[i]])
        if not layers:
            return None
        return {"width": fb.width, "height": fb.height,
                "fourcc": fb.pixel_format,
                "modifier": fb.modifier if fb.flags & FB_MODIFIERS else None,
                "layers": layers}
    finally:
        for i in range(4):
            if fb.handles[i]:
                exported.setdefault(fb.handles[i], None)
        for handle in exported:
            drm.drmCloseBufferHandle(fd, handle)
        drm.drmModeFreeFB2(ptr)


class Card:
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        drm.drmDropMaster(self.fd)  # never hold master; that belongs to Cinnamon
        drm.drmSetClientCap(self.fd, CAP_UNIVERSAL_PLANES, 1)
        drm.drmSetClientCap(self.fd, CAP_ATOMIC, 1)

    def snapshot(self, fds):
        names = outputs(self.fd)
        result = {crtc: {"name": name, "planes": []} for crtc, name in names.items()}
        res = drm.drmModeGetPlaneResources(self.fd)
        if not res:
            return []
        for i in range(res.contents.count):
            pid = res.contents.planes[i]
            ptr = drm.drmModeGetPlane(self.fd, pid)
            if not ptr:
                continue
            crtc, fb_id = ptr.contents.crtc_id, ptr.contents.fb_id
            drm.drmModeFreePlane(ptr)
            if not fb_id or crtc not in result:
                continue
            props = properties(self.fd, pid, OBJ_PLANE)
            kind = {1: "primary", 2: "cursor"}.get(props.get("type"))
            if not kind:
                continue
            info = export_fb(self.fd, fb_id, fds)
            if not info:
                continue
            info.update(
                kind=kind,
                rotation=props.get("rotation", 1),
                crtc=[signed(props.get("CRTC_X", 0)), signed(props.get("CRTC_Y", 0)),
                      props.get("CRTC_W", info["width"]),
                      props.get("CRTC_H", info["height"])],
                src=[props.get("SRC_X", 0) / 65536, props.get("SRC_Y", 0) / 65536,
                     props.get("SRC_W", info["width"] << 16) / 65536,
                     props.get("SRC_H", info["height"] << 16) / 65536])
            result[crtc]["planes"].append(info)
        drm.drmModeFreePlaneResources(res)
        for output in result.values():
            output["planes"].sort(key=lambda p: p["kind"] == "cursor")
        return list(result.values())


def pick_card(cards):
    """The card driving the most monitors."""
    if len(cards) == 1:
        return next(iter(cards))
    return max(cards, key=lambda c: len(outputs(c.fd)), default=None)


def publish_modeset():
    """Let the settings window see nvidia-drm's modeset, which only root can."""
    try:
        with open("/sys/module/nvidia_drm/parameters/modeset") as f:
            value = f.read().strip()
    except FileNotFoundError:
        if not os.path.exists("/sys/module/nvidia"):
            return
        value = "N"
    path = os.path.join(os.path.dirname(SOCKET), "modeset")
    try:
        with open(path) as f:
            if f.read() == value:
                return
    except FileNotFoundError:
        pass
    with open(path, "w") as f:
        os.fchmod(f.fileno(), 0o644)
        f.write(value)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uid", type=int, required=True)
    args = ap.parse_args()

    os.makedirs(os.path.dirname(SOCKET), mode=0o755, exist_ok=True)
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    old = os.umask(0o177)
    server.bind(SOCKET)
    os.umask(old)
    os.chown(SOCKET, args.uid, -1)
    server.listen(4)
    publish_modeset()

    cards = {}
    while True:
        conn, _ = server.accept()
        with conn:
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", creds)[1] not in (0, args.uid):
                continue
            # One request per connection, so a stuck client cannot block others.
            conn.settimeout(2)
            fds = []
            try:
                if not conn.recv(1):
                    continue
                publish_modeset()  # the driver may load after the helper
                for path in glob.glob("/dev/dri/card*"):
                    if path not in cards:
                        cards[path] = Card(path)
                card = pick_card(cards.values())
                reply = {"card": card.path if card else None,
                         "outputs": card.snapshot(fds) if card else []}
                # No framebuffer: try the login screen's X server instead.
                if not any(p["kind"] == "primary"
                           for o in reply["outputs"] for p in o["planes"]):
                    reply["x11"] = x11grab.grab(fds)
                else:
                    x11grab.stop()
                socket.send_fds(conn, [json.dumps(reply).encode()], fds)
            except Exception as e:  # one bad request must not stop the helper
                print(f"capture request failed: {e!r}", flush=True)
            finally:
                for fd in fds:
                    os.close(fd)


if __name__ == "__main__":
    main()
