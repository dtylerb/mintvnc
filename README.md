# mintvnc 0.8.16

Bare-bones VNC server for Linux Mint Cinnamon, Wayland and X11.

Although most of my testing has been done using an Nvidia GPU on Wayland, I have now successfully tested this using an AMD GPU, an Intel GPU, and an Nvidia GPU on both x11 and Wayland.

## Install and run

    ./install.sh --daemon      # start at boot
    ./install.sh               # or install only, then run: mintvnc -v

Daemon options go after `--daemon`, e.g. `./install.sh --daemon --listen <VPN IP>`.
Logs: `journalctl -u mintvnc -f`.

Connect any VNC viewer to `<workstation>:5900`.

Options: `--listen <ip>`, `--port <n>`, `--fps <n>`, `--modifier <n>`, `-v`.

`--fps` is a ceiling (default 60). The real rate also depends on screen size,
how much is changing and the network; `-v` shows the time per update.

## Settings window

Run `mintvnc-config`, or open **mintvnc Settings** from the menu: daemon options,
start at boot, stop, and the password. The bottom of the window shows the
host name and port to connect to from the local network. Saving daemon options asks for an admin
password and restarts the daemon.

## Password

    mintvnc --set-password             # as your own user, no sudo
    rm ~/.config/mintvnc/passwd        # back to no password

No restart needed. Standard VNC authentication: only the first 8 characters
count.

**There is no password until you set one, and never any encryption.** By default it listens on every
interface; use `--listen <VPN IP>` to limit it.

## Clipboard

Plain text copied on either side can be pasted on the other. Only what is copied
on the computer while a viewer is connected is sent to it. Some viewers, AVNC
included, send their own clipboard when they connect; turn off clipboard sync in
the viewer if you don't want that.

## Debian package

    sh scripts/build-deb.sh
    ./install.sh --uninstall                       # only if installed that way
    sudo apt install ./dist/mintvnc_0.8.16_all.deb
    sudo apt remove mintvnc                        # or: purge

The package enables the daemon for the user who installs it. Daemon options go
in `/etc/default/mintvnc`, then `sudo systemctl restart mintvnc`.

## How it works

- Screen: a root helper (`mintvnc-capture.service`) reads the active DRM/KMS
  framebuffers and passes them as DMA-BUFs to the server, which converts them
  with EGL.
- Where there is no such framebuffer (NVIDIA on X11, including the LightDM login
  screen) the helper reads the X server instead, with shared memory and XDamage.
- While a viewer is connected to a Wayland session, Cinnamon is told to repaint
  whole frames (through its `Eval` D-Bus method), which avoids a stale second
  pointer. This costs some performance and is undone on disconnect.
- Monitor layout: read from Cinnamon over D-Bus.
- Input: virtual keyboard and pointer through `/dev/uinput`.
- Clipboard: read and set through Cinnamon's `Eval` D-Bus method.
- Protocol: RFB 3.3-3.8, ZRLE or Raw, only changed areas are sent.

## Source layout

| File in `mintvnc/` | Purpose |
| --- | --- |
| `__main__.py` | daemon entry point and options |
| `server.py` | VNC (RFB) protocol |
| `capture.py`, `egl.py` | building the picture |
| `helper.py`, `x11grab.py` | root capture helper (standard library only) |
| `inputdev.py` | keyboard and pointer |
| `clipboard.py` | clipboard sharing |
| `redraw.py`, `session.py` | full redraws, login session queries |
| `pixels.py`, `auth.py` | pixel formats, password |
| `gui.py`, `apply.py` | settings window and its root side |

## Requirements

- NVIDIA: proprietary driver with `nvidia-drm.modeset=1`
  (`sudo cat /sys/module/nvidia_drm/parameters/modeset` should print `Y`).
  If either is missing, a popup after installation and in the settings window
  says what to do.

## Troubleshooting

    mintvnc -v
    journalctl -u mintvnc-capture

## Known limits

- On NVIDIA X11 the capture is slower than on Wayland and can still show brief
  wrong-content bands.
- Anyone who can reach the port can see the login screen (set a password).
- Keyboard mapping assumes a US layout.
- Monitors on one GPU only.
- The clipboard is shared as plain text only, and not at the login screen. Viewers
  without UTF-8 clipboard support get Latin-1 characters only.
- No audio.

## License

GPL-3.0-or-later. See `LICENSE`.
