import argparse
import logging
import os
import signal
import sys

from . import __version__, auth
from .capture import Capturer
from .inputdev import InputDevice
from .redraw import redraws
from .server import serve


def main():
    ap = argparse.ArgumentParser(prog="mintvnc",
                                 description="Bare-bones VNC server for Linux Mint Cinnamon")
    ap.add_argument("--listen", default="0.0.0.0",
                    help="address to bind, e.g. your VPN IP (default: all)")
    ap.add_argument("--port", type=int, default=5900)
    ap.add_argument("--fps", type=int, default=60, choices=range(1, 241),
                    metavar="N", help="maximum screen updates per second (default: 60)")
    ap.add_argument("--modifier", type=lambda s: int(s, 0),
                    help="force the screen buffer's DRM modifier (troubleshooting)")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="log capture timing and ignored keys")
    ap.add_argument("--set-password", action="store_true",
                    help="set the VNC password and exit")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args()
    if args.set_password:
        return auth.set_password()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("mintvnc")

    capturer = Capturer(modifier=args.modifier)
    try:
        height, width = capturer.grab().shape[:2]
        log.info("screen %dx%d", width, height)
    except Exception as e:
        # normal for a daemon started before anything is on screen
        log.warning("cannot capture yet: %s", e)

    try:
        device = InputDevice()
    except Exception as e:
        log.error("Cannot create virtual input device: %s", e)
        log.error("Check access to /dev/uinput (run install.sh).")
        return 1

    log.info("mintvnc %s, listening on %s:%d (%s)", __version__, args.listen,
             args.port, "password required" if os.path.exists(auth.PATH)
             else "NO PASSWORD")
    # systemd stops us with SIGTERM; unwind so the finally block runs
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    redraws.start()
    try:
        serve(args.listen, args.port, capturer, device, args.fps)
    except KeyboardInterrupt:
        pass
    finally:
        redraws.stop()
        device.close()
    return 0


sys.exit(main())
