# 03 · The web panel (`web/z18web.py`)

One Python file, standard library only (`http.server`, `ssl`, `json`,
`subprocess`, `zlib`). It runs on any PC on the LAN and is the only thing the
browser talks to; the PC talks to the printer over kaiten JSON-RPC (TLS 12309)
and, for a few features, SSH.

```
browser ──HTTP :8018──▶ z18web.py ──JSON-RPC/TLS :12309──▶ kaiten (printer)
                             │
                             ├──SSH──▶ reboot / poweroff / S07BotUI restart
                             ├──SSH──▶ lcd_helper.py  (fb0 stream + evdev injection)
                             └──HTTP :80──▶ /cam.jpg   (camera snapshot written by capture_image)
```

## Running

```bash
cd web
Z18_HOST=192.168.2.15 python3 z18web.py          # http://<pc-ip>:8018
```

| Env var | Default | Meaning |
|---|---|---|
| `Z18_HOST` | `192.168.2.15` | printer IP |
| `Z18_PORT` | `8018` | listen port (binds 0.0.0.0) |
| `Z18_SSH_KEY` | `web/z18_key` | private key for the SSH-backed features |
| `Z18_LANG` | browser language | force a UI language code (`en`, `ko`, `fr`, `es`, `it`, `zh-Hans`, `zh-Hant`, `ru`) |

There is **no authentication** on the panel — anyone on your LAN can move the
printer. Keep it on a trusted network or put it behind a reverse proxy with auth.

## Connection handling (the part that bit us)

* One RPC connection, guarded by a lock, reconnected once on error. Each
  connection does `handshake` + `reauthorize` with the saved `local_code`.
* kaiten answers a connection's requests **in order**, and `get_axes_position`
  blocks while the motion driver is busy (and on our unit sometimes for minutes:
  "GAP: Query→Await" floods in the machine log, caused by flaky Smart Extruder
  comms). The position therefore runs on a **separate fire-and-poll connection**
  with at most one request in flight; the dashboard shows the last known value
  and a "waiting for motion driver" note instead of stalling.
* Never reconnect after a timed-out request: kaiten keeps a connection with a
  pending request alive, and its `SocketManager` caps at **96 sockets** — after
  that every connection is refused ("Connection reset by peer" during TLS
  handshake). Recovery: `/etc/init.d/S05Kaiten stop` (wait), `start`, then
  `S07BotUI restart`.
* `reboot`, `kill_power`, `restart_ui` are `@raise_priv` (priv-3) methods —
  only callable through the local unix pipe. The panel runs the same shell
  commands over SSH instead (`reboot`; `stty -F /dev/ttyS2 9600 raw; reboot` for
  power-off, which is what the firmware's `kill_power()` does).

## HTTP API

All endpoints return `{"ok": true, "data": …}` or `{"ok": false, "error": …}`.

| Method & path | Body | Action |
|---|---|---|
| `GET /api/status` | | temperatures, position, filament, process, network |
| `GET /api/catalogue` | | RPC method list with parameter names, grouped |
| `GET /api/lcd.png?seq=N` | | long-poll: returns the LCD frame as PNG once a frame newer than `N` exists (header `X-Seq`) |
| `GET /api/cam.jpg` | | takes a camera snapshot and returns the JPEG |
| `POST /api/jog` | `{axis:"x|y|z|a", mm, speed?}` | relative move (`move_axis`) |
| `POST /api/goto` | `{x?,y?,z?,speed?}` | absolute move |
| `POST /api/home` | `{axes:"xyz"}` | `home` |
| `POST /api/park` | | `park` |
| `POST /api/temp` | `{celsius, chamber}` | `preheat` |
| `POST /api/cool` | | `cool` |
| `POST /api/filament` | `{action:"load|unload", temp?, chamber?, tool?}` | `load_filament` / `unload_filament`; chamber 0 keeps the current chamber target |
| `POST /api/level` · `manuallevel` · `calibz` | | levelling processes |
| `POST /api/cancel` | `{force}` | cancel current process |
| `POST /api/leds` | `{state:"on|off"}` | |
| `POST /api/print` | multipart `file`, `plate_clear` | upload (`put_*` RPCs, chrooted to `/home`) then `print` |
| `POST /api/wifiscan` · `wifisaved` · `wificonnect` · `wififorget` | | connman-based WiFi flow |
| `POST /api/sysreboot` · `syskillpower` · `sysrestartui` | | over SSH |
| `POST /api/lcd` | `{op:"rel", n:±k}` / `{op:"press"}` / `{op:"back"}` / `{op:"refresh"}` | dial injection |
| `POST /api/rpc` | `{method, params, timeout?}` | any firmware method |

The process banner buttons call `process_method(method, params)` with whatever
`current_process.methods` lists (e.g. `stop_filament`, `acknowledge_level`,
`continue_leveling`) — those are exactly the prompts the firmware would otherwise
wait for on the dial.

## LCD mirror and virtual dial

Hardware facts (see 05-internals for how they were found):

* `/dev/fb0`: 320 × 480 virtual, RGB565, stride 640; the visible page is the
  first 153 600 bytes (pan 0,0).
* `/dev/input/event0`: rotary encoder, `EV_REL/REL_X`, **−1 = next/down, +1 =
  previous/up**, one count = one menu item.
* `/dev/input/event2`: gpio-keys, routed through the kernel keyboard driver to
  the console tty. **Key 57 (`KEY_SPACE`) = dial push, key 28 (`KEY_ENTER`) = the
  physical Back button on top of the dial.** No `uinput` on this kernel, but
  writing `struct input_event` (`<llHHi`, 16 bytes) directly to the evdev nodes
  is seen by every reader, including the Qt UI.

`z18web.py` uploads [`web/lcd_helper.py`](../web/lcd_helper.py) to
`/home/z18_lcdh.py` and runs it in a single long-lived `ssh` process. The helper
polls the framebuffer every 150 ms and writes `F <len>\n` + the raw frame only
when it changed; the panel converts RGB565 → PNG in pure Python and serves it
through the long-poll endpoint, so the browser sees a new frame within ~0.2 s
of the LCD changing and no bandwidth is used while it is static. Commands
(`rel n`, `key code [hold]`, `frame`) go the other way on stdin.

Behaviour notes:

* On a running-process screen the Back button opens the *Cancel …?* dialog —
  prefer this over a forced `cancel` RPC, which can leave the LCD stuck on the
  old process screen.
* A long dial press (`op:"hold"`, not exposed in the UI) is also interpreted as a
  push on menu screens and can start the highlighted item.
* Jobs started from the web appear on the LCD automatically (kaiten notifies the
  UI); there is no reverse "navigate the LCD to match the web card" yet.

## Internationalisation

* `web/i18n/<code>.json` — flat `{"key": "text"}`; `_lang` is the native name
  shown in the dropdown; `{placeholders}` are substituted by `t(key, vars)`.
* All tables are embedded into the page at load; selection order: `localStorage`
  → `Z18_LANG` → `navigator.languages` (zh-TW/HK/MO → `zh-Hant`, other zh →
  `zh-Hans`) → `en`. Missing keys fall back to English.
* Static text carries `data-t` (textContent), `data-tt` (title), `data-tp`
  (placeholder) or `data-ta` (alt). Dynamic strings use `t()`.
* **Adding a language** = copy `en.json`, translate, save as `<code>.json`,
  restart the panel. Check it with:

  ```bash
  cd web/i18n && python3 -c "import json;e=json.load(open('en.json'));d=json.load(open('xx.json'));print(set(e)^set(d) or 'ok')"
  ```

## Camera

`capture_image(output_file="/home/cam.jpg")` makes the printer save a JPEG from
the chamber camera; the panel fetches it from the printer's apache
(`http://<printer>/cam.jpg`) and proxies it, so the browser never talks to the
printer directly. One frame takes 1–2 s; the "live" mode re-captures every 3 s.
The camera is mounted sideways on the Z18, hence the rotate button (remembered
per browser).
