"""RFB pixel formats and conversion from RGBA."""
import struct
from dataclasses import dataclass

import numpy as np


def swap_red_blue(image):
    """HxWx4 uint8 with channels 0 and 2 exchanged, a whole pixel at a time:
    much faster than moving channels one by one."""
    v = image.view(np.uint32)[:, :, 0]
    swapped = (v & 0xff00ff00) | ((v >> 16) & 0xff) | ((v & 0xff) << 16)
    return swapped.view(np.uint8).reshape(image.shape)


@dataclass(frozen=True)
class PixelFormat:
    bpp: int
    depth: int
    big_endian: bool
    true_colour: bool
    rmax: int
    gmax: int
    bmax: int
    rshift: int
    gshift: int
    bshift: int

    _STRUCT = ">BBBBHHHBBB3x"

    @classmethod
    def unpack(cls, data):
        fmt = cls(*struct.unpack(cls._STRUCT, data))
        if fmt.bpp not in (8, 16, 32) or not fmt.true_colour:
            raise ValueError("unsupported pixel format (set the viewer to full colour)")
        return fmt

    def pack(self):
        return struct.pack(self._STRUCT, self.bpp, self.depth, self.big_endian,
                           self.true_colour, self.rmax, self.gmax, self.bmax,
                           self.rshift, self.gshift, self.bshift)

    @property
    def cpixel(self):
        """Which bytes of a pixel ZRLE transmits."""
        size = self.bpp // 8
        if self.bpp == 32 and self.depth <= 24:
            used = ((self.rmax << self.rshift) | (self.gmax << self.gshift)
                    | (self.bmax << self.bshift))
            if used < (1 << 24):
                return slice(1, 4) if self.big_endian else slice(0, 3)
            if not used & 0xff:
                return slice(0, 3) if self.big_endian else slice(1, 4)
        return slice(0, size)

    def convert(self, rgb):
        """HxWx4 uint8 RGBA -> HxWx(bpp/8) uint8 in this format."""
        h, w = rgb.shape[:2]
        if (self.bpp == 32 and not self.big_endian and self.gshift == 8
                and self.rmax == self.gmax == self.bmax == 255):
            # the common 32-bit layouts need no arithmetic
            if (self.rshift, self.bshift) == (0, 16):
                return np.ascontiguousarray(rgb)
            if (self.rshift, self.bshift) == (16, 0):
                return swap_red_blue(rgb)
        value = np.zeros((h, w), dtype=np.uint32)
        for channel, maximum, shift in ((0, self.rmax, self.rshift),
                                        (1, self.gmax, self.gshift),
                                        (2, self.bmax, self.bshift)):
            c = rgb[:, :, channel].astype(np.uint32)
            if maximum != 255:
                c = (c * maximum + 127) // 255
            value |= c << shift
        order = ">" if self.big_endian else "<"
        size = self.bpp // 8
        packed = np.ascontiguousarray(value.astype(f"{order}u{size}"))
        return packed.view(np.uint8).reshape(h, w, size)


DEFAULT = PixelFormat(32, 24, False, True, 255, 255, 255, 16, 8, 0)
