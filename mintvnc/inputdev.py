"""Mouse and keyboard injection through /dev/uinput (works under any compositor)."""
import logging
import os
import threading
import time

from evdev import AbsInfo, UInput, ecodes as e

from .session import active_session, output, session_property

log = logging.getLogger("mintvnc")
ABS_MAX = 32767


def _build_keymap():
    """X keysym -> (evdev keycode, needs_shift). needs_shift None = don't care. US layout."""
    keys = {}
    for c in "abcdefghijklmnopqrstuvwxyz":
        code = getattr(e, "KEY_" + c.upper())
        keys[ord(c)] = (code, False)
        keys[ord(c.upper())] = (code, True)
    for plain, shifted, name in [
        ("1", "!", "1"), ("2", "@", "2"), ("3", "#", "3"), ("4", "$", "4"),
        ("5", "%", "5"), ("6", "^", "6"), ("7", "&", "7"), ("8", "*", "8"),
        ("9", "(", "9"), ("0", ")", "0"), ("-", "_", "MINUS"), ("=", "+", "EQUAL"),
        ("[", "{", "LEFTBRACE"), ("]", "}", "RIGHTBRACE"), ("\\", "|", "BACKSLASH"),
        (";", ":", "SEMICOLON"), ("'", '"', "APOSTROPHE"), ("`", "~", "GRAVE"),
        (",", "<", "COMMA"), (".", ">", "DOT"), ("/", "?", "SLASH")]:
        code = getattr(e, "KEY_" + name)
        keys[ord(plain)] = (code, False)
        keys[ord(shifted)] = (code, True)

    special = {
        0x20: "SPACE", 0xff08: "BACKSPACE", 0xff09: "TAB", 0xfe20: "TAB",
        0xff0d: "ENTER", 0xff13: "PAUSE", 0xff14: "SCROLLLOCK", 0xff15: "SYSRQ",
        0xff1b: "ESC", 0xff50: "HOME", 0xff51: "LEFT", 0xff52: "UP",
        0xff53: "RIGHT", 0xff54: "DOWN", 0xff55: "PAGEUP", 0xff56: "PAGEDOWN",
        0xff57: "END", 0xff61: "SYSRQ", 0xff63: "INSERT", 0xff67: "COMPOSE",
        0xff7f: "NUMLOCK", 0xff8d: "KPENTER", 0xffaa: "KPASTERISK",
        0xffab: "KPPLUS", 0xffad: "KPMINUS", 0xffae: "KPDOT", 0xffaf: "KPSLASH",
        0xffe1: "LEFTSHIFT", 0xffe2: "RIGHTSHIFT", 0xffe3: "LEFTCTRL",
        0xffe4: "RIGHTCTRL", 0xffe5: "CAPSLOCK", 0xffe7: "LEFTMETA",
        0xffe8: "RIGHTMETA", 0xffe9: "LEFTALT", 0xffea: "RIGHTALT",
        0xffeb: "LEFTMETA", 0xffec: "RIGHTMETA", 0xfe03: "RIGHTALT",
        0xffff: "DELETE",
        # keypad keys with NumLock off
        0xff95: "KP7", 0xff96: "KP4", 0xff97: "KP8", 0xff98: "KP6",
        0xff99: "KP2", 0xff9a: "KP9", 0xff9b: "KP3", 0xff9c: "KP1",
        0xff9d: "KP5", 0xff9e: "KP0", 0xff9f: "KPDOT",
    }
    for i in range(10):
        special[0xffb0 + i] = f"KP{i}"
    for i in range(1, 13):
        special[0xffbd + i] = f"F{i}"
    for sym, name in special.items():
        keys[sym] = (getattr(e, "KEY_" + name), None)
    return keys


KEYMAP = _build_keymap()
SHIFTS = (e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT)
SHIFT_DELAY = 0.02  # desktop can miss a Shift that changes in the same instant
MOUSE_SCHEMA = "org.cinnamon.desktop.peripherals.mouse"


def _at_login_screen():
    """True unless the session in front of the monitors is our own user's.
    The login screen belongs to another user and ignores our mouse settings."""
    session = active_session()
    if not session:
        return False  # cannot tell: assume we are on the desktop
    uid = session_property(session, "User")
    return bool(uid) and uid != str(os.getuid())


def _left_handed():
    """Ask through the gsettings tool, never Gio.Settings in this process: that
    opens a session-bus connection which terminates the daemon when the user
    logs out and the bus goes away."""
    return output(["gsettings", "get", MOUSE_SCHEMA, "left-handed"]) == "true"


class InputDevice:
    def __init__(self):
        codes = sorted({code for code, _ in KEYMAP.values()})
        self.keyboard = UInput({e.EV_KEY: codes}, name="mintvnc keyboard")
        axis = AbsInfo(value=0, min=0, max=ABS_MAX, fuzz=0, flat=0, resolution=0)
        self.pointer = UInput({
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
            e.EV_ABS: [(e.ABS_X, axis), (e.ABS_Y, axis)],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
        }, name="mintvnc pointer")
        self.lock = threading.Lock()
        self.position = None  # where a viewer last put the pointer
        self.swap = (float("-inf"), False)  # (when asked, swap the buttons?)
        time.sleep(0.5)  # let the compositor notice the new devices

    def _key(self, code, down):
        self.keyboard.write(e.EV_KEY, code, 1 if down else 0)
        self.keyboard.syn()

    def key(self, keysym, down, held):
        """held: per-client dict of keysym -> keycode currently pressed."""
        with self.lock:
            if not down:
                code = held.pop(keysym, None)
                if code is None and keysym in KEYMAP:
                    # Released under another name than it was pressed: letting go
                    # of Shift first turns "A" into "a", "!" into "1". Without
                    # this the key stays down and repeats.
                    code = KEYMAP[keysym][0]
                    names = [name for name, held_code in held.items()
                             if held_code == code]
                    if not names:
                        return
                    for name in names:
                        del held[name]
                if code is not None and code not in held.values():
                    if code in SHIFTS:
                        time.sleep(SHIFT_DELAY)  # viewers send these back to back
                    self._key(code, False)
                return
            entry = KEYMAP.get(keysym)
            if entry is None:
                log.debug("unmapped keysym 0x%x", keysym)
                return
            code, needs_shift = entry
            # Some viewers (phones especially) send "A" or "!" without Shift.
            fake_shift = needs_shift and not any(c in SHIFTS for c in held.values())
            if fake_shift:
                self._key(e.KEY_LEFTSHIFT, True)
                time.sleep(SHIFT_DELAY)
            self._key(code, True)
            if fake_shift:
                time.sleep(SHIFT_DELAY)
                self._key(e.KEY_LEFTSHIFT, False)
            if code in SHIFTS:
                time.sleep(SHIFT_DELAY)
            held[keysym] = code

    def _swap_buttons(self):
        """Left-handed desktop in front of us? Remembered briefly: finding out
        takes three programs, too slow to repeat on every click."""
        now = time.monotonic()
        if now - self.swap[0] > 2:
            self.swap = (now, not _at_login_screen() and _left_handed())
        return self.swap[1]

    def _button(self, bit):
        """VNC button 1 means primary and 3 secondary. Cinnamon swaps the physical
        buttons in left-handed mode, so swap them here too to cancel that out."""
        if bit == 2:
            return e.BTN_MIDDLE
        return e.BTN_RIGHT if (bit == 1) == self._swap_buttons() else e.BTN_LEFT

    def pointer_event(self, x, y, width, height, mask, old_mask, down):
        """down: per-client dict of VNC button bit -> button currently pressed."""
        with self.lock:
            p = self.pointer
            self.position = (x, y)
            p.write(e.EV_ABS, e.ABS_X, min(ABS_MAX, x * ABS_MAX // max(1, width - 1)))
            p.write(e.EV_ABS, e.ABS_Y, min(ABS_MAX, y * ABS_MAX // max(1, height - 1)))
            p.syn()
            changed = mask ^ old_mask
            for bit in (1, 2, 4):
                if not changed & bit:
                    continue
                if mask & bit:
                    down[bit] = self._button(bit)
                    p.write(e.EV_KEY, down[bit], 1)
                elif bit in down:  # release exactly what was pressed
                    p.write(e.EV_KEY, down.pop(bit), 0)
                p.syn()
            for bit, axis, step in ((8, e.REL_WHEEL, 1), (16, e.REL_WHEEL, -1),
                                    (32, e.REL_HWHEEL, -1), (64, e.REL_HWHEEL, 1)):
                if changed & mask & bit:
                    p.write(e.EV_REL, axis, step)
                    p.syn()

    def release(self, held, down):
        """Let go of anything a disconnecting client left pressed."""
        with self.lock:
            for code in set(held.values()):
                self._key(code, False)
            held.clear()
            for button in down.values():
                self.pointer.write(e.EV_KEY, button, 0)
                self.pointer.syn()
            down.clear()

    def close(self):
        self.keyboard.close()
        self.pointer.close()
