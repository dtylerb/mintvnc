#!/bin/sh
# Builds dist/mintvnc_<version>_all.deb from this source tree.
#   sh scripts/build-deb.sh
#   sudo apt install ./dist/mintvnc_<version>_all.deb
#   sudo apt remove mintvnc        (purge to also delete /etc/default/mintvnc)
set -e
umask 022
ROOT=$(cd "$(dirname "$0")/.." && pwd)

command -v dpkg-deb >/dev/null || { echo "dpkg-deb not found" >&2; exit 1; }
VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/mintvnc/__init__.py")
[ -n "$VERSION" ] || { echo "cannot read the version" >&2; exit 1; }

PKG=$(mktemp -d)
trap 'rm -rf "$PKG"' EXIT
chmod 755 "$PKG"

mkdir -p "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/lib/mintvnc/mintvnc" \
    "$PKG/usr/lib/systemd/system" "$PKG/usr/lib/udev/rules.d" \
    "$PKG/usr/lib/modules-load.d" "$PKG/etc/default" "$PKG/usr/share/doc/mintvnc"

install -m 644 "$ROOT"/mintvnc/*.py "$PKG/usr/lib/mintvnc/mintvnc/"
install -m 644 "$ROOT/README.md" "$ROOT/CHANGELOG.md" "$ROOT/LICENSE" "$PKG/usr/share/doc/mintvnc/"

cat > "$PKG/usr/bin/mintvnc" <<'END'
#!/bin/sh
cd /usr/lib/mintvnc && exec /usr/bin/python3 -m mintvnc "$@"
END
chmod 755 "$PKG/usr/bin/mintvnc"

cat > "$PKG/usr/bin/mintvnc-config" <<'END'
#!/bin/sh
cd /usr/lib/mintvnc && exec /usr/bin/python3 -m mintvnc.gui "$@"
END
chmod 755 "$PKG/usr/bin/mintvnc-config"
mkdir -p "$PKG/usr/share/applications"
install -m 644 "$ROOT/mintvnc-config.desktop" "$PKG/usr/share/applications/"

cat > "$PKG/etc/default/mintvnc" <<'END'
# Options for the mintvnc daemon, e.g. "--listen 10.0.0.5 --fps 30"
# Apply with: sudo systemctl restart mintvnc
MINTVNC_OPTS=""
END

cat > "$PKG/usr/lib/udev/rules.d/60-mintvnc.rules" <<'END'
KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", TAG+="uaccess", OPTIONS+="static_node=uinput"
END
echo uinput > "$PKG/usr/lib/modules-load.d/mintvnc.conf"

# The user-specific parts of both units are added by postinst as drop-ins.
cat > "$PKG/usr/lib/systemd/system/mintvnc-capture.service" <<'END'
[Unit]
Description=mintvnc screen capture helper

[Service]
ExecStart=/usr/bin/python3 -I /usr/lib/mintvnc/mintvnc/helper.py --uid ${MINTVNC_UID}
Restart=on-failure

[Install]
WantedBy=multi-user.target
END

cat > "$PKG/usr/lib/systemd/system/mintvnc.service" <<'END'
[Unit]
Description=mintvnc VNC server
Wants=mintvnc-capture.service
After=mintvnc-capture.service
StartLimitIntervalSec=0

[Service]
SupplementaryGroups=input video render
EnvironmentFile=-/etc/default/mintvnc
ExecStart=/usr/bin/mintvnc $MINTVNC_OPTS
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
END

cat > "$PKG/DEBIAN/control" <<END
Package: mintvnc
Version: $VERSION
Architecture: all
Maintainer: dtylerb <75956176+dtylerb@users.noreply.github.com>
Depends: python3, python3-evdev, python3-numpy, python3-gi, libdrm2, libegl1, libgles2, libx11-6, libxfixes3, libxext6, libxdamage1, python3-cryptography, libglib2.0-bin, gir1.2-gtk-3.0, pkexec, systemd, udev
Section: net
Priority: optional
Description: Bare-bones VNC server for Linux Mint Cinnamon
 Captures the screen through DRM/KMS or X11 and injects input through uinput.
 Optional VNC password, no encryption: use it behind a VPN.
END
echo /etc/default/mintvnc > "$PKG/DEBIAN/conffiles"

cat > "$PKG/DEBIAN/preinst" <<'END'
#!/bin/sh
set -e
# A copy installed by install.sh would shadow the packaged units and program.
if [ -e /opt/mintvnc ] || [ -e /etc/systemd/system/mintvnc-capture.service ]; then
    echo "mintvnc was installed with install.sh. Remove that first:" >&2
    echo "    ./install.sh --uninstall" >&2
    exit 1
fi
END

cat > "$PKG/DEBIAN/postinst" <<'END'
#!/bin/sh
set -e
[ "$1" = configure ] || exit 0

SERVER_D=/etc/systemd/system/mintvnc.service.d
HELPER_D=/etc/systemd/system/mintvnc-capture.service.d

# Whose desktop to serve: MINTVNC_USER, else whoever ran the install, else the
# first normal account. An upgrade keeps the earlier choice.
TARGET="$MINTVNC_USER"
if [ -z "$TARGET" ] && [ -f "$SERVER_D/user.conf" ]; then
    TARGET=$(sed -n 's/^User=//p' "$SERVER_D/user.conf")
fi
[ -n "$TARGET" ] || TARGET="$SUDO_USER"
if [ -z "$TARGET" ] && [ -n "$PKEXEC_UID" ]; then
    TARGET=$(id -nu "$PKEXEC_UID")
fi
if [ -z "$TARGET" ] || [ "$TARGET" = root ]; then
    TARGET=$(awk -F: '$3 >= 1000 && $3 < 60000 { print $1; exit }' /etc/passwd)
fi
if [ -z "$TARGET" ] || ! TARGET_UID=$(id -u "$TARGET" 2>/dev/null); then
    echo "mintvnc: no desktop user found; run:" >&2
    echo "    sudo MINTVNC_USER=<name> dpkg-reconfigure mintvnc" >&2
    exit 0
fi

mkdir -p "$SERVER_D" "$HELPER_D"
cat > "$SERVER_D/user.conf" <<UNIT
[Service]
User=$TARGET
Environment=XDG_RUNTIME_DIR=/run/user/$TARGET_UID
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$TARGET_UID/bus
UNIT
cat > "$HELPER_D/user.conf" <<UNIT
[Service]
Environment=MINTVNC_UID=$TARGET_UID
UNIT

if [ -d /run/systemd/system ]; then
    modprobe uinput || true
    udevadm control --reload-rules || true
    udevadm trigger --action=add --sysname-match=uinput || true
    systemctl daemon-reload
fi
systemctl enable mintvnc-capture.service mintvnc.service
if [ -d /run/systemd/system ]; then
    systemctl restart mintvnc-capture.service mintvnc.service ||
        echo "mintvnc: could not start; see journalctl -u mintvnc" >&2
fi
echo "mintvnc is set up for user $TARGET (options: /etc/default/mintvnc)."

# A popup on that user's desktop, if an NVIDIA system is not ready for mintvnc.
# Through their systemd manager, which knows the display and outlives the install.
if [ -d /run/systemd/system ]; then
    systemd-run --user --machine="$TARGET@.host" --collect --quiet \
        /usr/bin/mintvnc-config --nvidia-check >/dev/null 2>&1 || true
fi
END

cat > "$PKG/DEBIAN/prerm" <<'END'
#!/bin/sh
set -e
if [ "$1" = remove ]; then
    if [ -d /run/systemd/system ]; then
        systemctl stop mintvnc.service mintvnc-capture.service || true
    fi
    systemctl disable mintvnc.service mintvnc-capture.service || true
fi
rm -rf /usr/lib/mintvnc/mintvnc/__pycache__
END

cat > "$PKG/DEBIAN/postrm" <<'END'
#!/bin/sh
set -e
case "$1" in
remove|purge)
    rm -f /etc/systemd/system/mintvnc.service.d/user.conf \
        /etc/systemd/system/mintvnc-capture.service.d/user.conf
    rmdir /etc/systemd/system/mintvnc.service.d \
        /etc/systemd/system/mintvnc-capture.service.d 2>/dev/null || true
    if [ -d /run/systemd/system ]; then
        systemctl daemon-reload || true
        udevadm control --reload-rules || true
    fi
    ;;
esac
END
chmod 755 "$PKG/DEBIAN/preinst" "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm" "$PKG/DEBIAN/postrm"

mkdir -p "$ROOT/dist"
OUT="$ROOT/dist/mintvnc_${VERSION}_all.deb"
dpkg-deb --root-owner-group --build "$PKG" "$OUT"
echo "Built $OUT"
