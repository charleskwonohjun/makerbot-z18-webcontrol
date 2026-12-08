# firmware/settings — printer settings overrides (no flash, no SSH)

```
python3 apply_settings.py            # push printer_settings_overrides.json via set_config
python3 apply_settings.py --show     # dump the printer's effective config
```
Merged into `/home/settings/printer_settings.json`; survives reboots and firmware updates.
What each key does: [docs/02-firmware-patches.md](../../docs/02-firmware-patches.md).
