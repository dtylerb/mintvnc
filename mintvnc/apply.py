"""Root side of the settings window, run through pkexec. Standard library only.

Everything received is validated here: this is the part that runs as root.
"""
import argparse
import ipaddress
import os
import shlex
import socket
import subprocess
import sys
import tempfile

CONFIG = "/etc/default/mintvnc"
UNITS = ["mintvnc-capture.service", "mintvnc.service"]


def current_port():
    try:
        with open(CONFIG) as f:
            for line in f:
                if line.startswith("MINTVNC_OPTS="):
                    words = shlex.split(shlex.split(line.split("=", 1)[1])[0])
                    for i, word in enumerate(words):
                        if word == "--port":
                            return int(words[i + 1])
                        if word.startswith("--port="):
                            return int(word[len("--port="):])
    except (OSError, ValueError, IndexError):
        pass
    return 5900


def systemctl(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True)


def save(args):
    address = ipaddress.ip_address(args.listen)
    if address.version != 4:
        raise ValueError("the listen address must be IPv4")
    if not 1024 <= args.port <= 65535:
        raise ValueError("the port must be 1024-65535")
    if not 1 <= args.fps <= 240:
        raise ValueError("frames per second must be 1-240")
    # Refuse settings that would leave the daemon unable to start.
    port = args.port if args.port != current_port() else 0
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((str(address), port))
        except OSError as e:
            raise ValueError(f"cannot listen on {address}:{args.port}: {e.strerror}")

    options = ["--listen", str(address), "--port", str(args.port),
               "--fps", str(args.fps)]
    if args.modifier:
        options += ["--modifier", hex(int(args.modifier, 0))]
    if args.verbose:
        options.append("-v")

    fd, temp = tempfile.mkstemp(dir=os.path.dirname(CONFIG))
    with os.fdopen(fd, "w") as f:
        f.write("# Options for the mintvnc daemon (written by mintvnc-config)\n"
                f'MINTVNC_OPTS="{" ".join(options)}"\n')
        os.fchmod(f.fileno(), 0o644)
    os.replace(temp, CONFIG)

    systemctl("enable" if args.boot == "on" else "disable", *UNITS)
    systemctl("restart", *UNITS)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="action", required=True)
    s = sub.add_parser("save")
    s.add_argument("--listen", required=True)
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--fps", type=int, required=True)
    s.add_argument("--modifier", default="")
    s.add_argument("--verbose", action="store_true")
    s.add_argument("--boot", choices=["on", "off"], required=True)
    sub.add_parser("stop")
    args = ap.parse_args()
    try:
        if args.action == "stop":
            systemctl("stop", "mintvnc.service")
        else:
            save(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
