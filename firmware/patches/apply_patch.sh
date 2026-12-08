#!/usr/bin/env bash
# Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
# SPDX-License-Identifier: MIT
# Apply (or revert) a kaiten source patch on the running printer over SSH.
# The rootfs is a read-only UBIFS: we remount rw, back up the original to
# /home/firmware_patch_backup/, patch, byte-compile for python3.4, remount ro,
# then restart kaiten AND the LCD UI (the UI shows "Disconnected" otherwise).
#
# Usage:  ./apply_patch.sh <patch-file>            # apply
#         ./apply_patch.sh --revert <patch-file>   # restore the backup
# Env:    Z18_HOST (default 192.168.2.15), Z18_SSH_KEY (default ../../web/z18_key)
#
# NOTE: a firmware update rewrites the rootfs and removes the patch; the
# settings override (firmware/settings) survives because it lives in /home.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOST="${Z18_HOST:-192.168.2.15}"
KEY="${Z18_SSH_KEY:-$HERE/../../web/z18_key}"
SSH=(ssh -i "$KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null -o HostKeyAlgorithms=+ssh-rsa "root@$HOST")

REVERT=0
[ "${1:-}" = "--revert" ] && { REVERT=1; shift; }
PATCH="${1:?patch file}"
# the patch header names the target file
TARGET="$(grep -m1 '^+++ b/' "$PATCH" | sed 's#^+++ b/#/#')"
[ -n "$TARGET" ] || { echo "cannot find '+++ b/<path>' in $PATCH"; exit 1; }
BASE="$(basename "$TARGET")"
echo "[*] target on printer: $TARGET"

if [ "$REVERT" = 1 ]; then
  "${SSH[@]}" "set -e; mount -o remount,rw /; cp /home/firmware_patch_backup/$BASE $TARGET; \
    python3 -m py_compile $TARGET; mount -o remount,ro / || true; echo restored"
else
  # patch is applied locally against a copy pulled from the printer, so the
  # printer itself needs no `patch` binary (busybox lacks it).
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  "${SSH[@]}" "cat $TARGET" > "$TMP/$BASE"
  if grep -q 'timeseries_ignore_failure' "$TMP/$BASE" && grep -q 'timeseries_ignore_failure' "$PATCH"; then
    echo "[*] already patched"; exit 0; fi
  patch -p0 -o "$TMP/$BASE.new" "$TMP/$BASE" <(sed -e "s#^--- a/.*#--- $TMP/$BASE#" -e "s#^+++ b/.*#+++ $TMP/$BASE#" "$PATCH")
  "${SSH[@]}" "mkdir -p /home/firmware_patch_backup; [ -f /home/firmware_patch_backup/$BASE ] || cp $TARGET /home/firmware_patch_backup/$BASE"
  "${SSH[@]}" "mount -o remount,rw /; cat > $TARGET" < "$TMP/$BASE.new"
  "${SSH[@]}" "set -e; python3 -m py_compile $TARGET; mount -o remount,ro / || true; echo patched"
fi
echo "[*] restarting kaiten + LCD UI (takes ~60 s; LCD shows FINISHING STARTUP)"
"${SSH[@]}" "/etc/init.d/S05Kaiten stop; sleep 3; /etc/init.d/S05Kaiten start; sleep 5; /etc/init.d/S07BotUI restart" || true
echo "[*] done"
