# 04 · Printing from a modern slicer (OrcaSlicer → `.makerbot`)

The Z18 only accepts `.makerbot` files. MakerBot's own slicer (MakerBot Print /
miracle-grue) still runs but is frozen; a current slicer gives far better
toolpaths. The chain used here:

```
OrcaSlicer (Marlin flavour, absolute E, origin at bed centre)
   └─ post-processing script ─▶ mbotmake -orca -Z18 -SmartExtPlus  ─▶ model.makerbot
                                                                      └─▶ panel "Upload & print"  (or z18ctl.py print)
```

## The `.makerbot` format (as reverse-engineered from a real file)

A `.makerbot` is a **zip** containing:

* `meta.json` — `bot_type: "z18_6"`, `tool_type: "mk13"` (Smart Extruder+),
  material, bounding box, duration/extrusion estimates and a full `miracle_config`
  block (the stock slicer settings; the printer only reads a few fields such as
  the start position `{x:145.5, y:130, z:0.2}`).
* `print.jsontoolpath` — a JSON array of commands, G-code-equivalent:
  ```json
  {"command":{"function":"move","metadata":{"relative":{"a":false,"x":false,"y":false,"z":false}},
              "parameters":{"a":12.34,"feedrate":80.0,"x":10.0,"y":-5.0,"z":0.2},"tags":["Infill"]}}
  {"command":{"function":"set_toolhead_temperature","parameters":{"temperature":200}}}
  {"command":{"function":"comment","parameters":{"comment":"..."}}}
  ```
  `feedrate` is mm/s, `a` is the absolute extruder position in mm.
* `thumbnail_55x40.png`, `thumbnail_110x80.png`, `thumbnail_320x200.png`.

A reference file produced by MakerBot Print is the best way to check a
converter's output: compare `meta.json` keys and the first few commands.

## mbotmake (Z18 patch)

[charely6/mbotmake](https://github.com/charely6/mbotmake) (GPL-3.0) converts
Marlin G-code to `.makerbot` for the 5th-gen / Mini / Replicator+. Our patch
([`slicer/mbotmake-z18.patch`](../slicer/mbotmake-z18.patch), GPL-3.0) adds the
Z18 and lets it run on Python 3.9:

```bash
curl -LO https://raw.githubusercontent.com/charely6/mbotmake/master/mbotmake
patch mbotmake < slicer/mbotmake-z18.patch
python3 mbotmake -Z18 -SmartExtPlus model.gcode      # -> model.makerbot (use -SmartExt for the non-Plus extruder)
```

Changes: `MachineType.Z18`, `metaJsonZ18()` (`bot_type z18_6`, start position
from the real sample), `-Z18` flag, and `match` → `if/elif` (`match` needs
Python ≥ 3.10; macOS ships 3.9).

## OrcaSlicer profile

`slicer/orca/` holds the three JSON presets; `slicer/build_orca_bundle.sh`
zips them into `MakerBotZ18.orca_printer` for *File → Import → Import Configs*.
Before building, put the real path of your patched `mbotmake` into
`process/MakerBotZ18 SmartExtPlus.json` → `post_process`.

If you prefer to set the printer up by hand:

| Setting | Value |
|---|---|
| G-code flavor | **Marlin 2** |
| Printable area | origin at the **centre**: `-150,-152.5` → `150,152.5` (300 × 305 mm) |
| Max print height | **457 mm** |
| Nozzle | 0.4 mm |
| Use relative E distances | **off** (mbotmake needs absolute E) |
| Start G-code | the stock Orca Marlin start is fine; keep `M104`/`M109` so the converter sees the temperature |
| Post-processing script | `/usr/bin/python3 "/path/to/mbotmake" -orca -Z18 -SmartExtPlus` |
| Filament | PLA 200 °C first/other layers (see 02 — this nozzle stalls ~205 °C), fan 40 % max, max volumetric speed 7 mm³/s |
| Process | 0.2 mm layers, 0.3 mm first layer, outer wall 20 mm/s, inner 25, infill 40, first layer 20, tree supports on build plate only |

Speeds are deliberately conservative: the Smart Extruder+ is a weak heater and a
Bowden-less direct drive with modest flow.

## Printing

* Panel: drag the `.makerbot` onto the *Print* card → *Upload & print*. The file is
  uploaded with the `put_*` transfer RPCs (chrooted to `/home`) and started with
  `print(filepath, ensure_build_plate_clear)`. Tick *Show the "build plate clear"
  prompt* only if you want to confirm on the LCD/dial.
* CLI: `python3 web/z18ctl.py print model.makerbot`.
* First print: a small calibration object, watch the first layers. Coordinates
  or start-gcode may need a tweak for your unit; adhesion on the unheated Z18
  bed usually wants a brim and a 40–50 °C chamber preheat.
