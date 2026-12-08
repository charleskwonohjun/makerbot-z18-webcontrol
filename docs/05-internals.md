# 05 · Replicator Z18 internals (reverse-engineering notes)

Everything below was established on firmware 2.6.3.736 by reading the device's
own Python sources over SSH and by experiment. Treat it as a field guide, not a
spec.

## Platform

* SoC Linux ("birdwing"), BusyBox userland, Python **3.4.3**, Qt/QWS LCD UI.
* Services: `S05Kaiten` (RPC + process engine, Python), `S07BotUI`
  (`printerpanel`, Qt), apache on :80 (static `/home`, dir indexing — CVE-2014-9699),
  connman (network), sshd (dormant until a key exists, see 01).
* Rootfs: read-only UBIFS (`mkfs.ubifs -m 4096 -e 1040384 -c 300 -f 8 -x lzo`);
  `/var` (ssh keys, logs) and `/home` (settings, things, logs, camera) persistent.
* Ports: **9999** plain JSON-RPC (limited), **12309** TLS JSON-RPC (required for
  `authorize`), unix pipe = priv-3 (local only).

## kaiten JSON-RPC

* JSON-RPC 2.0, **no framing** — objects are concatenated on the socket; parse with
  `json.JSONDecoder.raw_decode` on a growing buffer. The server also sends
  notifications and server→client requests (e.g. `register_lcd` prompts) on the
  same socket; skip anything whose `id` isn't yours.
* Privilege levels: 0 after connect, **2 after `authorize`/`reauthorize`**,
  3 only on the local pipe. `@raise_priv` methods (`reboot`, `kill_power`,
  `restart_ui`, `resume_boot`) answer "method not found" at priv-2.
* `authorize(username, local_secret)` without `makerbot_token` → LCD prompt →
  returns `local_code`; `reauthorize(username, local_secret, local_code)` → silent.
* ~120 exposed methods; `web/z18web.py` → `PARAMS` lists them with parameter
  names (`client`/`callback` args are injected by the server and omitted).
* Machine access: `machine_query_command` / `machine_action_command` take
  `machine_func` and `params` as a **dict of kwargs** (not a list) and call
  `getattr(pymachine, func)(**params)`. `pymachine` is pure Python
  (`libmachine/pymachine.py`); only `destroy_parser_interface` is blacklisted.
  Useful functions: `move_axis(axis, point_mm, mm_per_second, relative)`,
  `move(point_mm=[x,y,z,a], mm_per_second, relative=[4 bools])`,
  `get_axes_position()`, `get_temperature(index)`, `get_filament_presence(index)`.
  Axes: x=0 y=1 z=2 a=3 (extruder) b=4.
* Build volume 300 × 305 × 457 mm, start position (145.5, 130, 0.2).
* File transfer: `put_init(file_path, file_id, block_size, length)`,
  `put_raw(file_id, length)` **immediately followed by the raw bytes on the same
  socket**, `put_term(file_id, length, crc)` (CRC32). Paths are chrooted under
  `/home`. `print(filepath="/home/x.makerbot", ensure_build_plate_clear)`.
* `set_config({"config": {...}})` deep-merges into `/home/settings/printer_settings.json`.
* `capture_image(output_file)` writes a JPEG; `request_camera_stream` exists but
  the simple snapshot + apache fetch is enough.
* Processes (`current_process` in `get_system_information`) expose `methods`
  (e.g. `stop_filament`, `acknowledge_level`) callable through
  `process_method(method, params)`, plus `cancellable` and `progress`.
* Connection slots: `SocketManager` max **96**; a connection with an unanswered
  request stays counted. Don't reconnect-on-timeout in a loop.

## LoadFilament / heater behaviour

* `load_filament(tool_index, temperature_settings=[nozzle, chamber])` — if
  `temperature_settings` is `None` the profile's `print_temperature_default` is
  used. The preheat step waits **only for the tool heater**; the extrusion step
  runs 3 × `load_distance` moves (~90 s) and ends by itself; `stop_filament` is
  optional.
* `preheat(temperature_settings)` waits for **all** active heaters; the timeout is
  the max of the active heaters' `wait_for_target_timeout` (chamber: 30 min).
* Error **55** `heater_rise_watchdog`: < 10 °C/min rise → abort. Error **1001**
  `toolhead_not_heating`: `wait_for_target_timeout` (minutes) exceeded. Error
  **80** `no_filament`: harmless.
* Measured on our unit: cold → 200 °C ≈ 6–7 min; the nozzle plateaus at ~205 °C;
  chamber 40–50 °C preheat (~3–4 °C/min) noticeably helps the nozzle.

## Z homing

`kaiten/activities/zhomeactivity.py`: coarse endstop home, then a fine home that
records HES time-series and retries `home.timeseries_retries` (5) times before
`bad_hes_waveforms`. Each retry returns to the reference point and re-homes
(slow). See 02 for the override + patch.

## LCD and input (for the mirror / virtual dial)

* `/dev/fb0`: 320 × 480 virtual RGB565, line stride 640 bytes, panning at (0,0);
  the visible 320 × 240 frame is the first 153 600 bytes. Console in
  `KD_GRAPHICS`, keyboard mode `MEDIUMRAW`.
* `printerpanel` is started with `QWS_KEYBOARD="RotaryDial:/dev/input/event0 TTY"`:
  rotation comes from the **rotary-encoder** evdev node (`EV_REL`, `REL_X`,
  −1 = down/next, +1 = up/previous), buttons from **gpio-keys** on
  `/dev/input/event2` through the kernel keyboard → console tty path.
* Key codes: **57 `KEY_SPACE` = dial push**, **28 `KEY_ENTER` = the physical Back
  button above the dial** (strings in the binary: "Use the top button to go
  back.", `ButtonHoldEventFilter/holdTriggered`), 14 `KEY_BACKSPACE` does nothing
  visible.
* Injection: write `struct.pack('<llHHi', 0, 0, type, code, value)` + a
  `SYN_REPORT` (`0,0,0`) to the evdev node; all readers (including Qt) receive it.
  No `uinput` module on this kernel.
* Hold (long press) is handled by the UI; a dial hold on a menu also acts as a
  push (it started an *Unload* during testing). Back on a process screen = cancel
  dialog. A forced RPC `cancel` can leave the LCD on the old screen; a BotUI-only
  restart once broke button delivery until a full reboot (which takes ~60 s at
  *FINISHING STARTUP*).

## Firmware update package

`manifest.json` (`version [2,6,3,736]`, `supported_machines pid 6 / vid 9153`),
`rootfs`, `uImage`, `hash = sha256(rootfs ‖ uImage)`, `signature` (GPG, verified
with `gpgv`; if missing/invalid the LCD asks to allow "unknown firmware" and
proceeds). The printer polls `https://firmware.makerbot.com/bwfw/list.json` and
downloads from `/bwfw/<file>` (`/usr/settings/firmware_update_settings.json`).
Download/unpack in 00, builder in 01.

## Handy SSH one-liners

```bash
S="ssh -i web/z18_key -o HostKeyAlgorithms=+ssh-rsa root@192.168.2.15"
$S 'cat /home/settings/printer_settings.json'          # effective user overrides
$S 'tail -n 50 /home/logs/printer/machine_*.log'        # motion/toolhead log
$S 'cat /proc/bus/input/devices'                        # input device names
$S 'dd if=/dev/fb0 bs=153600 count=1' > frame.rgb565    # grab one LCD frame
$S '/etc/init.d/S05Kaiten stop; sleep 3; /etc/init.d/S05Kaiten start; sleep 5; /etc/init.d/S07BotUI restart'
```
