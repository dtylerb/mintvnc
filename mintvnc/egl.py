"""Turns DMA-BUF framebuffers (any GPU tiling) into an RGBA array using EGL/GLES2."""
import ctypes as C
import logging
import os

import numpy as np

log = logging.getLogger("mintvnc")

vp, i32, u32, f32 = C.c_void_p, C.c_int32, C.c_uint32, C.c_float

egl = C.CDLL("libEGL.so.1")
gl = C.CDLL("libGLESv2.so.2")


def _sig(lib, name, restype, *argtypes):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = restype, list(argtypes)


_sig(egl, "eglGetProcAddress", vp, C.c_char_p)
_sig(egl, "eglGetError", i32)
_sig(egl, "eglInitialize", u32, vp, vp, vp)
_sig(egl, "eglBindAPI", u32, u32)
_sig(egl, "eglCreateContext", vp, vp, vp, vp, C.POINTER(i32))
_sig(egl, "eglMakeCurrent", u32, vp, vp, vp, vp)

_sig(gl, "glGetString", C.c_char_p, u32)
_sig(gl, "glCreateShader", u32, u32)
_sig(gl, "glShaderSource", None, u32, i32, C.POINTER(C.c_char_p), vp)
_sig(gl, "glCompileShader", None, u32)
_sig(gl, "glGetShaderiv", None, u32, u32, C.POINTER(i32))
_sig(gl, "glCreateProgram", u32)
_sig(gl, "glAttachShader", None, u32, u32)
_sig(gl, "glBindAttribLocation", None, u32, u32, C.c_char_p)
_sig(gl, "glLinkProgram", None, u32)
_sig(gl, "glGetProgramiv", None, u32, u32, C.POINTER(i32))
_sig(gl, "glUseProgram", None, u32)
_sig(gl, "glGenTextures", None, i32, C.POINTER(u32))
_sig(gl, "glDeleteTextures", None, i32, C.POINTER(u32))
_sig(gl, "glBindTexture", None, u32, u32)
_sig(gl, "glTexParameteri", None, u32, u32, i32)
_sig(gl, "glTexImage2D", None, u32, i32, i32, i32, i32, i32, u32, u32, vp)
_sig(gl, "glGenFramebuffers", None, i32, C.POINTER(u32))
_sig(gl, "glBindFramebuffer", None, u32, u32)
_sig(gl, "glFramebufferTexture2D", None, u32, u32, u32, u32, i32)
_sig(gl, "glCheckFramebufferStatus", u32, u32)
_sig(gl, "glViewport", None, i32, i32, i32, i32)
_sig(gl, "glClearColor", None, f32, f32, f32, f32)
_sig(gl, "glClear", None, u32)
_sig(gl, "glEnable", None, u32)
_sig(gl, "glDisable", None, u32)
_sig(gl, "glBlendFunc", None, u32, u32)
_sig(gl, "glVertexAttribPointer", None, u32, i32, u32, C.c_uint8, i32, vp)
_sig(gl, "glEnableVertexAttribArray", None, u32)
_sig(gl, "glDrawArrays", None, u32, i32, i32)
_sig(gl, "glPixelStorei", None, u32, i32)
_sig(gl, "glReadPixels", None, i32, i32, i32, i32, u32, u32, vp)
_sig(gl, "glFinish", None)

TEX_2D, TEX_EXTERNAL, FRAMEBUFFER = 0x0DE1, 0x8D65, 0x8D40
NONE = 0x3038

VERTEX = b"""
attribute vec2 pos;
attribute vec2 uv;
varying vec2 v;
void main() { v = uv; gl_Position = vec4(pos, 0.0, 1.0); }
"""
FRAGMENT = b"""
#extension GL_OES_EGL_image_external : require
precision highp float;
uniform samplerExternalOES tex;
varying vec2 v;
void main() { gl_FragColor = texture2D(tex, v); }
"""

# (fd, offset, pitch, modifier_lo, modifier_hi) attribute names per DMA-BUF plane
PLANE_ATTRS = [(0x3272, 0x3273, 0x3274, 0x3443, 0x3444),
               (0x3275, 0x3276, 0x3277, 0x3445, 0x3446),
               (0x3278, 0x3279, 0x327A, 0x3447, 0x3448),
               (0x3440, 0x3441, 0x3442, 0x3449, 0x344A)]


def _proc(name, restype, *argtypes):
    address = egl.eglGetProcAddress(name.encode())
    if not address:
        raise RuntimeError(f"EGL driver lacks {name}")
    return C.CFUNCTYPE(restype, *argtypes)(address)


class Renderer:
    """Callers must serialise access; the context is bound per call."""

    def __init__(self, card_path, forced_modifier=None):
        self.forced_modifier = forced_modifier
        self.seen = set()
        self.guesses = {}
        query_devices = _proc("eglQueryDevicesEXT", u32, i32, C.POINTER(vp),
                              C.POINTER(i32))
        device_string = _proc("eglQueryDeviceStringEXT", C.c_char_p, vp, i32)
        platform_display = _proc("eglGetPlatformDisplayEXT", vp, u32, vp,
                                 C.POINTER(i32))
        self.create_image = _proc("eglCreateImageKHR", vp, vp, vp, u32, vp,
                                  C.POINTER(i32))
        self.destroy_image = _proc("eglDestroyImageKHR", u32, vp, vp)

        devices = (vp * 16)()
        count = i32()
        query_devices(16, devices, C.byref(count))
        found = [devices[i] for i in range(count.value)]
        # EGL_DRM_DEVICE_FILE_EXT: try the device that owns the monitors first
        found.sort(key=lambda d: device_string(d, 0x3233) != card_path.encode())

        self.display = None
        for device in found:
            display = platform_display(0x313F, device, None)  # EGL_PLATFORM_DEVICE_EXT
            if display and egl.eglInitialize(display, None, None):
                self.display = display
                break
        if not self.display:
            raise RuntimeError("no usable EGL device (are you in the render group?)")

        egl.eglBindAPI(0x30A0)  # OpenGL ES
        attrs = (i32 * 3)(0x3098, 2, NONE)
        self.context = egl.eglCreateContext(self.display, None, None, attrs)
        if not self.context:
            raise RuntimeError(f"eglCreateContext failed 0x{egl.eglGetError():x}")
        self._bind()
        try:
            log.info("GL renderer: %s", gl.glGetString(0x1F01).decode())
            self.nvidia = b"NVIDIA" in gl.glGetString(0x1F00)  # GL_VENDOR
            self.image_target = _proc("glEGLImageTargetTexture2DOES", None, u32, vp)
            self._build_program()
            self.target = u32()
            gl.glGenTextures(1, C.byref(self.target))
            self.fbo = u32()
            gl.glGenFramebuffers(1, C.byref(self.fbo))
            self.size = None
        finally:
            self._unbind()

    def _bind(self):
        if not egl.eglMakeCurrent(self.display, None, None, self.context):
            raise RuntimeError(f"eglMakeCurrent failed 0x{egl.eglGetError():x}")

    def _unbind(self):
        egl.eglMakeCurrent(self.display, None, None, None)

    def _build_program(self):
        program = gl.glCreateProgram()
        for kind, source in ((0x8B31, VERTEX), (0x8B30, FRAGMENT)):
            shader = gl.glCreateShader(kind)
            text = C.c_char_p(source)
            gl.glShaderSource(shader, 1, C.byref(text), None)
            gl.glCompileShader(shader)
            ok = i32()
            gl.glGetShaderiv(shader, 0x8B81, C.byref(ok))
            if not ok.value:
                raise RuntimeError("shader compile failed")
            gl.glAttachShader(program, shader)
        gl.glBindAttribLocation(program, 0, b"pos")
        gl.glBindAttribLocation(program, 1, b"uv")
        gl.glLinkProgram(program)
        ok = i32()
        gl.glGetProgramiv(program, 0x8B82, C.byref(ok))
        if not ok.value:
            raise RuntimeError("shader link failed")
        gl.glUseProgram(program)

    def _guess_modifier(self, fourcc):
        """NVIDIA can misreport a framebuffer's tiling; importing it then reads
        the tiled memory as linear rows. Pick the driver's usual block-linear
        layout: uncompressed, 16 GOBs high."""
        if fourcc not in self.guesses:
            query = _proc("eglQueryDmaBufModifiersEXT", u32, vp, i32, i32,
                          C.POINTER(C.c_uint64), C.POINTER(u32), C.POINTER(i32))
            mods = (C.c_uint64 * 128)()
            external = (u32 * 128)()
            count = i32()
            ok = query(self.display, i32(fourcc).value, 128, mods, external,
                       C.byref(count))
            found = [mods[i] for i in range(count.value)] if ok else []
            log.info("driver modifiers for 0x%08x: %s", fourcc,
                     " ".join(f"0x{m:x}" for m in found))
            tiled = [m for m in found
                     if m >> 56 == 3 and m & 0x10 and not (m >> 23) & 7]
            self.guesses[fourcc] = min(
                tiled, key=lambda m: abs((m & 0xF) - 4), default=None)
        return self.guesses[fourcc]

    @staticmethod
    def _fits(buf, modifier, fds):
        """Tiled rows are padded to whole blocks, so a linear buffer is too small."""
        index, offset, pitch = buf["layers"][0]
        block = 8 << (modifier & 0xF)
        rows = (buf["height"] + block - 1) // block * block
        return os.lseek(fds[index], 0, os.SEEK_END) >= offset + pitch * rows

    def _modifier(self, buf, is_cursor, fds):
        modifier = buf["modifier"]
        if not is_cursor:  # cursor images really are linear
            if self.forced_modifier is not None:
                modifier = self.forced_modifier
            elif modifier in (None, 0) and self.nvidia:  # 0 = "linear", untrue here
                guess = self._guess_modifier(buf["fourcc"])
                if guess is not None and self._fits(buf, guess, fds):
                    modifier = guess
        key = (is_cursor, buf["width"], buf["height"], buf["fourcc"],
               buf["modifier"], modifier)
        if key not in self.seen:
            self.seen.add(key)
            log.info("%s buffer %dx%d format 0x%08x pitch %d, reported modifier "
                     "%s, using %s", "cursor" if is_cursor else "screen",
                     buf["width"], buf["height"], buf["fourcc"],
                     buf["layers"][0][2],
                     *("none" if m is None else f"0x{m:x}"
                       for m in (buf["modifier"], modifier)))
        return modifier

    def _resize(self, width, height):
        gl.glBindTexture(TEX_2D, self.target)
        gl.glTexImage2D(TEX_2D, 0, 0x1908, width, height, 0, 0x1908, 0x1401, None)
        gl.glBindFramebuffer(FRAMEBUFFER, self.fbo)
        gl.glFramebufferTexture2D(FRAMEBUFFER, 0x8CE0, TEX_2D, self.target, 0)
        if gl.glCheckFramebufferStatus(FRAMEBUFFER) != 0x8CD5:
            raise RuntimeError("cannot create offscreen framebuffer")
        self.size = (width, height)

    def render(self, width, height, quads, fds):
        """quads: (buffer, corners, blend), drawn in order. corners are the
        canvas positions of the buffer's top left, top right, bottom left and
        bottom right, so that the image can be turned."""
        self._bind()
        try:
            if self.size != (width, height):
                self._resize(width, height)
            gl.glBindFramebuffer(FRAMEBUFFER, self.fbo)
            gl.glViewport(0, 0, width, height)
            gl.glClearColor(0, 0, 0, 1)
            gl.glClear(0x4000)
            for buf, corners, blend in quads:
                self._draw(width, height, buf, corners, blend, fds)
            out = np.empty((height, width, 4), dtype=np.uint8)
            gl.glPixelStorei(0x0D05, 1)
            gl.glReadPixels(0, 0, width, height, 0x1908, 0x1401, out.ctypes.data)
            return out  # RGBA, as read back
        finally:
            self._unbind()

    def _draw(self, width, height, buf, corners, blend, fds):
        attrs = [0x3057, buf["width"], 0x3056, buf["height"], 0x3271, buf["fourcc"]]
        modifier = self._modifier(buf, blend, fds)
        for (fd_i, offset, pitch), names in zip(buf["layers"], PLANE_ATTRS):
            attrs += [names[0], fds[fd_i], names[1], offset, names[2], pitch]
            if modifier is not None:
                attrs += [names[3], modifier & 0xFFFFFFFF, names[4], modifier >> 32]
        attrs.append(NONE)
        array = (i32 * len(attrs))(*[i32(a).value for a in attrs])
        image = self.create_image(self.display, None, 0x3270, None, array)
        if not image:
            raise RuntimeError(
                f"DMA-BUF import failed 0x{egl.eglGetError():x} "
                f"(format 0x{buf['fourcc']:08x}, modifier {modifier})")
        texture = u32()
        gl.glGenTextures(1, C.byref(texture))
        try:
            gl.glBindTexture(TEX_EXTERNAL, texture)
            for name, value in ((0x2801, 0x2601), (0x2800, 0x2601),
                                (0x2802, 0x812F), (0x2803, 0x812F)):
                gl.glTexParameteri(TEX_EXTERNAL, name, value)
            self.image_target(TEX_EXTERNAL, image)

            sx, sy, sw, sh = buf["src"]
            u0, u1 = sx / buf["width"], (sx + sw) / buf["width"]
            v0, v1 = sy / buf["height"], (sy + sh) / buf["height"]
            # Canvas row 0 goes to GL row 0, so glReadPixels comes out top-down.
            pos = (f32 * 8)(*[value for x, y in corners
                              for value in (2 * x / width - 1, 2 * y / height - 1)])
            uv = (f32 * 8)(u0, v0, u1, v0, u0, v1, u1, v1)
            for index, data in enumerate((pos, uv)):
                gl.glVertexAttribPointer(index, 2, 0x1406, 0, 0, C.cast(data, vp))
                gl.glEnableVertexAttribArray(index)
            if blend:  # cursor images are premultiplied alpha
                gl.glEnable(0x0BE2)
                gl.glBlendFunc(1, 0x0303)
            else:
                gl.glDisable(0x0BE2)
            gl.glDrawArrays(5, 0, 4)
            gl.glFinish()
        finally:
            gl.glDeleteTextures(1, C.byref(texture))
            self.destroy_image(self.display, image)
