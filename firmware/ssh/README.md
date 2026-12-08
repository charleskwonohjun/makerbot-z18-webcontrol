# firmware/ssh — SSH-enabled firmware builder (fallback route)

> **Third-party copyright:** `mods/etc/init.d/S50sshd` and `mods/etc/sshd_config.patch` are modifications of files from the MakerBot Replicator Z18 firmware, Copyright (c) MakerBot Industries, LLC. The firmware image itself is not redistributed here; obtain it from MakerBot/UltiMaker. Only the modifications are MIT-licensed. See [NOTICE](../../NOTICE).

Prefer the no-flash route (`web/z18_enable_ssh.py`). Use this only if you cannot
confirm the one-time authorisation prompt on the LCD.

Input is the stock 2.6.3.736 package, which is not in this repository:
`python3 ../fetch_stock_firmware.py` downloads and verifies it (see
[docs/00-stock-firmware.md](../../docs/00-stock-firmware.md)).

```
sudo ./build_ssh_firmware.sh ORIGINAL_FW.zip  ../../web/z18_key.pub  mods/etc/init.d/S50sshd  OUT_SSH.zip
```
Linux + root required (mtd-utils `mkfs.ubifs`, `pip3 install ubi_reader`, `zip`).
Flash the result with MakerBot Print; confirm the "unknown firmware" prompt on the LCD.

* `mods/etc/init.d/S50sshd` — replacement init script (installs `/etc/mb_authorized_keys`
  into `/var/ssh/authorized_keys` at boot, generates RSA + ECDSA host keys, always starts sshd).
* `mods/etc/sshd_config.patch` — the one-line `HostKey` addition the script applies with sed.
* `mods/etc/mb_authorized_keys` — your public key; **not shipped**, the script copies it from the pubkey argument.

Full write-up: [docs/01-firmware-ssh.md](../../docs/01-firmware-ssh.md).
