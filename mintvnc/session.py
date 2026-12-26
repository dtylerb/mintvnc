"""Questions about the login session in front of the monitors, via loginctl."""
import subprocess


def output(command):
    """The command's output, or "" if it could not be run."""
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def active_session():
    return output(["loginctl", "show-seat", "seat0", "-p", "ActiveSession",
                   "--value"])


def session_property(session, name):
    return output(["loginctl", "show-session", session, "-p", name, "--value"])
