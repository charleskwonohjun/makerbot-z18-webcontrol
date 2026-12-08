# 01 · Getting root SSH on the Replicator Z18

Everything else in this repo (LCD mirror, reboot/power-off, source patches)
needs a root shell on the printer. There are two ways to get one. **Use route A
unless the dial is already dead and you cannot confirm the one-time prompt.**

Target firmware: `2.6.3.736` (birdwing platform, 2023-05-18, "Security
Improvements"). Other 2.x versions are very likely identical in the relevant
parts, but were not tested.

## What the stock firmware already contains

Facts that make this possible (all read from the rootfs on the device):

* `sshd` (OpenSSH 6.2p2) and `/etc/sshd_config` are **already installed**, with
  `PermitRootLogin yes`, `PubkeyAuthentication yes`,
  `AuthorizedKeysFile /var/ssh/authorized_keys`.
* `/etc/init.d/S50sshd` starts sshd at boot **only if `/var/ssh/authorized_keys`
  exists and is non-empty**.
* `/var` is a separate, persistent UBIFS volume (`ubi0:var`). Flashing a firmware
  update rewrites the rootfs but leaves `/var` alone → an installed key survives updates.
* The RPC service (`kaiten`, Python 3.4) exposes `copy_ssh_id(filepath)`: it appends
  the given file to `/var/ssh/authorized_keys` and starts sshd immediately.
  `clear_ssh_id(filepath)` removes it.
* The web server on port 80 (apache) has directory indexing on `/home` and
  serves files from it (handy for the camera, see 05-internals).

## Route A — no flash: `copy_ssh_id` over the network (recommended)

```bash
cd web
Z18_HOST=<printer-ip> python3 z18_enable_ssh.py
```

What happens:

1. TLS connection to port **12309** (the "secure" kaiten port; plain 9999 refuses
   `authorize`). The server is 2013-era OpenSSL, so the client sets
   `DEFAULT:@SECLEVEL=0` and `minimum_version = TLSv1`.
2. `handshake(username, host_version)`.
3. `authorize(username, local_secret)` with **no `makerbot_token`** → this is the
   account-less local flow. The LCD shows an authorization request; **press the dial
   once**. The reply contains a `local_code`; it is stored in
   `web/z18_local_code.json` (mode 600). From now on every tool calls
   `reauthorize(username, local_secret, local_code)` — no button, ever again.
   (The official MakerBot Print app fails with "unauthenticated" because it insists
   on the cloud token flow.)
4. The ECDSA public key (`web/z18_key.pub`, generated on first run; the printer's
   OpenSSH has no ed25519) is pushed with the raw transfer RPCs
   `put_init` → `put_raw` (+ the bytes appended to the JSON) → `put_term` (CRC32).
   Transfer paths are chrooted under `/home`.
5. `copy_ssh_id(filepath="/home/z18_id.pub")` installs it and starts sshd.

Connect:

```bash
ssh -i web/z18_key -o HostKeyAlgorithms=+ssh-rsa root@<printer-ip>
```

Undo: `python3 web/z18ctl.py rpc clear_ssh_id '{"filepath":"/var/ssh/authorized_keys"}'`
(also available as the "Disable SSH" button in the panel).

## Route B — custom firmware with SSH baked in (fallback)

Start by downloading the stock 2.6.3.736 package — see
[00-stock-firmware.md](00-stock-firmware.md) (`python3 firmware/fetch_stock_firmware.py`).

Needed only when you cannot press the dial for the one-time prompt in route A,
and still have **a working LCD + some way to confirm "allow unknown firmware"**
(a second prompt is unavoidable, see below). If neither prompt can be confirmed,
the remaining option is hardware (UART console on the mainboard) — out of scope.

### How firmware verification works (from `kaiten/processes/firmwareburningprocess.py`)

A firmware `.zip` contains `manifest.json`, `rootfs` (UBIFS image), `uImage`
(kernel), `hash` and `signature`.

* `hash` must equal `sha256(rootfs ‖ uImage)` (concatenated in that order).
* `signature` is a GPG signature over `Hash: SHA256\n\n<hash>`, checked with
  `gpgv` against the device's trusted keyring. **If it is missing or invalid,
  the firmware still installs** — the LCD asks the user to allow "unknown
  firmware" and the user must tap allow. So we don't need MakerBot's key; we drop
  the `signature` file and recompute `hash`.

### Modifications (3 files in the rootfs)

| File | Change |
|---|---|
| `/etc/mb_authorized_keys` | new — your public key |
| `/etc/init.d/S50sshd` | replaced by [`firmware/ssh/mods/etc/init.d/S50sshd`](../firmware/ssh/mods/etc/init.d/S50sshd): copies `/etc/mb_authorized_keys` → `/var/ssh/authorized_keys` on every boot, generates RSA **and ECDSA** host keys, starts sshd unconditionally |
| `/etc/sshd_config` | `HostKey /var/ssh/ssh_host_ecdsa_key` added ([patch](../firmware/ssh/mods/etc/sshd_config.patch)) |

### Build (Linux, root)

The rootfs is UBIFS; rebuilding it needs `mkfs.ubifs` (mtd-utils) and
`ubi_reader`, both Linux-only. On macOS use a Debian container
(e.g. `colima start` + `docker run --privileged -v "$PWD":/w -w /w debian`).

```bash
apt-get update && apt-get install -y mtd-utils python3-pip zip && pip3 install ubi_reader
./firmware/ssh/build_ssh_firmware.sh \
    firmware_replicator_z18_release_2_6_3_736_6.zip \   # stock image: see 00-stock-firmware.md
    web/z18_key.pub \
    firmware/ssh/mods/etc/init.d/S50sshd \
    firmware_replicator_z18_release_2_6_3_736_6_SSH.zip
```

The script:

1. unzips, extracts the UBIFS with `ubireader_extract_files -k` (as root so
   ownership, setuid bits, device nodes and symlinks are preserved);
2. applies the three modifications;
3. rebuilds with the **exact geometry of the stock image** (parsed from its
   superblock): `mkfs.ubifs -m 4096 -e 1040384 -c 300 -f 8 -x lzo`;
4. writes `hash = sha256(rootfs ‖ uImage)`, drops `signature`, zips
   `manifest.json rootfs uImage hash`.

Sanity checks worth doing before flashing: file count of the new tree = stock + 1
(`/etc/mb_authorized_keys`); `ls -l` of `/bin/busybox`, `/dev`, `/etc/init.d`
unchanged; `unzip -l` shows four members; recomputing the hash independently matches.

### Flash

Use the MakerBot Print desktop app (*Printer → Update Firmware → from file*), or
`z18ctl.py` — the panel's RPC console exposes the same
`download_and_install_firmware` path only for cloud images, so for a local file use
the app. The LCD will show the **"unknown firmware — allow?"** prompt; confirm it.
The printer reboots into the new rootfs, `S50sshd` installs the key and starts
sshd. `/var` and `/home` (settings, calibration, print history) are untouched.

### Rollback

Flash the original `firmware_replicator_z18_release_2_6_3_736_6.zip` the same way
(it is signed, so no prompt). To also remove the key: `rm /var/ssh/authorized_keys`
over SSH first, or `clear_ssh_id`.

## Afterwards: things worth knowing about the shell

* BusyBox userland: `timeout -t N cmd`, no `grep --include`, no `patch`, no `git`.
* Root filesystem is **read-only**; `mount -o remount,rw /` to edit, `remount,ro` after.
* Python is 3.4.3 — `python3 -c` with large inlined scripts silently printed
  nothing in our tests; put scripts in a file under `/home` and run that.
* `kaiten` (RPC service) = `/etc/init.d/S05Kaiten`; LCD UI (`printerpanel`, Qt/QWS)
  = `/etc/init.d/S07BotUI`. After restarting kaiten **always** restart BotUI too or
  the LCD says "Disconnected". Never `killall python3` — kaiten and the FastCGI
  helpers are Python too.
* Logs: `/home/logs/printer/machine_*.log` (motion / toolhead), `/home/logs/kaiten*`.
