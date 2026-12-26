"""While a viewer is connected, make Cinnamon repaint whole frames. Partial
repaints can leave a stale copy of the pointer in its screen buffers."""
import logging
import subprocess
import threading

from .session import active_session, session_property

log = logging.getLogger("mintvnc")

# 2 is CLUTTER_DEBUG_DISABLE_CLIPPED_REDRAWS, in the paint flags (second argument)
ENABLE = ("imports.gi.Meta.add_clutter_debug_flags(0, 2, 0); "
          "global.stage.queue_redraw()")
DISABLE = "imports.gi.Meta.remove_clutter_debug_flags(0, 2, 0)"
RECHECK = 2  # seconds: a Cinnamon that just started (login) lacks the setting


def _eval(script):
    """Run a script inside Cinnamon. Returns None, or what went wrong."""
    try:
        result = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.Cinnamon",
             "--object-path", "/org/Cinnamon", "--method", "org.Cinnamon.Eval",
             script], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    if result.stdout.startswith("(true"):
        return None
    return (result.stderr or result.stdout).strip()


def _on_x11():
    """Is the session in front of the monitors an X11 one? Those need no help."""
    session = active_session()
    return bool(session) and session_property(session, "Type") == "x11"


class FullRedraws:
    def __init__(self):
        self.viewers = 0
        self.stopping = False
        self.changed = threading.Event()
        self.lock = threading.Lock()  # one Eval at a time
        self.count_lock = threading.Lock()
        self.state = None             # last outcome logged

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def connect(self):
        with self.count_lock:
            self.viewers += 1
        self.changed.set()

    def disconnect(self):
        with self.count_lock:
            self.viewers -= 1
        self.changed.set()

    def stop(self):
        """The daemon is exiting: do not leave Cinnamon repainting everything."""
        with self.lock:
            self.stopping = True
            _eval(DISABLE)

    def _run(self):
        while True:
            self.changed.clear()
            with self.lock:
                if self.stopping:
                    return
                connected = self.viewers > 0
                wanted = connected and not _on_x11()
                # also run once at start, in case an earlier daemon crashed
                problem = _eval(ENABLE if wanted else DISABLE)
            if wanted:
                state = problem or "on"
                if state != self.state:
                    self.state = state
                    if problem:  # expected at the login screen
                        log.info("full redraws not set yet: %s", problem)
                    else:
                        log.info("full redraws on")
            elif self.state is not None:
                self.state = None
                log.info("full redraws off")
            # keep checking while connected: the session can change under us
            self.changed.wait(RECHECK if connected else None)


redraws = FullRedraws()
