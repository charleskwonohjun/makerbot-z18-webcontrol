#!/usr/bin/env python3
"""
apply_settings -- push printer_settings_overrides.json to the Z18 with set_config.

Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
SPDX-License-Identifier: MIT

``set_config`` deep-merges the given object into
``/home/settings/printer_settings.json``, the user-level override of the
read-only defaults in ``/usr/settings``.  Nothing is flashed and SSH is not
needed: only the ``local_code`` saved by ``web/z18_enable_ssh.py``.  Because
``/home`` is a persistent volume, the overrides survive firmware updates.

Usage::

    python3 apply_settings.py                      # apply the shipped overrides
    python3 apply_settings.py my_overrides.json    # apply another file
    python3 apply_settings.py --show               # print the printer's current config
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# The RPC client lives next to the web panel; make it importable from here.
sys.path.insert(0, os.path.join(HERE, "..", "..", "web"))
import z18ctl  # noqa: E402

DEFAULT_OVERRIDES = os.path.join(HERE, "printer_settings_overrides.json")


def main() -> None:
    """Connect, then either dump the live config or merge an overrides file."""
    z = z18ctl.connect()

    if "--show" in sys.argv:
        print(json.dumps(z.call("get_config", {}, 30), indent=2, ensure_ascii=False))
        return

    # First positional argument (if any) is the overrides file.
    path = next((a for a in sys.argv[1:] if not a.startswith("--")), DEFAULT_OVERRIDES)
    with open(path) as fh:
        cfg = json.load(fh)
    cfg.pop("_comment", None)        # documentation only; never send it

    print("[*] set_config <-", path)
    print(z.call("set_config", {"config": cfg}, 30))
    print("[OK] merged into /home/settings/printer_settings.json")


if __name__ == "__main__":
    main()
