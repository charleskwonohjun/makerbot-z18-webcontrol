#!/usr/bin/env python3
"""
fetch_stock_firmware -- download and verify a stock MakerBot Replicator Z18 firmware.

Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
SPDX-License-Identifier: MIT

The printer itself polls ``https://firmware.makerbot.com/bwfw/list.json`` and
downloads ``https://firmware.makerbot.com/bwfw/<path>`` (see
``/usr/settings/firmware_update_settings.json`` on the device).  This script
uses exactly the same endpoints, so it keeps working as long as the printer's
own update check does, and it needs nothing but the Python standard library.

The firmware is Copyright (c) MakerBot Industries, LLC.  Download it for the
printer you own; do not mirror or redistribute the files.

Usage::

    python3 fetch_stock_firmware.py --list                 # every Z18 release on the server
    python3 fetch_stock_firmware.py                        # download the newest Z18 release
    python3 fetch_stock_firmware.py --version 2.6.3.736    # download a specific one
    python3 fetch_stock_firmware.py --verify stock.zip     # check a zip you already have

Each download is checked against the ``md5sum`` published in ``list.json`` and
against the package's own ``hash`` member (``sha256(rootfs || uImage)``); the
SHA-256 of the whole zip is printed so you can compare it with the value in
``docs/00-stock-firmware.md``.
"""
import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile

SERVER = "https://firmware.makerbot.com"
LIST_PATH = "/bwfw/list.json"
DOWNLOAD_PATH = "/bwfw/"

# USB product id of the Replicator Z18 in manifest.json -> supported_machines.
Z18_PID = 6

CHUNK = 1 << 20  # 1 MiB read size for hashing and downloading

# The CDN in front of firmware.makerbot.com answers 403 to Python's default
# "Python-urllib/x.y" User-Agent while accepting curl, browsers and an empty
# header.  Identify this tool honestly instead.
USER_AGENT = "makerbot-z18-webcontrol/1.0 (+https://github.com/charleskwonohjun/makerbot-z18-webcontrol)"


def _open(url: str, timeout: int):
    """urlopen with the User-Agent the firmware CDN accepts."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


# --------------------------------------------------------------------------- #
# Server catalogue
# --------------------------------------------------------------------------- #
def fetch_list(pid: int = Z18_PID) -> list:
    """Return the catalogue entries whose manifest supports the given USB pid.

    Each entry looks like ``{"manifest": {...}, "md5sum": "...", "path": "x.zip"}``
    and is returned sorted by version, oldest first.
    """
    with _open(SERVER + LIST_PATH, 30) as resp:
        catalogue = json.loads(resp.read().decode("utf-8"))

    def supports(entry: dict) -> bool:
        machines = entry.get("manifest", {}).get("supported_machines", [])
        return any(m.get("pid") == pid for m in machines)

    entries = [e for e in catalogue if supports(e)]
    entries.sort(key=lambda e: e["manifest"]["version"])
    return entries


def version_string(entry: dict) -> str:
    """``[2, 6, 3, 736]`` -> ``"2.6.3.736"``."""
    return ".".join(str(x) for x in entry["manifest"]["version"])


def print_list(entries: list) -> None:
    """Human-readable table of the available releases."""
    print("%-11s %-11s %-34s %s" % ("version", "released", "md5sum", "file"))
    for e in entries:
        m = e["manifest"]
        print("%-11s %-11s %-34s %s" % (version_string(e), m.get("release_date") or "-",
                                         e["md5sum"], e["path"]))


# --------------------------------------------------------------------------- #
# Download and verification
# --------------------------------------------------------------------------- #
def download(entry: dict, dest: str) -> None:
    """Stream the zip to ``dest`` with a simple progress line."""
    url = SERVER + DOWNLOAD_PATH + entry["path"]
    print("[*] GET", url)
    with _open(url, 60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            block = resp.read(CHUNK)
            if not block:
                break
            out.write(block)
            done += len(block)
            if total:
                sys.stdout.write("\r    %5.1f %%  (%d / %d bytes)" % (100.0 * done / total, done, total))
                sys.stdout.flush()
    print()


def file_digest(path: str, algo: str) -> str:
    """Hex digest of a whole file, read in chunks."""
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def verify_package(path: str, expected_md5: str = None) -> bool:
    """Check a firmware zip; prints each result and returns True when all pass.

    1. optional: MD5 of the zip equals the catalogue's ``md5sum``;
    2. the zip contains manifest.json, rootfs, uImage and hash;
    3. ``hash`` == sha256(rootfs || uImage), which is what the printer checks
       in ``firmwareburningprocess.py`` before flashing.
    The GPG ``signature`` member is not verified here (MakerBot's public key is
    only on the device, in root's gpg keyring); the printer itself reports a
    bad/missing signature as the "unknown firmware" prompt.
    """
    ok = True
    print("[*] sha256(zip) =", file_digest(path, "sha256"))
    if expected_md5:
        md5 = file_digest(path, "md5")
        good = md5 == expected_md5
        ok &= good
        print("[%s] md5(zip) = %s (catalogue: %s)" % ("OK" if good else "FAIL", md5, expected_md5))

    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        required = {"manifest.json", "rootfs", "uImage", "hash"}
        missing = required - names
        if missing:
            print("[FAIL] zip is missing:", ", ".join(sorted(missing)))
            return False
        manifest = json.loads(z.read("manifest.json").decode("utf-8"))
        print("[*] manifest: %s %s (%s)" % (manifest.get("product"),
                                            ".".join(str(x) for x in manifest.get("version", [])),
                                            manifest.get("release_date", "?")))
        h = hashlib.sha256()
        for member in ("rootfs", "uImage"):          # order matters: rootfs first
            with z.open(member) as fh:
                for block in iter(lambda: fh.read(CHUNK), b""):
                    h.update(block)
        inner = z.read("hash").decode("ascii").strip()
        good = h.hexdigest() == inner
        ok &= good
        print("[%s] hash member = sha256(rootfs || uImage)" % ("OK" if good else "FAIL"))
        print("[*] signature member:", "present" if "signature" in names else "absent (unsigned build)")
    return ok


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Download / verify stock Replicator Z18 firmware")
    ap.add_argument("--list", action="store_true", help="list the releases on the server and exit")
    ap.add_argument("--version", help="release to download, e.g. 2.6.3.736 (default: newest)")
    ap.add_argument("--out", help="output file or directory (default: original file name here)")
    ap.add_argument("--verify", metavar="ZIP", help="verify an existing zip instead of downloading")
    ap.add_argument("--pid", type=int, default=Z18_PID,
                    help="USB product id to filter on (default %d = Replicator Z18)" % Z18_PID)
    args = ap.parse_args()

    if args.verify:
        # Try to match the file against the catalogue for the md5 check; work
        # offline if the server cannot be reached.
        expected = None
        try:
            for e in fetch_list(args.pid):
                if e["path"] == os.path.basename(args.verify):
                    expected = e["md5sum"]
        except Exception as exc:  # noqa: BLE001 - offline verification is fine
            print("[!] catalogue unavailable (%s); skipping md5 check" % exc)
        return 0 if verify_package(args.verify, expected) else 1

    entries = fetch_list(args.pid)
    if not entries:
        print("no releases found for pid", args.pid)
        return 1
    if args.list:
        print_list(entries)
        return 0

    if args.version:
        matches = [e for e in entries if version_string(e) == args.version]
        if not matches:
            print("version %s not on the server; use --list" % args.version)
            return 1
        entry = matches[0]
    else:
        entry = entries[-1]

    dest = args.out or entry["path"]
    if os.path.isdir(dest):
        dest = os.path.join(dest, entry["path"])
    download(entry, dest)
    good = verify_package(dest, entry["md5sum"])
    print("[%s] %s" % ("DONE" if good else "FAILED", dest))
    return 0 if good else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (urllib.error.URLError, OSError, zipfile.BadZipFile) as exc:
        print("error:", exc, file=sys.stderr)
        sys.exit(2)
