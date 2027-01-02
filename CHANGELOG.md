# Changelog

## 0.8.16
- Clipboard sharing with the viewer, plain text, in both directions.

## 0.8.15
- On NVIDIA systems, a popup after installation and in the settings window explains
  what to do if the proprietary driver or `modeset=1` is missing.
- Fix a key staying down and repeating if Shift was released before it.
- Rotated monitors (portrait and upside down) are now shown the right way up.

## 0.8.14
- The settings window shows the host name and port to connect to from the local network.

## 0.8.12
First public release.

- VNC server for Linux Mint Cinnamon on Wayland and X11, including the login screen.
- Screen capture through DRM/KMS and EGL, with an X server fallback for NVIDIA on X11.
- Multi-monitor support; only changed areas are sent (ZRLE or Raw).
- Keyboard and pointer control; a tap stays the primary button in left-handed mode.
- Optional VNC password.
- Settings window (`mintvnc-config`) for the daemon options and password.
- Start at boot with `install.sh --daemon`, or build a `.deb` with `scripts/build-deb.sh`.

Tested on AMD, Intel and NVIDIA GPUs, on both X11 and Wayland.
