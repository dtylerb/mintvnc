#!/bin/sh
# Usage: ./install.sh              install
#        ./install.sh --daemon [mintvnc options]  install and start at boot
#        ./install.sh --uninstall
set -e
cd "$(dirname "$0")"
DEST=/opt/mintvnc

if [ "$(id -u)" = 0 ]; then
    echo "Run as your normal user; it will use sudo where needed." >&2
    exit 1
fi

if [ "$1" = "--uninstall" ]; then
    sudo systemctl disable --now mintvnc.service mintvnc-capture.service 2>/dev/null || true
    sudo rm -f /etc/systemd/system/mintvnc.service /etc/systemd/system/mintvnc-capture.service
    sudo systemctl daemon-reload
    sudo rm -rf "$DEST" /usr/local/bin/mintvnc /usr/local/bin/mintvnc-config \
        /usr/local/share/applications/mintvnc-config.desktop /etc/default/mintvnc \
        /etc/udev/rules.d/60-mintvnc.rules /etc/modules-load.d/mintvnc.conf
    sudo udevadm control --reload-rules
    echo "Removed."
    exit 0
fi

sudo apt-get install -y python3-evdev python3-numpy python3-gi libdrm2 libegl1 libgles2 libx11-6 libxfixes3 libxext6 libxdamage1 python3-cryptography libglib2.0-bin gir1.2-gtk-3.0 pkexec

sudo rm -rf "$DEST"
sudo install -d "$DEST/mintvnc"
sudo install -m 644 mintvnc/*.py "$DEST/mintvnc/"
printf '#!/bin/sh\ncd %s && exec /usr/bin/python3 -m mintvnc "$@"\n' "$DEST" |
    sudo tee /usr/local/bin/mintvnc >/dev/null
sudo chmod 755 /usr/local/bin/mintvnc
printf '#!/bin/sh\ncd %s && exec /usr/bin/python3 -m mintvnc.gui "$@"\n' "$DEST" |
    sudo tee /usr/local/bin/mintvnc-config >/dev/null
sudo chmod 755 /usr/local/bin/mintvnc-config
sudo install -D -m 644 mintvnc-config.desktop \
    /usr/local/share/applications/mintvnc-config.desktop

# Give the locally logged-in user access to /dev/uinput
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", TAG+="uaccess", OPTIONS+="static_node=uinput"' |
    sudo tee /etc/udev/rules.d/60-mintvnc.rules >/dev/null
echo uinput | sudo tee /etc/modules-load.d/mintvnc.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --action=add --sysname-match=uinput

# Root helper that hands the on-screen framebuffers to this user only
sudo tee /etc/systemd/system/mintvnc-capture.service >/dev/null <<UNIT
[Unit]
Description=mintvnc screen capture helper

[Service]
ExecStart=/usr/bin/python3 -I $DEST/mintvnc/helper.py --uid $(id -u)
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable mintvnc-capture.service
sudo systemctl restart mintvnc-capture.service

if [ "$1" = "--daemon" ]; then
    shift
    USER_ID=$(id -u)
    # keep earlier settings when no options are given
    if [ $# -gt 0 ] || [ ! -f /etc/default/mintvnc ]; then
        printf 'MINTVNC_OPTS="%s"\n' "$*" | sudo tee /etc/default/mintvnc >/dev/null
    fi
    sudo tee /etc/systemd/system/mintvnc.service >/dev/null <<UNIT
[Unit]
Description=mintvnc VNC server
Wants=mintvnc-capture.service
After=mintvnc-capture.service
StartLimitIntervalSec=0

[Service]
User=$(id -un)
SupplementaryGroups=input video render
Environment=XDG_RUNTIME_DIR=/run/user/$USER_ID
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$USER_ID/bus
EnvironmentFile=-/etc/default/mintvnc
ExecStart=/usr/local/bin/mintvnc \$MINTVNC_OPTS
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable mintvnc.service
    sudo systemctl restart mintvnc.service
    echo "Daemon running. Logs: journalctl -u mintvnc -f"
else
    # reinstalling without --daemon keeps an existing daemon, on the new code
    sudo systemctl try-restart mintvnc.service 2>/dev/null || true
    echo "Done. Run: mintvnc -v"
fi

# A popup, if this is an NVIDIA system that is not ready for mintvnc
if [ -n "$DISPLAY$WAYLAND_DISPLAY" ]; then
    nohup /usr/local/bin/mintvnc-config --nvidia-check >/dev/null 2>&1 &
fi
