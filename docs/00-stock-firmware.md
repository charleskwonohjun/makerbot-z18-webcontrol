# 00 · Getting the stock firmware and taking it apart

Nothing in this repository contains MakerBot's firmware. Every procedure that
needs it — the SSH image builder, reading the `kaiten` sources, writing new
patches — starts from the **stock update package you download yourself**. This
page explains where it comes from, how to check it, and how to get the files
out of it.

The firmware is Copyright © MakerBot Industries, LLC. Download it for the
printer you own. Do not mirror the zip or commit it anywhere (the repository's
`.gitignore` blocks `*.zip`, `rootfs`, `uImage`, `hash` and `signature`).

## 1. Where the firmware comes from

There are three official routes. They all end with the same file.

| Route | How | Notes |
|---|---|---|
| **A. The printer's own update server** (recommended) | `python3 firmware/fetch_stock_firmware.py` | Uses the exact endpoints the firmware polls: `https://firmware.makerbot.com/bwfw/list.json` (catalogue with MD5s) and `https://firmware.makerbot.com/bwfw/<file>`. Verified working in December 2026. |
| **B. MakerBot / UltiMaker support site** | Article *"Replicator series – Firmware"* at [support.makerbot.com](https://support.makerbot.com/s/article/Latest-Firmware-for-5th-Generation-Printer) → *Replicator Z18 → Download Firmware* | Same zip. The page is a Salesforce app and needs JavaScript. |
| **C. MakerBot Print desktop app** | *Printer → Utilities → Firmware Update* downloads it in the background | The app is also the tool you flash with (see 01). It stores downloads in its cache; route A is easier if you want the file itself. |

The server catalogue lists every Z18 release from 1.1.0 (2014) to the last
one. The releases that matter:

| Version | Released | File | MD5 (from `list.json`) |
|---|---|---|---|
| **2.6.3.736** (latest, used by this project) | 2023-05-18 | `firmware_replicator_z18_release_2_6_3_736_6.zip` | `73350a894612a793dc6b50beafbdb4df` |
| 2.6.2.734 | 2020-03-05 | `firmware_replicator_z18_release_2_6_2_734_6.zip` | `6b792e84872f1d2380f191ad1c31e2a3` |
| 2.6.1.724 | 2017-08-08 | `firmware_replicator_z18_release_2_6_1_724_6.zip` | `d1261aa9b9ec616b5b943e49fe890cfa` |

SHA-256 of the 2.6.3.736 zip as downloaded from route A (64 506 144 bytes):

```
e8a513055d30d6a0dda2f4cb8fed0cbe00a6cf84800c32d836ab465b11cbcd28
```

```bash
cd firmware
python3 fetch_stock_firmware.py --list                 # what the server offers
python3 fetch_stock_firmware.py                        # newest Z18 release -> ./firmware_replicator_z18_release_2_6_3_736_6.zip
python3 fetch_stock_firmware.py --version 2.6.3.736    # a specific one
python3 fetch_stock_firmware.py --verify ../some.zip   # check a file you already have
```

The script checks the MD5 against the catalogue, recomputes the package's
internal `hash`, and prints the SHA-256 so you can compare with the value above.

Doing it by hand instead:

```bash
curl -O https://firmware.makerbot.com/bwfw/firmware_replicator_z18_release_2_6_3_736_6.zip
md5 firmware_replicator_z18_release_2_6_3_736_6.zip        # macOS (Linux: md5sum)  -> 73350a89…
```

Quirk: the CDN answers **403** to Python's default `Python-urllib/…` User-Agent
(curl, wget, browsers and an empty header are fine). The script therefore sends
its own User-Agent; if you write your own downloader, set one.

## 2. What is inside the package

```
firmware_replicator_z18_release_2_6_3_736_6.zip
├── manifest.json   379 B    product, version [2,6,3,736], supported_machines (pid 6 / vid 9153), release notes
├── rootfs          82 MiB   UBIFS image of /, read-only on the device
├── uImage          2.7 MiB  Linux kernel (U-Boot image)
├── hash            64 B     hex sha256(rootfs ‖ uImage)   — concatenated in that order
└── signature       213 B    GPG signature over "Hash: SHA256\n\n<hash>"
```

How the printer validates it (`kaiten/processes/firmwareburningprocess.py`):

1. `manifest.json` must list the printer's pid/vid.
2. `hash` must equal `sha256(rootfs ‖ uImage)`.
3. `signature` is checked with `gpgv` against the trusted keyring on the
   device. If it is **missing or bad the update still proceeds** after the user
   confirms *"unknown firmware"* on the LCD. That is what makes the SSH image in
   [01](01-firmware-ssh.md) possible without MakerBot's signing key.

Check 2 by hand:

```bash
unzip -q firmware_replicator_z18_release_2_6_3_736_6.zip -d stock
cat stock/rootfs stock/uImage | shasum -a 256 | cut -d' ' -f1   # must equal:
cat stock/hash
```

## 3. Extracting files from the rootfs

### 3.1 Over SSH from a running printer (easiest)

If you already have SSH ([01](01-firmware-ssh.md)), the rootfs is mounted and
readable — no tools needed:

```bash
S="ssh -i web/z18_key -o HostKeyAlgorithms=+ssh-rsa root@192.168.2.15"
$S 'tar czf - /usr/lib/python3.4/site-packages/kaiten /usr/settings /etc' > z18_fw_tree.tgz
$S 'cat /usr/lib/python3.4/site-packages/kaiten/activities/zhomeactivity.py' > zhomeactivity.py
```

### 3.2 From the zip, on Linux (needed for the image builder)

UBIFS can only be unpacked with Linux tools. On macOS or Windows run them in a
Debian container (`docker run --rm -it --privileged -v "$PWD":/w -w /w debian`).

```bash
apt-get update && apt-get install -y mtd-utils python3-pip zip unzip
pip3 install ubi_reader                      # provides ubireader_*

unzip -q firmware_replicator_z18_release_2_6_3_736_6.zip -d stock
ubireader_display_info stock/rootfs          # geometry: min I/O 4096, LEB 1040384, max LEB 300 ...
ubireader_extract_files -k -o tree stock/rootfs   # -k keeps permissions/owners; run as root
```

`ubireader_extract_files` nests the output under the image name; the real root
is the directory that contains `bin/`, `etc/` and `usr/`:

```
tree/<image-id>/rootfs/
├── etc/init.d/            S05Kaiten, S07BotUI, S50sshd ...
├── etc/sshd_config
├── usr/lib/python3.4/site-packages/kaiten/     RPC server, processes, activities
├── usr/lib/python3.4/site-packages/libmachine/ pymachine.py (motion API)
├── usr/settings/          stock JSON settings (overridden by /home/settings on the device)
└── usr/bin/printerpanel   Qt LCD UI
```

Files worth reading first: `kaiten/server.py` (RPC method table),
`kaiten/processes/*.py`, `kaiten/activities/zhomeactivity.py`,
`usr/settings/firmware_update_settings.json`, `usr/settings/*profile*.json`.

### 3.3 Just the kernel or the manifest

`uImage` has a 64-byte U-Boot header followed by a compressed kernel;
`binwalk uImage` or `mkimage -l uImage` shows the details. `manifest.json` is
plain text.

## 4. Rebuilding (pointer)

Re-creating a flashable `rootfs` from a modified tree is covered by
[01 · route B](01-firmware-ssh.md) and `firmware/ssh/build_ssh_firmware.sh`. The
geometry used there (`-m 4096 -e 1040384 -c 300 -f 8 -x lzo`) was read from the
stock image's superblock with `ubireader_display_info`; always re-check it if
you start from a different release.
