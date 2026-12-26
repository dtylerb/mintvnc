"""Standard VNC password authentication (RFB security type 2)."""
import getpass
import hmac
import os
import sys
import threading
import time

from cryptography.hazmat.primitives.ciphers import Cipher, modes

try:
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
except ImportError:  # older python3-cryptography
    from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES

PATH = os.path.expanduser("~/.config/mintvnc/passwd")
_checking = threading.Lock()


def load():
    """The password as bytes, or None if none is set. Any other problem raises,
    so that a damaged or unreadable file never means "let everyone in"."""
    try:
        with open(PATH, "rb") as f:
            password = f.read()
    except FileNotFoundError:
        return None
    if not password:
        raise ValueError(f"{PATH} is empty")
    return password


def response(password, challenge):
    # VNC uses DES with the bits of every key byte reversed. A single 8-byte key
    # makes TripleDES behave as plain DES.
    key = bytes(int(f"{b:08b}"[::-1], 2) for b in password[:8].ljust(8, b"\0"))
    encryptor = Cipher(TripleDES(key), modes.ECB()).encryptor()
    return encryptor.update(challenge) + encryptor.finalize()


def check(password, challenge, answer):
    expected = response(password, challenge)
    # One guess at a time across all connections, so that opening many of them
    # does not get around the delay after a wrong one.
    with _checking:
        if hmac.compare_digest(expected, answer):
            return True
        time.sleep(2)
    return False


def save(password):
    os.makedirs(os.path.dirname(PATH), mode=0o700, exist_ok=True)
    fd = os.open(PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(password.encode()[:8])


def set_password():
    if os.geteuid() == 0:
        print("Run this as your own user, without sudo.", file=sys.stderr)
        return 1
    password = getpass.getpass("New VNC password (first 8 characters count): ")
    if not password or password != getpass.getpass("Again: "):
        print("Empty or not matching; nothing changed.", file=sys.stderr)
        return 1
    save(password)
    print(f"Saved to {PATH}. It applies to new connections at once.")
    return 0
