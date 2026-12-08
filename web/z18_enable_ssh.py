#!/usr/bin/env python3
"""
z18_enable_ssh -- one-time setup for the MakerBot Replicator Z18 (no firmware flash).

Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
SPDX-License-Identifier: MIT

Everything happens over the printer's own kaiten JSON-RPC API (TLS, port 12309):

  1. ``handshake``
  2. ``authorize(username, local_secret)`` -- the printer shows an "allow?"
     prompt on its LCD; press the dial ONCE.  This is the only button press
     ever needed.  The returned ``local_code`` is saved to
     ``z18_local_code.json`` so that every later run (and z18web.py /
     z18ctl.py) can ``reauthorize`` silently.
  3. the SSH public key is uploaded with the raw-transfer RPCs
     (``put_init`` / ``put_raw`` / ``put_term``);
  4. ``copy_ssh_id(filepath)`` -- the firmware appends the key to
     ``/var/ssh/authorized_keys`` and starts sshd immediately.  ``/var`` is a
     persistent UBIFS volume, so SSH access survives reboots *and* firmware
     updates.

Why the official MakerBot Print app reports "unauthenticated": it goes through
the (discontinued) MakerBot cloud.  ``authorize`` without a ``makerbot_token``
is the account-less local flow that the LCD setup wizard itself uses, and it
still works on firmware 2.6.3.

Usage::

    python3 z18_enable_ssh.py                   # printer at Z18_HOST (default 192.168.2.15)
    Z18_HOST=10.0.0.42 python3 z18_enable_ssh.py

Environment:
    Z18_HOST     printer IP address
    Z18_SSH_KEY  private key to install (default ./z18_key, generated if missing)
    Z18_USER     name shown on the LCD prompt (default <user>-<hostname>)

Afterwards::

    ssh -i z18_key -o HostKeyAlgorithms=+ssh-rsa root@<printer-ip>

Undo::

    python3 z18ctl.py rpc clear_ssh_id '{"filepath": "/var/ssh/authorized_keys"}'
"""
import binascii
import getpass
import json
import os
import secrets
import socket
import subprocess
import sys

import z18ctl

# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #

HOST = z18ctl.HOST
PORT = z18ctl.PORT
HERE = z18ctl.HERE
KEY_FILE = os.environ.get("Z18_SSH_KEY") or os.path.join(HERE, "z18_key")
PUBKEY_FILE = KEY_FILE + ".pub"
LOCALCODE_FILE = z18ctl.LOCALCODE_FILE

# File-transfer RPCs are chrooted under /home on the printer.
REMOTE_NAME = "z18_id.pub"
REMOTE_ABS = "/home/" + REMOTE_NAME

# The username is what the LCD prompt displays and what later reauthorize
# calls must repeat, so it is stored alongside the local_code.
USERNAME = os.environ.get("Z18_USER") or (
    getpass.getuser() + "-" + socket.gethostname().split(".")[0])

# How long to wait for the user to press the dial on the LCD prompt.
AUTHORIZE_TIMEOUT_S = 120


# --------------------------------------------------------------------------- #
# Steps                                                                       #
# --------------------------------------------------------------------------- #

def ensure_keypair() -> None:
    """Create ``KEY_FILE``/``PUBKEY_FILE`` if they do not exist yet.

    The printer runs OpenSSH 6.2p2, which predates ed25519 support, so an
    ECDSA P-256 key is generated.  The key has no passphrase because the web
    panel uses it unattended.
    """
    if os.path.exists(PUBKEY_FILE):
        return
    print("[*] generating SSH keypair ->", KEY_FILE)
    subprocess.run(["ssh-keygen", "-q", "-t", "ecdsa", "-b", "256", "-N", "",
                    "-C", "z18", "-f", KEY_FILE], check=True)


def authenticate(z: z18ctl.Z18) -> None:
    """Reach privilege level 2, reusing a saved local_code when possible.

    A saved code is tried first (no button needed).  If there is none or the
    printer rejects it (factory reset, different username), a fresh
    ``authorize`` is issued and the user must confirm on the LCD.
    """
    if os.path.exists(LOCALCODE_FILE):
        with open(LOCALCODE_FILE) as fh:
            cred = json.load(fh)
        try:
            print("[*] trying reauthorize (no button needed)...")
            z.call("reauthorize", {"username": cred["username"],
                                   "local_secret": cred["local_secret"],
                                   "local_code": cred["local_code"]}, 30)
        except Exception as exc:
            print("[!] reauthorize failed (%s); doing a fresh authorize" % exc)
        else:
            print("[*] reauthorized.")
            return

    local_secret = secrets.token_hex(16)
    print("\n>>> Waiting for approval on the printer: press the dial on the Z18 LCD now "
          "(%d s max).\n" % AUTHORIZE_TIMEOUT_S)
    res = z.call("authorize", {"username": USERNAME, "local_secret": local_secret},
                 AUTHORIZE_TIMEOUT_S)
    with open(LOCALCODE_FILE, "w") as fh:
        json.dump({"username": USERNAME,
                   "local_secret": local_secret,
                   "local_code": res.get("local_code")}, fh)
    os.chmod(LOCALCODE_FILE, 0o600)         # it is a credential: owner-only
    print("[*] authorized. local_code saved -> %s (future runs need no button)"
          % LOCALCODE_FILE)


def upload_pubkey(z: z18ctl.Z18, pub: bytes) -> None:
    """Send the public key to ``/home/z18_id.pub`` with the raw transfer RPCs.

    ``put_raw`` is special: the file bytes follow the JSON request on the same
    socket, which :meth:`z18ctl.Z18.call` handles through its ``raw`` argument.
    """
    fid = 1
    length = len(pub)
    crc = binascii.crc32(pub) & 0xffffffff
    print("[*] uploading pubkey -> %s (%d bytes)" % (REMOTE_ABS, length))
    z.call("put_init", {"file_path": REMOTE_NAME, "file_id": fid,
                        "block_size": length, "length": length}, 30)
    z.call("put_raw", {"file_id": fid, "length": length}, 30, raw=pub)
    z.call("put_term", {"file_id": fid, "length": length, "crc": crc}, 30)
    print("[*] upload ok (crc=%d)" % crc)


def main() -> None:
    """Run the whole setup sequence."""
    ensure_keypair()
    with open(PUBKEY_FILE, "rb") as fh:
        pub = fh.read()

    z = z18ctl.Z18(HOST, PORT, timeout=15)
    info = z.call("handshake", {"username": USERNAME, "host_version": "1.0.0"}, 15)
    print("[*] connected:", info.get("machine_name"), "fw", info.get("firmware_version"))

    authenticate(z)
    upload_pubkey(z, pub)

    # copy_ssh_id installs the key and starts sshd right away; because
    # /var/ssh/authorized_keys now exists, the stock S50sshd also starts sshd
    # on every subsequent boot.
    print("[*] copy_ssh_id ...")
    z.call("copy_ssh_id", {"filepath": REMOTE_ABS}, 30)
    print("\n[OK] SSH key installed and sshd started.\n")
    print("connect:  ssh -i %s -o HostKeyAlgorithms=+ssh-rsa root@%s" % (KEY_FILE, HOST))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("\n[ERROR]", exc)
        sys.exit(1)
