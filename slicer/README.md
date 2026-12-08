# slicer — OrcaSlicer profile + mbotmake Z18 patch

> **Third-party copyright:** `mbotmake-z18.patch` modifies [mbotmake](https://github.com/charely6/mbotmake) (GPL-3.0) and is GPL-3.0. The `.makerbot` container format and the bundled profile field names are MakerBot's; see [NOTICE](../../NOTICE).

1. `curl -LO https://raw.githubusercontent.com/charely6/mbotmake/master/mbotmake && patch mbotmake < mbotmake-z18.patch`
2. Edit `orca/process/MakerBotZ18 SmartExtPlus.json` → `post_process` with the real path of that `mbotmake`.
3. `./build_orca_bundle.sh` → `MakerBotZ18.orca_printer` → OrcaSlicer *File → Import → Import Configs*.
4. Slice → Export G-code; the post-process step writes `model.makerbot` next to it → upload in the panel.

`mbotmake-z18.patch` is **GPL-3.0** (it modifies a GPL-3.0 program); everything else here is MIT.
Guide: [docs/04-slicer.md](../docs/04-slicer.md).
