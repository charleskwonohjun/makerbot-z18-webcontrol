# 02 · Firmware patches and settings overrides

Two kinds of changes, in order of preference:

1. **Settings overrides** (`firmware/settings/`) — pushed over the network with
   the `set_config` RPC into `/home/settings/printer_settings.json`. No SSH, no
   flash, and because `/home` is persistent they **survive firmware updates**.
2. **Source patches** (`firmware/patches/`) — edits to the firmware's Python
   service `kaiten` on the read-only rootfs, applied over SSH. Lost on a firmware
   update (re-apply with the script).

## 2.1 Settings overrides — `firmware/settings/printer_settings_overrides.json`

```bash
python3 firmware/settings/apply_settings.py            # apply
python3 firmware/settings/apply_settings.py --show     # dump the printer's effective config
```

`set_config({"config": {...}})` deep-merges the object into the user settings
file; it is applied immediately for most keys (heater profile values are read when
the next process starts).

| Key | Value | Why |
|---|---|---|
| `extruder_profiles.mk13.materials.pla.toolheads.bronx.heater.wait_for_target_timeout` (and `mk13_impla / im-pla`) | `10` (minutes, stock 5) | The Smart Extruder+ heater on a Z18 in a cool room climbs ~10 °C/min above 190 °C. Preheat for load/unload timed out → error **1001 `toolhead_not_heating`** ("timed out waiting for preheat 301/300" in `machine_*.log`). |
| `…heater.print_temperature_default` | `200` (stock 215) | Our nozzle stalls at ~205 °C; a load started from the LCD or the MakerBot app (which pass no temperature) used 215 and never reached it. 200 °C loads PLA fine. |
| `home.timeseries_retries` | `1` (stock 5) | Fine Z-home retries re-run the slow HES time-series each time (back to reference point, home again). 1 = fail fast. **0 would always fail.** |
| `home.timeseries_ignore_failure` | `true` | New key read by the patch below. |
| `lights.chamber_on`, `lights.knob_on` | `false` | Personal preference (LEDs off at boot). Delete these two if you want the stock behaviour. |

**Important:** profile values must be overridden under
`extruder_profiles.<profile>.materials.<material>.toolheads.bronx.heater`, not at
the top-level `heater` key — kaiten re-applies the extruder profile over the
settings when a toolhead is detected, so a top-level override is silently replaced.

Error numbers seen while tuning: **55** `heater_rise_watchdog` (rise < 10 °C per
minute → abort; a 40–50 °C chamber preheat helps), **1001** `toolhead_not_heating`
(preheat wait timeout, fixed by the override above), **80** `no_filament` (benign).

## 2.2 Source patch — ignore a failing fine Z-home

File: [`firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch`](../firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch)
Target: `/usr/lib/python3.4/site-packages/kaiten/activities/zhomeactivity.py`

Z homing on the Z18 is two-stage: a coarse home on the endstop, then a "fine"
home that samples the Hall-effect sensor (HES) waveform and retries up to
`home.timeseries_retries` times, raising `bad_hes_waveforms` on failure — which
aborts the home and therefore every print start. On a unit with a noisy sensor
that happens constantly. The patch adds 7 lines: when
`home.timeseries_ignore_failure` is true, log a warning and return the coarse
result (identical to what the firmware does when `do_fine_home=False`; the Z
frame has not moved since the coarse home so no extra motion is needed).

```bash
./firmware/patches/apply_patch.sh firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch
./firmware/patches/apply_patch.sh --revert firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch
```

The script pulls the file from the printer, applies the patch **locally** (BusyBox
has no `patch`), backs the original up to `/home/firmware_patch_backup/`, remounts
`/` read-write, writes the new file, runs `python3 -m py_compile` (so the `.pyc`
in `__pycache__` matches), remounts read-only, then restarts `S05Kaiten` and
`S07BotUI`. The LCD shows *FINISHING STARTUP* for about a minute.

Verify: `grep -c timeseries_ignore_failure /usr/lib/python3.4/site-packages/kaiten/activities/zhomeactivity.py` over SSH → `1`, then `home` from the panel; on a failed fine home the machine log now contains `HOME: fine z-home failed … ignoring`.

## 2.3 Writing further patches

* Everything interesting is Python: `/usr/lib/python3.4/site-packages/kaiten/`
  (RPC server, processes, activities), `libmachine/pymachine.py` (motion API),
  `/usr/settings/` (stock JSON settings, overridden by `/home/settings/`).
* Keep patches minimal and gated by a config key so the stock behaviour is one
  `set_config` away.
* Always back up (`apply_patch.sh` does), always `py_compile`, always restart both
  services.
* A BotUI-only restart over SSH once left the dial/button input path dead until a
  full reboot — if the LCD stops reacting after a restart, `reboot`.
