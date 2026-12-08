# firmware/patches — kaiten source patches (applied over SSH)

> **Third-party copyright:** the patch targets `kaiten`, part of the MakerBot Replicator Z18 firmware, Copyright (c) MakerBot Industries, LLC. Context lines quoted in the patch remain MakerBot's; only the added lines are MIT-licensed. See [NOTICE](../../NOTICE).

```
./apply_patch.sh kaiten-zhomeactivity-ignore-fine-home-failure.patch            # apply
./apply_patch.sh --revert kaiten-zhomeactivity-ignore-fine-home-failure.patch   # restore backup
```
Needs `web/z18_key` (or `Z18_SSH_KEY`) and `Z18_HOST`. The script backs the original up to
`/home/firmware_patch_backup/` on the printer, byte-compiles, and restarts kaiten + the LCD UI.
Patches live on the read-only rootfs and are lost on a firmware update — just re-run.

Details: [docs/02-firmware-patches.md](../../docs/02-firmware-patches.md).
