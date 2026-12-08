# web/

| File | Purpose |
|---|---|
| `z18web.py` | Browser control panel. `Z18_HOST=<ip> python3 z18web.py` → http://<pc-ip>:8018 |
| `z18ctl.py` | Command-line equivalent / shared `Z18` RPC client class |
| `z18_enable_ssh.py` | One-time: authorise this PC (one dial press) + install the SSH key via `copy_ssh_id` |
| `lcd_helper.py` | Uploaded to the printer by `z18web.py`; streams the LCD framebuffer and injects dial/button events |
| `i18n/*.json` | UI strings: en, ko, fr, es, it, zh-Hans, zh-Hant, ru — add a file to add a language |

Generated at runtime and **git-ignored** (secrets): `z18_key`, `z18_key.pub`, `z18_local_code.json`.

See [docs/03-web-panel.md](../docs/03-web-panel.md).
