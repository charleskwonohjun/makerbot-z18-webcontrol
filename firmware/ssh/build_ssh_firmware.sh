#!/usr/bin/env bash
# Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
# SPDX-License-Identifier: MIT
# Z18 SSH-enabled firmware builder — RUN ON LINUX AS ROOT.
# Rebuilds the UBIFS rootfs with sshd enabled, repackages the update zip.
#
# Needs: mtd-utils (mkfs.ubifs), python3 + ubi_reader, zip, coreutils.
#   Debian/Ubuntu/WSL:  apt-get update && apt-get install -y mtd-utils python3-pip zip && pip3 install ubi_reader
#
# Usage:
#   sudo ./build_ssh_firmware.sh ORIGINAL_FW.zip PUBKEY_FILE S50sshd_FILE OUTPUT_FW.zip
set -euo pipefail

IN_ZIP="$(realpath "${1:?original firmware zip}")"
PUBKEY="$(realpath "${2:?authorized_keys public key file}")"
S50="$(realpath "${3:?modified S50sshd file}")"
OUT_ZIP="${4:?output zip path}"
case "$OUT_ZIP" in /*) : ;; *) OUT_ZIP="$PWD/$OUT_ZIP" ;; esac

# UBIFS geometry (parsed from the stock Z18 2.6.3 rootfs superblock)
MIN_IO=4096
LEB=1040384
MAX_LEB=300
FANOUT=8
COMPR=lzo

command -v mkfs.ubifs >/dev/null || { echo "ERROR: mkfs.ubifs missing (install mtd-utils)"; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "ERROR: run as root (need to restore ownership/devnodes)"; exit 1; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
echo "[*] workdir: $WORK"

echo "[*] unzip firmware"
mkdir -p "$WORK/zip"; (cd "$WORK/zip" && unzip -oq "$IN_ZIP")
[ -f "$WORK/zip/rootfs" ] && [ -f "$WORK/zip/uImage" ] || { echo "ERROR: zip missing rootfs/uImage"; exit 1; }

echo "[*] extract rootfs UBIFS -> tree (as root, metadata preserved)"
mkdir -p "$WORK/tree"
ubireader_extract_files -k -o "$WORK/tree" "$WORK/zip/rootfs"
# ubireader nests output under the image name; find the real root (has etc/ + bin/)
ROOT="$(dirname "$(find "$WORK/tree" -maxdepth 4 -type d -name init.d -path '*/etc/*' | head -1)")"
ROOT="$(dirname "$ROOT")"   # .../etc/init.d -> .../etc -> root
[ -d "$ROOT/etc/init.d" ] && [ -d "$ROOT/bin" ] || { echo "ERROR: could not locate rootfs tree root"; exit 1; }
echo "    root = $ROOT"

echo "[*] apply SSH modifications"
install -m 644 -o root -g root "$PUBKEY" "$ROOT/etc/mb_authorized_keys"
install -m 755 -o root -g root "$S50"    "$ROOT/etc/init.d/S50sshd"
# sshd_config: add ECDSA host key line if absent
if ! grep -q '^HostKey /var/ssh/ssh_host_ecdsa_key' "$ROOT/etc/sshd_config"; then
  sed -i 's#^HostKey /var/ssh/ssh_host_rsa_key#HostKey /var/ssh/ssh_host_rsa_key\nHostKey /var/ssh/ssh_host_ecdsa_key#' "$ROOT/etc/sshd_config"
fi
grep '^HostKey' "$ROOT/etc/sshd_config" | sed 's/^/    /'

echo "[*] mkfs.ubifs (new rootfs)"
mkfs.ubifs -r "$ROOT" -m $MIN_IO -e $LEB -c $MAX_LEB -f $FANOUT -x $COMPR -o "$WORK/rootfs.new"
ls -l "$WORK/rootfs.new"

echo "[*] assemble new zip (drop signature -> prints 'unknown firmware' prompt on LCD)"
mkdir -p "$WORK/out"
cp "$WORK/zip/manifest.json" "$WORK/out/manifest.json"
cp "$WORK/zip/uImage"        "$WORK/out/uImage"
cp "$WORK/rootfs.new"        "$WORK/out/rootfs"
# hash = sha256( rootfs || uImage )  (MANIFEST order: rootfs, uImage)
cat "$WORK/out/rootfs" "$WORK/out/uImage" | sha256sum | awk '{print $1}' > "$WORK/out/hash"
echo "    hash = $(cat "$WORK/out/hash")"
( cd "$WORK/out" && zip -X -q "$OUT_ZIP" manifest.json rootfs uImage hash )
echo "[*] DONE -> $OUT_ZIP"
unzip -l "$OUT_ZIP"
