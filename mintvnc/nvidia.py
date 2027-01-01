"""What an NVIDIA GPU needs for mintvnc, and what to tell the user if it is missing."""
import glob
import os

# The driver's own parameter is readable by root only, so the capture helper
# leaves a copy of it here.
MODESET = "/run/mintvnc/modeset"
HIDDEN = os.path.expanduser("~/.config/mintvnc/hide-nvidia-warning")

DRIVER_HELP = """\
This computer has an NVIDIA graphics card, but the NVIDIA proprietary driver \
is not in use. mintvnc needs it.

1. Open the menu and start Driver Manager.
2. Select the recommended nvidia-driver and apply the change.
3. Restart the computer.
4. Open mintvnc Settings again, to check that nothing else is needed."""

MODESET_HELP = """\
The NVIDIA driver is installed, but kernel mode setting is off. mintvnc needs \
nvidia-drm modeset=1.

Open Terminal, paste this line, press Enter and type your password:

echo "options nvidia-drm modeset=1" | sudo tee /etc/modprobe.d/zz-nvidia-modeset.conf && sudo update-initramfs -u

Then restart the computer."""


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _drivers():
    """The driver in use for each NVIDIA display device, "" for none."""
    found = []
    for device in glob.glob("/sys/bus/pci/devices/*"):
        if (_read(f"{device}/vendor") == "0x10de"
                and _read(f"{device}/class").startswith("0x03")):
            link = f"{device}/driver"
            found.append(os.path.basename(os.path.realpath(link))
                         if os.path.exists(link) else "")
    return found


def problem():
    """Instructions for the user, or None if there is nothing to tell."""
    drivers = _drivers()
    if "nvidia" in drivers:
        return MODESET_HELP if _read(MODESET) == "N" else None
    # A card bound to another driver (vfio-pci, for a VM) is left alone.
    if "nouveau" in drivers or "" in drivers:
        return DRIVER_HELP
    return None


def hidden():
    return os.path.exists(HIDDEN)


def hide():
    os.makedirs(os.path.dirname(HIDDEN), exist_ok=True)
    with open(HIDDEN, "w"):
        pass
