#!/usr/bin/env python3
"""
z18web — browser control panel for the MakerBot Replicator Z18.

Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
SPDX-License-Identifier: MIT

Runs a small web server on your computer. Open it in any browser on the LAN
(phone / tablet / desktop) to drive every firmware function over the printer's
kaiten JSON-RPC (buttonless, via the saved local_code), plus a live mirror of
the printer's LCD with a virtual jog dial (over SSH).

Features: system/network status, motion/homing, temperature, filament,
levelling / Z-offset, print + queue + Z-pause, LED / sound / LCD, WiFi,
statistics, maintenance, camera snapshots, LCD mirror + dial injection, and a
raw RPC console that can call every firmware method.

Prerequisite (once, needs ONE knob press):   python3 z18_enable_ssh.py
Run:        python3 z18web.py                # then open http://<this-pc-ip>:8018
Env vars:   Z18_HOST (printer IP, default 192.168.2.15)
            Z18_PORT (listen port, default 8018)
            Z18_SSH_KEY (private key, default ./z18_key)
            Z18_LANG (default UI language code, default: browser language)
            Z18_DEBUG (set to 1 to log every HTTP request to stderr)

Architecture
------------
* One process, Python standard library only.  ``ThreadingHTTPServer`` serves
  the single-page UI (``INDEX_HTML``) and a small JSON API under ``/api/``.
* Printer RPC goes through ``z18ctl.Z18`` (TLS JSON-RPC, port 12309).  One
  shared, lazily opened connection is used for everything except the axis
  position, which has a dedicated connection (see ``_poll_pos``) because the
  firmware answers requests strictly in order and ``get_axes_position`` can
  block for a long time while the motion driver is busy.
* Privileged firmware methods (reboot, power-off, UI restart) are not callable
  over the network, so they are run as shell commands over SSH using the key
  that ``z18_enable_ssh.py`` installed.
* The LCD mirror keeps one long-lived SSH session running ``lcd_helper.py`` on
  the printer.  The helper streams framebuffer snapshots and injects evdev
  events (dial rotation / button presses) on request.  See ``LcdMirror``.
* UI text is looked up in ``web/i18n/<code>.json``; every table is embedded
  in the page and the browser picks the language.
"""
import email.parser
import email.policy
import glob
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import z18ctl

HERE = z18ctl.HERE
AXES = z18ctl.AXES                       # axis letter -> firmware axis index
LISTEN = ("0.0.0.0", int(os.environ.get("Z18_PORT", "8018")))
DEBUG = os.environ.get("Z18_DEBUG", "") not in ("", "0")

# ---------------------------------------------------------------------------
# SSH helper (for the few things the network RPC cannot do)
# ---------------------------------------------------------------------------
# reboot / kill_power / restart_ui are decorated @raise_priv in the firmware:
# they require privilege level 3, which only the local unix pipe gets.  A
# network client tops out at level 2 after authorize(), so the RPC server
# answers "method not found".  Root SSH is available (installed through the
# firmware's own copy_ssh_id RPC by z18_enable_ssh.py), so we run the very
# same shell commands the firmware's reboot()/kill_power() would run.
SSH_KEY = os.environ.get("Z18_SSH_KEY") or os.path.join(HERE, "z18_key")
SSH_OPTS = [
    "-i", SSH_KEY,
    "-o", "BatchMode=yes",                      # never prompt for a password
    "-o", "StrictHostKeyChecking=accept-new",   # the printer's host key changes after a reflash
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "ConnectTimeout=6",
    "-o", "HostKeyAlgorithms=+ssh-rsa",         # the 2014-era dropbear/openssh only has an RSA host key
]


def _ssh_cmd(remote_cmd):
    """Build the argv for running ``remote_cmd`` as root on the printer."""
    return ["ssh"] + SSH_OPTS + ["root@%s" % z18ctl.HOST, remote_cmd]


def _ssh_run(remote_cmd, timeout=10):
    """Run a shell command on the printer and return rc/stdout/stderr.

    A timeout is reported as success: the commands used here (reboot,
    power-off) drop the SSH connection before ssh can read a reply, which is
    exactly the expected outcome.
    """
    try:
        r = subprocess.run(_ssh_cmd(remote_cmd), capture_output=True, text=True, timeout=timeout)
        return {"rc": r.returncode, "stdout": r.stdout.strip(), "stderr": r.stderr.strip()}
    except subprocess.TimeoutExpired:
        return {"rc": None, "note": "connection dropped (command was delivered)"}


# ---------------------------------------------------------------------------
# Printer RPC connection
# ---------------------------------------------------------------------------
# A single authenticated connection shared by all HTTP worker threads, guarded
# by _lock so requests and replies never interleave on the socket.  It is
# opened lazily and dropped on any socket error; the next call reconnects.
# The firmware keeps at most 96 client sockets, and a socket with an
# unanswered request stays counted, so connections are deliberately reused
# rather than opened per request.
_lock = threading.Lock()
_conn = {"z": None}


def _get():
    """Return the shared connection, opening and authenticating it if needed."""
    z = _conn["z"]
    if z is not None:
        return z
    z = z18ctl.Z18()
    z.handshake()
    z.auth()                      # reauthorize with the saved local_code: no button press
    _conn["z"] = z
    return z


def rpc(fn):
    """Run ``fn(connection)`` under the lock; reconnect once on a socket error."""
    with _lock:
        for attempt in (1, 2):
            try:
                return fn(_get())
            except (ConnectionError, OSError, TimeoutError):
                _conn["z"] = None
                if attempt == 2:
                    raise
        return None


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def act_status(_=None):
    """Snapshot of everything the dashboard shows (polled every few seconds)."""
    def f(z):
        si = z.call("get_system_information", {}, 20)
        th = si.get("toolheads", {}) or {}
        ex = (th.get("extruder") or [{}])[0]
        ch = (th.get("chamber") or [{}])[0]
        try:
            net = z.call("network_state", {}, 10)
        except Exception:
            net = None               # network_state is optional eye-candy; never fail status for it
        pos, pos_stale = _poll_pos()
        return {
            "name": si.get("machine_name"), "bot_type": si.get("bot_type"),
            "machine_type": si.get("machine_type"), "ip": si.get("ip"),
            "fw": si.get("firmware_version"), "api": si.get("api_version"),
            "process": si.get("current_process"),
            "sound": si.get("sound"), "auto_unload": si.get("auto_unload"),
            "ext_cur": ex.get("current_temperature"), "ext_tgt": ex.get("target_temperature"),
            "filament": ex.get("filament_presence"), "ext_err": ex.get("error"),
            "tool_present": ex.get("tool_present"), "tool_id": ex.get("tool_id"),
            "cham_cur": ch.get("current_temperature"), "cham_tgt": ch.get("target_temperature"),
            "door_open": ch.get("door_open"),
            "pos": pos, "pos_stale": pos_stale, "net": net,
        }
    return rpc(f)


# Axis position runs on its own connection, fire-and-poll.  kaiten answers a
# connection's requests in order, and get_axes_position blocks while the
# motion driver is busy (homing, a long move) -- waiting on it would stall
# the whole status call, and reconnecting on every timeout would leak the
# printer's 96 connection slots (a socket with a pending request stays
# alive).  So: at most one request in flight; read the reply if it has
# arrived within 0.5 s, otherwise report the last known value as stale.
_pos = {"z": None, "pending": None, "val": None}


def _poll_pos():
    """Return ``(position, stale)`` without ever blocking for long."""
    p = _pos
    try:
        if p["z"] is None:
            p["z"] = z18ctl.connect()
            p["pending"] = None
        z = p["z"]
        if p["pending"] is None:
            # Send the request ourselves instead of z.call(), which would wait.
            z.id += 1
            p["pending"] = z.id
            z.s.sendall(json.dumps({
                "jsonrpc": "2.0", "method": "machine_query_command",
                "params": {"machine_func": "get_axes_position", "params": {}},
                "id": z.id,
            }).encode())
        deadline = time.time() + 0.5
        while time.time() < deadline:
            try:
                o = z._recv(max(0.05, deadline - time.time()))
            except socket.timeout:
                break
            if isinstance(o, dict) and o.get("id") == p["pending"]:
                p["pending"] = None
                if "result" in o:
                    p["val"] = o["result"]
                    return p["val"], False
                break                 # error reply: keep the old value, mark stale
    except (ConnectionError, OSError):
        p["z"] = None                 # reconnect on the next poll
    return p["val"], True


# ---------------------------------------------------------------------------
# Curated actions (one function per /api/<name> POST; ``p`` is the JSON body)
# ---------------------------------------------------------------------------
def act_jog(p):
    """Relative move of one axis.  Z defaults to 3 mm/s, X/Y/A to 50 mm/s."""
    axis = p["axis"]
    mm = float(p["mm"])
    speed = float(p.get("speed") or (3 if axis == "z" else 50))
    return rpc(lambda z: z.action("move_axis", name="jog", ignore_tool_errors=True,
                                  axis=AXES[axis], point_mm=mm, mm_per_second=speed, relative=True))


def act_goto(p):
    """Absolute move; axes missing from the request keep their current value."""
    def f(z):
        cur = z.query("get_axes_position")
        pt = [float(p.get("x", cur[0])), float(p.get("y", cur[1])), float(p.get("z", cur[2])), 0.0]
        return z.action("move", name="goto", ignore_tool_errors=True,
                        point_mm=pt, mm_per_second=float(p.get("speed", 80)),
                        relative=[False, False, False, False])
    return rpc(f)


def act_home(p):
    """Home the given axes (any subset of x/y/z), without preheating."""
    axes = [c for c in str(p.get("axes", "xyz")).lower() if c in "xyz"]
    return rpc(lambda z: z.call("home", {"axes": axes, "preheat": False}, 120))


def act_park(_):
    """Move the gantry to the firmware's park position."""
    return rpc(lambda z: z.call("park", {}, 120))


def act_temp(p):
    """Set nozzle / chamber targets (0 switches a heater off)."""
    ext = int(p.get("celsius", 0))
    cham = int(p.get("chamber", 0))
    return rpc(lambda z: z.call("preheat", {"temperature_settings": [ext, cham]}, 30))


def act_cool(_):
    """Switch every heater off."""
    return rpc(lambda z: z.call("cool", {"ignore_tool_errors": True}, 30))


def act_filament(p):
    """Start the firmware's load / unload filament process."""
    tool = int(p.get("tool", 0))
    method = "load_filament" if p.get("action") == "load" else "unload_filament"

    def f(z):
        ts = None                     # None -> the extruder profile's default temperature
        if p.get("temp"):
            cham = int(p.get("chamber") or 0)
            if not cham:
                # load_filament sets every heater, so passing 0 here would switch
                # off a chamber the user preheated separately; keep its target.
                si = z.call("get_system_information", {}, 20)
                ch = ((si.get("toolheads") or {}).get("chamber") or [{}])[0]
                cham = int(ch.get("target_temperature") or 0)
            ts = [int(p["temp"]), cham]
        return z.call(method, {"tool_index": tool, "temperature_settings": ts}, 300)
    return rpc(f)


def act_level(_):
    """Start assisted bed levelling (the firmware guides via the LCD / process methods)."""
    return rpc(lambda z: z.call("assisted_level", {}, 600))


def act_manuallevel(_):
    """Start manual bed levelling."""
    return rpc(lambda z: z.call("manual_level", {}, 600))


def act_calibz(_):
    """Start the Z-offset calibration routine."""
    return rpc(lambda z: z.call("calibrate_z_offset", {}, 600))


def act_cancel(p):
    """Cancel the current process; ``force`` skips the firmware's confirmation."""
    return rpc(lambda z: z.call("cancel", {"force": bool(p.get("force"))}, 60))


def act_leds(p):
    """Turn the chamber and dial LEDs on or off together."""
    on = p.get("state") == "on"
    return rpc(lambda z: z.call("enable_leds" if on else "disable_leds",
                                {("enable_knob" if on else "disable_knob"): True,
                                 ("enable_chamber" if on else "disable_chamber"): True}, 20))


def act_print(local_path, plate_clear=False):
    """Upload a .makerbot file and start printing it.

    The transfer RPCs are chrooted to /home on the printer, so the uploaded
    file ends up at /home/<basename> and that is the path handed to print().
    """
    def f(z):
        remote = z.upload(local_path, remote_name=os.path.basename(local_path))
        return z.call("print", {"filepath": remote, "ensure_build_plate_clear": bool(plate_clear)}, 120)
    return rpc(f)


# ---------------------------------------------------------------------------
# WiFi flow: scan -> pick -> password -> connect
# ---------------------------------------------------------------------------
def _connman_services(z):
    """Return connman services as a list of ``[path, props]`` pairs.

    The firmware returns the list JSON-encoded inside a string; tolerate
    either representation.
    """
    raw = z.call("connman_get_services", {}, 15)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    return raw or []


def act_wifiscan(p):
    """Scan for access points; merge in connected / saved state from connman."""
    def f(z):
        aps = z.call("wifi_scan", {"force_rescan": bool(p.get("force_rescan", True))}, 25) or []
        # One entry per SSID, keeping the strongest instance of each.
        best = {}
        for a in aps:
            name = a.get("name") or "(hidden)"
            if name not in best or (a.get("strength") or 0) > (best[name].get("strength") or 0):
                best[name] = a
        # Which SSID is connected right now, and which ones connman remembers.
        connected_name = None
        saved = {}
        try:
            for path, props in _connman_services(z):
                if props.get("Type") != "wifi":
                    continue
                if props.get("State") in ("ready", "online"):
                    connected_name = props.get("Name")
                if props.get("Favorite"):
                    saved[props.get("Name") or path] = path
        except Exception:
            pass
        out = []
        for name, a in best.items():
            out.append({
                "name": name, "path": a.get("path"), "strength": a.get("strength"),
                "locked": a.get("password") == "required",
                "connected": name == connected_name,
                "saved": name in saved,
            })
        out.sort(key=lambda x: (not x["connected"], -(x["strength"] or 0)))
        return out
    return rpc(f)


def act_wifisaved(_=None):
    """List the networks connman has stored credentials for."""
    def f(z):
        out = []
        for path, props in _connman_services(z):
            if props.get("Type") == "wifi" and props.get("Favorite"):
                out.append({"name": props.get("Name") or path, "path": path,
                            "connected": props.get("State") in ("ready", "online")})
        return out
    return rpc(f)


def act_wificonnect(p):
    """Connect to a service path (from the scan) with an optional password."""
    path = p["path"]
    pw = p.get("password") or ""
    name = p.get("name") or ""
    return rpc(lambda z: z.call("wifi_connect", {"path": path, "password": pw, "name": name}, 45))


def act_wififorget(p):
    """Remove a saved network."""
    return rpc(lambda z: z.call("wifi_forget", {"path": p["path"]}, 15))


# ---------------------------------------------------------------------------
# Reboot / power-off / UI restart, over SSH (RPC needs priv-3; see top of file)
# ---------------------------------------------------------------------------
def act_sysreboot(_=None):
    """Reboot the printer."""
    _conn["z"] = None                 # the printer is about to drop every connection anyway
    return _ssh_run("reboot")


def act_syskillpower(_=None):
    """Power the printer off (same sequence as the firmware's kill_power()).

    The power IC listens on /dev/ttyS2; configuring the port and issuing a
    reboot makes the board power down instead of restarting.
    """
    _conn["z"] = None
    return _ssh_run("stty -F /dev/ttyS2 9600 raw; reboot")


def act_sysrestartui(_=None):
    """Restart the LCD UI process (printerpanel) without touching kaiten."""
    _conn["z"] = None
    return _ssh_run("/etc/init.d/S07BotUI restart")


# ---------------------------------------------------------------------------
# LCD mirror + dial injection
# ---------------------------------------------------------------------------
# The LCD UI (printerpanel, Qt/QWS) draws to /dev/fb0 -- 320x240 RGB565, the
# first page of a 320x480 virtual buffer -- and reads the jog dial from
# /dev/input/event0 (EV_REL / REL_X, +-1 per detent) and the buttons from
# /dev/input/event2 (gpio-keys: KEY_SPACE=57 is the dial push, KEY_ENTER=28
# the Back button above it).  Writing input_event structs to those evdev
# nodes delivers the events to every reader, including Qt, so a broken dial
# can be replaced from the browser.
#
# One persistent SSH session runs lcd_helper.py on the printer.  Its stdout
# carries "F <len>\n" + raw framebuffer bytes whenever the screen changes and
# "E <msg>\n" on injection errors; its stdin takes "rel <n>", "key <code>
# [hold]" and "frame" commands.  Browsers long-poll /api/lcd.png?seq=N and get
# the next frame as PNG as soon as it differs from the one they already have.
LCD_W, LCD_H = 320, 240
LCD_HELPER_FILE = os.path.join(HERE, "lcd_helper.py")
LCD_HELPER_REMOTE = "/home/z18_lcdh.py"


def _rgb565_png(raw):
    """Convert one RGB565 framebuffer page to an 8-bit RGB PNG (stdlib only).

    Each 16-bit pixel is expanded to 8-bit channels (5/6/5 bits scaled to
    0-255); each scanline is prefixed with PNG filter byte 0 (none) and the
    whole image is deflated into a single IDAT chunk.
    """
    rows = []
    for y in range(LCD_H):
        row = bytearray(1)            # filter type 0 for this scanline
        pixels = struct.unpack("<%dH" % LCD_W, raw[y * LCD_W * 2:(y + 1) * LCD_W * 2])
        for px in pixels:
            row += bytes((((px >> 11) & 31) * 255 // 31,
                          ((px >> 5) & 63) * 255 // 63,
                          (px & 31) * 255 // 31))
        rows.append(bytes(row))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    ihdr = struct.pack(">IIBBBBB", LCD_W, LCD_H, 8, 2, 0, 0, 0)   # 8-bit, colour type 2 (RGB)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6))
            + chunk(b"IEND", b""))


class LcdMirror:
    """Owns the SSH session to lcd_helper.py and the latest framebuffer frame.

    ``seq`` increases by one for every new frame; clients pass the last seq
    they rendered and ``get_png`` blocks until a newer one exists (long-poll).
    PNG encoding is cached per seq so many browsers cost one conversion.
    """

    def __init__(self):
        self.p = None                 # subprocess.Popen of the ssh session, or None
        self.seq = 0
        self.frame = None             # latest raw RGB565 page
        self.png = None               # PNG of ``frame``, valid when png_seq == seq
        self.png_seq = -1
        self.err = None               # last error text, shown to the browser
        self.cv = threading.Condition()

    def ensure(self):
        """Start (or restart) the helper session if it is not running."""
        with self.cv:
            if self.p is not None and self.p.poll() is None:
                return
            # Upload the helper as a file first: running it through
            # `python3 -c` with the inlined source produced no output on the
            # printer's Python 3.4.
            with open(LCD_HELPER_FILE, "rb") as fh:
                src = fh.read()
            up = subprocess.run(_ssh_cmd("cat > " + LCD_HELPER_REMOTE),
                                input=src, capture_output=True, timeout=20)
            if up.returncode != 0:
                raise RuntimeError("LCD helper upload failed: " + up.stderr.decode(errors="replace").strip())
            self.p = subprocess.Popen(_ssh_cmd("cd / && exec python3 -u " + LCD_HELPER_REMOTE),
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0)
            self.err = None
            threading.Thread(target=self._reader, args=(self.p,), daemon=True).start()

    def _reader(self, p):
        """Background thread: parse the helper's stdout stream into frames."""
        try:
            while True:
                line = p.stdout.readline()
                if not line:
                    break
                if line.startswith(b"F "):
                    n = int(line[2:])
                    buf = b""
                    while len(buf) < n:
                        c = p.stdout.read(n - len(buf))
                        if not c:
                            raise EOFError
                        buf += c
                    with self.cv:
                        self.frame = buf
                        self.seq += 1
                        self.cv.notify_all()
                elif line.startswith(b"E "):
                    self.err = line[2:].decode(errors="replace").strip()
        except Exception:
            pass
        # The session ended (ssh dropped, printer rebooted...). Publish the
        # reason and wake every waiting long-poll so it can report it.
        err = p.stderr.read().decode(errors="replace").strip() if p.stderr else ""
        with self.cv:
            if self.p is p:
                self.p = None
            self.err = err or "LCD helper disconnected"
            self.cv.notify_all()

    def get_png(self, after_seq, wait=8.0):
        """Long-poll: block until a frame newer than ``after_seq`` (or timeout).

        Returns ``(png_bytes, seq)``.  On timeout the current frame is returned
        again so the browser simply re-issues the request.
        """
        self.ensure()
        with self.cv:
            # The very first frame has to wait for the helper upload + ssh login.
            deadline = time.time() + (wait if self.frame is not None else 20.0)
            while (self.frame is None or self.seq <= after_seq) and self.p is not None and time.time() < deadline:
                self.cv.wait(max(0.05, deadline - time.time()))
            if self.frame is None:
                raise RuntimeError(self.err or "no LCD frame yet")
            if self.png_seq != self.seq:
                self.png = _rgb565_png(self.frame)
                self.png_seq = self.seq
            return self.png, self.seq

    def send(self, line):
        """Write one command line to the helper's stdin."""
        self.ensure()
        with self.cv:
            p = self.p
        if p is None:
            raise RuntimeError(self.err or "LCD helper not connected")
        p.stdin.write((line + "\n").encode())
        p.stdin.flush()


_lcd = LcdMirror()
# gpio-keys codes: 57 (KEY_SPACE) = dial push, 28 (KEY_ENTER) = the physical Back button
LCD_KEYS = {"press": 57, "back": 28}


def act_lcd(p):
    """Virtual dial: ``op`` is rel (rotate n detents), press, back, hold or refresh."""
    op = p.get("op")
    if op == "rel":
        n = max(-20, min(20, int(p.get("n", 1))))
        _lcd.send("rel %d" % n)
    elif op in LCD_KEYS:
        _lcd.send("key %d" % LCD_KEYS[op])
    elif op == "hold":
        # Long-press of the dial.  On menu screens the UI also treats it as a
        # plain push (it can start the highlighted item), so the page does not
        # expose it; kept for the RPC console / scripts.
        _lcd.send("key %d %.1f" % (LCD_KEYS["press"], 1.6))
    elif op == "refresh":
        _lcd.send("frame")
    else:
        raise ValueError("unknown lcd op")
    return {"sent": op}


# ---------------------------------------------------------------------------
# Camera
# ---------------------------------------------------------------------------
# capture_image writes a JPEG under /home, which the printer's apache serves at
# http://<printer>/ (directory indexing is on).  We fetch and proxy it so the
# browser only ever talks to this panel.
_cam_lock = threading.Lock()


def act_camera():
    """Take one snapshot with the chamber camera and return the JPEG bytes."""
    with _cam_lock:
        rpc(lambda z: z.call("capture_image", {"output_file": "/home/cam.jpg"}, 30))
        url = "http://%s/cam.jpg?%d" % (z18ctl.HOST, int(time.time() * 1000))
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.read()


# ---------------------------------------------------------------------------
# Generic RPC (the "every firmware method" path used by the console)
# ---------------------------------------------------------------------------
# Methods that take the bot down: a dropped or silent connection means success.
_DROP_OK = {"reboot", "kill_power", "restart_ui", "reset_to_factory"}


def act_rpc(p):
    """Call any firmware method with a JSON-object parameter set."""
    method = p["method"]
    params = p.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object")
    to = float(p.get("timeout") or 60)
    drop = method in _DROP_OK
    if drop:
        to = min(to, 8)               # don't make the user wait for a reply that never comes
    try:
        return rpc(lambda z: z.call(method, params, to))
    except (TimeoutError, ConnectionError, OSError):
        if drop:
            _conn["z"] = None
            return {"note": "command sent (no reply / dropped connection is normal for a reboot)"}
        raise


# POST /api/<name> -> handler(json_body).  Keep in sync with the page's JS.
ACTIONS = {
    "status": act_status, "jog": act_jog, "goto": act_goto, "home": act_home,
    "park": act_park, "temp": act_temp, "cool": act_cool, "filament": act_filament,
    "level": act_level, "manuallevel": act_manuallevel, "calibz": act_calibz,
    "cancel": act_cancel, "leds": act_leds, "rpc": act_rpc, "lcd": act_lcd,
    "wifiscan": act_wifiscan, "wifisaved": act_wifisaved,
    "wificonnect": act_wificonnect, "wififorget": act_wififorget,
    "sysreboot": act_sysreboot, "syskillpower": act_syskillpower,
    "sysrestartui": act_sysrestartui,
}


# ---------------------------------------------------------------------------
# RPC method catalogue (feeds the console's method dropdown)
# ---------------------------------------------------------------------------
# method name -> parameter names, taken from the firmware's own @jsonrpc
# signatures with the server-injected ``client`` / ``callback`` arguments
# dropped.  Firmware 2.6.3.736.
PARAMS = {
    "get_system_information": [], "network_state": [], "get_statistics": [],
    "get_persistent_statistics": [], "get_print_history": [], "get_tool_usage_stats": [],
    "get_machine_config": [], "get_config": [], "get_cloud_services_info": [],
    "get_sound_state": [], "get_queue_status": [], "get_z_adjusted_offset": [],
    "get_available_z_offset_adjustment": [], "has_z_calibration_routine": [],
    "get_unique_identifiers": [], "is_endstop_triggered": [], "ping": [],
    "get_authorized": [], "wifi_signal_strength": ["ssid", "iface"],
    "connman_get_services": [], "get_static_ipv4": ["service_path"],
    "home": ["axes", "preheat"], "park": [], "load_print_tool": ["index"],
    "machine_action_command": ["machine_func", "params", "name", "ignore_tool_errors"],
    "machine_query_command": ["machine_func", "params", "ignore_tool_errors"],
    "machine_query_process": ["machine_func", "params", "name", "ignore_tool_errors"],
    "preheat": ["temperature_settings"], "cool": ["ignore_tool_errors"],
    "load_filament": ["tool_index", "temperature_settings"],
    "unload_filament": ["tool_index", "temperature_settings"], "set_auto_unload": ["unload_case"],
    "assisted_level": [], "manual_level": [], "calibrate_z_offset": [],
    "set_z_adjusted_offset": ["offset"],
    "print": ["filepath", "ensure_build_plate_clear", "transfer_wait"], "print_again": [],
    "cancel": ["force"], "process_method": ["method", "params"], "external_print": ["url", "ensure_build_plate_clear"],
    "library_print": ["layout_id"], "cloud_slice_print": ["url", "ensure_build_plate_clear"],
    "drm_print": ["layout_id"], "enable_check_build_plate": [], "disable_check_build_plate": [],
    "open_queue": ["clear"], "close_queue": [], "clear_queue": [], "execute_queue": [],
    "enable_z_pause": [], "disable_z_pause": [], "set_z_pause_mm": ["z_pause_mm"],
    "clear_z_pause_mm": ["z_pause_mm"], "clear_all_z_pause": [],
    "enable_leds": ["enable_knob", "enable_chamber"],
    "disable_leds": ["disable_knob", "disable_chamber"], "toggle_sound": ["state"],
    "toggle_lcd": ["on"], "reset_lcd": [],
    "set_namuga_resolution": ["width", "height"],
    "wifi_scan": ["force_rescan"], "wifi_connect": ["path", "password", "name"],
    "wifi_disconnect": ["path"], "wifi_forget": ["path"], "wifi_enable": [], "wifi_disable": [],
    "wifi_reset": [],
    "set_static_ipv4": ["service_path", "ip", "netmask", "gateway", "dns", "use_static"],
    "wifi_setup": [], "setup_printer": ["jump_to_wifi_setup"],
    "birdwing_list": ["path"], "capture_image": ["output_file"],
    "request_camera_frame": [], "request_camera_stream": [], "end_camera_stream": [],
    "zip_logs": ["zip_path"], "dump_machine_config": ["path"],
    "copy_ssh_id": ["filepath"], "clear_ssh_id": ["filepath"],
    "run_diagnostics": ["tests"], "firmware_cleanup": [],
    "update_available_firmware": ["only_notify"], "download_and_install_firmware": [],
    "change_machine_name": ["machine_name"], "set_config": ["config"],
    "set_reflector_enabled": ["enabled"], "set_analytics_enabled": ["enabled"],
    "bot_maintained": [], "first_contact": [],
    "reset_to_factory": ["clear_calibration"], "acknowledged": ["error_id"],
    "set_toolhead_error_visibility": ["error", "ignored"],
}

# Console dropdown groups: [i18n key of the group label, [method names]].
# The label is translated in the browser.
GROUPS = [
    ["grp.status", ["get_system_information", "network_state", "get_statistics",
                    "get_persistent_statistics", "get_print_history", "get_tool_usage_stats",
                    "get_machine_config", "get_config", "get_cloud_services_info",
                    "get_sound_state", "get_queue_status", "get_z_adjusted_offset",
                    "get_available_z_offset_adjustment", "has_z_calibration_routine",
                    "get_unique_identifiers", "is_endstop_triggered", "ping", "get_authorized"]],
    ["grp.move", ["home", "park", "load_print_tool", "machine_action_command",
                  "machine_query_command", "machine_query_process", "is_endstop_triggered"]],
    ["grp.temp", ["preheat", "cool"]],
    ["grp.fil", ["load_filament", "unload_filament", "set_auto_unload"]],
    ["grp.level", ["assisted_level", "manual_level", "calibrate_z_offset",
                   "set_z_adjusted_offset", "get_z_adjusted_offset",
                   "get_available_z_offset_adjustment", "has_z_calibration_routine"]],
    ["grp.print", ["print", "print_again", "cancel", "process_method", "external_print", "library_print",
                   "cloud_slice_print", "drm_print", "enable_check_build_plate",
                   "disable_check_build_plate"]],
    ["grp.queue", ["open_queue", "close_queue", "clear_queue", "execute_queue", "get_queue_status"]],
    ["grp.zpause", ["enable_z_pause", "disable_z_pause", "set_z_pause_mm",
                    "clear_z_pause_mm", "clear_all_z_pause"]],
    ["grp.led", ["enable_leds", "disable_leds", "toggle_sound", "get_sound_state",
                 "toggle_lcd", "reset_lcd", "set_namuga_resolution"]],
    ["grp.wifi", ["wifi_scan", "wifi_connect", "wifi_disconnect", "wifi_forget",
                  "wifi_enable", "wifi_disable", "wifi_reset",
                  "set_static_ipv4", "get_static_ipv4", "connman_get_services",
                  "wifi_signal_strength", "wifi_setup", "setup_printer"]],
    ["grp.files", ["birdwing_list", "capture_image", "request_camera_frame",
                   "request_camera_stream", "end_camera_stream", "zip_logs", "dump_machine_config"]],
    ["grp.ssh", ["copy_ssh_id", "clear_ssh_id"]],
    ["grp.system", ["run_diagnostics", "firmware_cleanup",
                    "update_available_firmware", "download_and_install_firmware",
                    "change_machine_name", "set_config", "set_reflector_enabled",
                    "set_analytics_enabled", "bot_maintained", "first_contact",
                    "acknowledged", "set_toolhead_error_visibility", "reset_to_factory"]],
    # Not listed: reboot / kill_power / restart_ui / resume_boot are @raise_priv
    # (priv-3, local pipe only) and unreachable over network RPC -- the first
    # three have SSH-backed buttons instead (act_sysreboot & co).  wifi_tether
    # and wifi_reset_autoconnect are jsonrpc_expose=False, i.e. not registered.
]


# ---------------------------------------------------------------------------
# i18n
# ---------------------------------------------------------------------------
# web/i18n/<code>.json holds one flat {key: text} table per language, plus a
# "_lang" entry with the language's own name for the dropdown.  Every table is
# embedded in the page; the browser picks navigator.language (or the user's
# choice, remembered in localStorage).  Adding a language = adding a file.
def load_langs():
    """Load all i18n tables; English is mandatory as the fallback."""
    langs = {}
    for path in sorted(glob.glob(os.path.join(HERE, "i18n", "*.json"))):
        code = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as f:
            langs[code] = json.load(f)
    if "en" not in langs:
        raise SystemExit("i18n/en.json is missing")
    return langs


LANGS = load_langs()
DEFAULT_LANG = os.environ.get("Z18_LANG", "")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def parse_multipart(content_type, body):
    """Parse a multipart/form-data body into ``{name: (filename or None, bytes)}``.

    Replaces the ``cgi`` module (removed in Python 3.13).  The body is wrapped
    in a minimal MIME message so the stdlib email parser can split it; the
    HTTP policy keeps CRLF semantics and leaves binary payloads untouched.
    """
    head = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % content_type).encode("latin-1")
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
    fields = {}
    if not msg.is_multipart():
        return fields
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name is None:
            continue
        filename = part.get_filename()
        fields[name] = (filename, part.get_payload(decode=True) or b"")
    return fields


class PanelHandler(BaseHTTPRequestHandler):
    """Serves the single-page UI and the JSON API.

    GET  /                     the page (i18n tables embedded)
    GET  /api/catalogue        RPC method catalogue for the console
    GET  /api/status           dashboard snapshot
    GET  /api/lcd.png?seq=N    long-poll for the next LCD frame (X-Seq header)
    GET  /api/cam.jpg          camera snapshot (JPEG)
    POST /api/print            multipart: file=<.makerbot>, plate_clear=0|1
    POST /api/<action>         JSON body -> ACTIONS[action]

    Every JSON reply is ``{"ok": true, "data": ...}`` or
    ``{"ok": false, "error": "...", "trace": "..."}``; errors are returned with
    HTTP 200 so the page can show the firmware's message instead of a generic
    browser error.
    """

    def log_message(self, fmt, *args):
        """Silence per-request logging unless Z18_DEBUG is set."""
        if DEBUG:
            BaseHTTPRequestHandler.log_message(self, fmt, *args)

    def _send(self, code, body, ctype="application/json"):
        """Write a complete response; dicts/lists are JSON-encoded."""
        b = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            page = (INDEX_HTML.replace("__LANGS__", json.dumps(LANGS, ensure_ascii=False))
                              .replace("__DEFAULT_LANG__", json.dumps(DEFAULT_LANG)))
            return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        if self.path.startswith("/api/catalogue"):
            return self._send(200, {"ok": True, "params": PARAMS, "groups": GROUPS})
        if self.path.startswith("/api/status"):
            try:
                return self._send(200, {"ok": True, "data": act_status()})
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)})
        if self.path.startswith("/api/lcd.png"):
            try:
                q = self.path.split("seq=")
                after = int(q[1].split("&")[0]) if len(q) > 1 else -1
                png, seq = _lcd.get_png(after)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Seq", str(seq))
                self.end_headers()
                self.wfile.write(png)
                return
            except Exception as e:
                return self._send(503, {"ok": False, "error": str(e)})
        if self.path.startswith("/api/cam.jpg"):
            try:
                return self._send(200, act_camera(), "image/jpeg")
            except Exception as e:
                return self._send(502, {"ok": False, "error": str(e)})
        return self._send(404, {"ok": False, "error": "not found"})

    def _handle_print_upload(self):
        """POST /api/print: save the uploaded .makerbot locally, upload, print."""
        n = int(self.headers.get("Content-Length", 0))
        fields = parse_multipart(self.headers.get("Content-Type", ""), self.rfile.read(n))
        if "file" not in fields:
            raise ValueError("no file field in upload")
        filename, data = fields["file"]
        tmp = os.path.join(HERE, "_upload_" + os.path.basename(filename or "model.makerbot"))
        with open(tmp, "wb") as fh:
            fh.write(data)
        plate_raw = fields.get("plate_clear", (None, b""))[1]
        plate = plate_raw.decode("utf-8", "ignore") in ("1", "true", "on")
        try:
            return act_print(tmp, plate)
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass

    def do_POST(self):
        try:
            if self.path == "/api/print":
                return self._send(200, {"ok": True, "data": self._handle_print_upload()})
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n) if n else b"{}"
            p = json.loads(body or b"{}")
            cmd = self.path.rsplit("/", 1)[-1]
            if cmd not in ACTIONS:
                return self._send(404, {"ok": False, "error": "unknown action " + cmd})
            return self._send(200, {"ok": True, "data": ACTIONS[cmd](p)})
        except Exception as e:
            return self._send(200, {"ok": False, "error": "%s" % e, "trace": traceback.format_exc()[-400:]})


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
# One self-contained HTML document (CSS + JS inline, no external assets, so it
# works on an isolated LAN).  Text is keyed for translation: data-t sets
# textContent, data-tt the title, data-tp the placeholder and data-ta the alt
# attribute; dynamic strings use t(key, vars) in JS.  __LANGS__ and
# __DEFAULT_LANG__ are replaced with JSON when the page is served.
INDEX_HTML = r"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Z18 Control</title>
<style>
/* Design tokens: dark theme by default, light theme via prefers-color-scheme */
:root{--bg:#0a0c10;--panel:#0f1217;--card:#141821;--card2:#1a1f2a;--line:#222836;--line2:#2c3344;--fg:#e8ebf1;--mut:#8b93a6;--dim:#5f677a;--acc:#5b8cff;--acch:#7aa0ff;--accbg:rgba(91,140,255,.14);--ok:#34d399;--okbg:rgba(52,211,153,.13);--warn:#fbbf24;--warnbg:rgba(251,191,36,.13);--bad:#f87171;--badbg:rgba(248,113,113,.12);--heat:#fb923c;--shadow:0 1px 0 rgba(255,255,255,.03) inset,0 10px 30px rgba(0,0,0,.22);--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
@media (prefers-color-scheme:light){:root{--bg:#f3f5f9;--panel:#fff;--card:#fff;--card2:#f5f7fb;--line:#e5e9f0;--line2:#d5dbe7;--fg:#141824;--mut:#5d6679;--dim:#8a93a6;--acc:#3b6cf6;--acch:#2f5ce0;--accbg:rgba(59,108,246,.1);--ok:#059669;--okbg:rgba(5,150,105,.1);--warn:#b45309;--warnbg:rgba(217,119,6,.1);--bad:#dc2626;--badbg:rgba(220,38,38,.08);--heat:#ea580c;--shadow:0 1px 2px rgba(16,24,40,.05),0 6px 18px rgba(16,24,40,.05)}}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:84px}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Pretendard","Segoe UI","PingFang SC","PingFang TC","Microsoft YaHei",system-ui,sans-serif;-webkit-font-smoothing:antialiased}
svg.ic{width:18px;height:18px;flex:0 0 auto;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.hide{display:none!important}
/* Layout: fixed sidebar + scrolling main column; collapses to a chip bar on small screens */
.app{display:grid;grid-template-columns:232px minmax(0,1fr);min-height:100vh}
.side{position:sticky;top:0;height:100vh;background:var(--panel);border-right:1px solid var(--line);padding:22px 14px;display:flex;flex-direction:column;gap:2px}
.brand{display:flex;align-items:center;gap:10px;padding:0 8px 22px}
.logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,var(--acc),#8b5cf6);display:grid;place-items:center;color:#fff;font-weight:700;font-size:13px;letter-spacing:-.02em;box-shadow:0 6px 18px rgba(91,140,255,.35)}
.brand b{display:block;font-size:14px;letter-spacing:-.01em}.brand small{color:var(--mut);font-size:12px}
.nav{display:flex;align-items:center;gap:11px;padding:9px 10px;border-radius:9px;color:var(--mut);text-decoration:none;font-weight:500;transition:.15s}
.nav:hover{background:var(--card2);color:var(--fg)}.nav.on{background:var(--accbg);color:var(--acc)}
.side-foot{margin-top:auto;border-top:1px solid var(--line);padding:14px 8px 0;font-size:12px;color:var(--mut);display:grid;gap:4px}
.side-foot span{color:var(--fg);font-family:var(--mono);font-size:11.5px}
.main{min-width:0}
.top{position:sticky;top:0;z-index:10;display:flex;align-items:center;gap:12px;padding:14px 28px;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.top h1{font-size:18px;margin:0;letter-spacing:-.02em;font-weight:650}
.top .grow{flex:1}
.langsel{width:auto;height:30px;padding:0 28px 0 10px;font-size:12.5px;border-radius:9px;background:var(--card2) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%238b93a6' stroke-width='2'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E") no-repeat right 8px center/14px;appearance:none;-webkit-appearance:none;color:var(--mut)}
.pill{display:inline-flex;align-items:center;gap:7px;height:28px;padding:0 11px;border-radius:99px;font-size:12.5px;font-weight:550;background:var(--card2);color:var(--mut);border:1px solid var(--line);white-space:nowrap}
.pill.ok{background:var(--okbg);color:var(--ok);border-color:transparent}.pill.bad{background:var(--badbg);color:var(--bad);border-color:transparent}
.pill.busy{background:var(--accbg);color:var(--acc);border-color:transparent}
.dot{width:7px;height:7px;border-radius:50%;background:currentColor}
.pill.ok .dot{box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 25%,transparent);animation:pulse 2s infinite}
@keyframes pulse{50%{box-shadow:0 0 0 5px transparent}}
.chips{display:none;gap:6px;overflow-x:auto;padding:10px 16px;border-bottom:1px solid var(--line);scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chips a{flex:0 0 auto;padding:6px 12px;border-radius:99px;background:var(--card2);color:var(--mut);text-decoration:none;font-size:13px;font-weight:500;border:1px solid var(--line)}
.content{padding:24px 28px 72px;max-width:1320px;margin:0 auto}
/* Dashboard tiles (temperatures, position, filament, network) */
.tiles{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:14px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 18px;box-shadow:var(--shadow);min-width:0}
.tile .lb{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:12.5px;font-weight:550}
.tile .lb svg{width:15px;height:15px}
.big{font-size:30px;font-weight:650;letter-spacing:-.03em;margin-top:8px;line-height:1.1;font-variant-numeric:tabular-nums}
.big small{font-size:14px;color:var(--mut);font-weight:500;margin-left:3px;letter-spacing:0}
.sub{color:var(--mut);font-size:12.5px;margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gauge{position:relative;height:6px;border-radius:9px;background:var(--card2);margin-top:12px;overflow:visible}
.gauge i{position:absolute;left:0;top:0;bottom:0;border-radius:9px;background:var(--dim);transition:width .6s ease}
.gauge.heat i{background:linear-gradient(90deg,#f59e0b,var(--heat),#ef4444)}
.gauge b{position:absolute;top:-4px;width:2px;height:14px;border-radius:2px;background:var(--fg);opacity:.75;transition:left .6s}
.xyz{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:10px}
.xyz div{background:var(--card2);border-radius:10px;padding:7px 9px}
.xyz small{display:block;color:var(--dim);font-size:11px;font-weight:600}
.xyz span{font-family:var(--mono);font-size:13.5px;font-variant-numeric:tabular-nums}
.ipbig{font-family:var(--mono);font-size:19px;font-weight:600;margin-top:10px;letter-spacing:-.01em}
.tag{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:600;padding:3px 9px;border-radius:99px;margin-top:10px}
.tag.ok{background:var(--okbg);color:var(--ok)}.tag.bad{background:var(--badbg);color:var(--bad)}.tag.warn{background:var(--warnbg);color:var(--warn)}.tag.mut{background:var(--card2);color:var(--mut)}
/* Running-process banner: name, step, progress bar and the buttons the process is waiting on */
.banner{margin-top:14px;display:flex;align-items:center;gap:16px;background:linear-gradient(90deg,var(--accbg),transparent);border:1px solid color-mix(in srgb,var(--acc) 30%,var(--line));border-radius:16px;padding:14px 18px}
.banner .t{font-weight:600}.banner .s{color:var(--mut);font-size:12.5px}
.banner .bar{flex:1;height:6px;border-radius:9px;background:var(--card2);overflow:hidden;min-width:80px}
.banner .bar i{display:block;height:100%;background:var(--acc);width:0;transition:width .6s}
.banner .pct{font-family:var(--mono);font-weight:600;min-width:44px;text-align:right}
.banner{flex-wrap:wrap}.banner #proc_btns:empty{display:none}
/* Feature cards (two-column grid, one column below 980 px) */
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-top:16px;align-items:start}
.span2{grid-column:1/-1}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;box-shadow:var(--shadow);min-width:0}
.ch{display:flex;align-items:center;gap:12px;padding:16px 20px;border-bottom:1px solid var(--line)}
.ch .ico{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:var(--accbg);color:var(--acc)}
.ch h3{margin:0;font-size:14.5px;font-weight:650;letter-spacing:-.01em}.ch p{margin:1px 0 0;color:var(--mut);font-size:12.5px}
.ch .grow{flex:1}
.cb{padding:18px 20px;display:grid;gap:16px}
.sec{font-size:11.5px;font-weight:650;color:var(--dim);text-transform:uppercase;letter-spacing:.07em;margin-bottom:-6px}
/* Form controls: buttons, inputs, segmented control, chips */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:40px;padding:0 15px;border-radius:11px;border:1px solid var(--line2);background:var(--card2);color:var(--fg);font:inherit;font-weight:550;cursor:pointer;transition:background .15s,border-color .15s,transform .08s;white-space:nowrap;user-select:none}
.btn:hover{border-color:var(--dim)}.btn:active{transform:scale(.97)}
.btn.pri{background:var(--acc);border-color:var(--acc);color:#fff}.btn.pri:hover{background:var(--acch)}
.btn.danger{background:var(--badbg);border-color:transparent;color:var(--bad)}.btn.danger:hover{border-color:var(--bad)}
.btn.solid-danger{background:#e5484d;border-color:#e5484d;color:#fff}
.btn.ghost{background:transparent;border-color:transparent;color:var(--mut)}.btn.ghost:hover{background:var(--card2);color:var(--fg)}
.btn.sm{height:32px;padding:0 11px;font-size:13px;border-radius:9px}
.btn svg{width:16px;height:16px}
.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}.row>.f{flex:1;min-width:70px}
.field{display:grid;gap:6px}.field>label{font-size:12px;color:var(--mut);font-weight:550}
.inp{position:relative}.inp span{position:absolute;right:12px;top:50%;transform:translateY(-50%);color:var(--dim);font-size:12.5px;pointer-events:none}
input,select,textarea{width:100%;height:40px;padding:0 12px;border-radius:11px;border:1px solid var(--line2);background:var(--panel);color:var(--fg);font:inherit;outline:none;transition:border-color .15s,box-shadow .15s}
textarea{height:auto;padding:10px 12px;font-family:var(--mono);font-size:12.5px;resize:vertical}
input:focus,select:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px var(--accbg)}
input[type=number]{font-variant-numeric:tabular-nums}
.seg{display:inline-flex;background:var(--panel);border:1px solid var(--line2);border-radius:11px;padding:3px;gap:2px}
.seg button{height:32px;min-width:46px;padding:0 10px;border:0;border-radius:8px;background:transparent;color:var(--mut);font:inherit;font-weight:600;font-size:13px;cursor:pointer;font-variant-numeric:tabular-nums}
.seg button.on{background:var(--card2);color:var(--fg);box-shadow:0 1px 3px rgba(0,0,0,.2)}
.chipset{display:flex;gap:6px;flex-wrap:wrap}
.chip{height:28px;padding:0 11px;border-radius:99px;border:1px solid var(--line2);background:transparent;color:var(--mut);font:inherit;font-size:12.5px;font-weight:550;cursor:pointer}
.chip:hover{color:var(--fg);border-color:var(--dim)}
/* Jog pad: 3x3 XY pad, Z column and extruder column */
.jog{display:flex;gap:28px;align-items:center;justify-content:center;flex-wrap:wrap;padding:6px 0}
.pad{position:relative;display:grid;grid-template-columns:repeat(3,62px);grid-template-rows:repeat(3,62px);gap:6px;padding:12px;border-radius:50%;background:radial-gradient(circle,var(--card2) 0%,var(--panel) 72%);border:1px solid var(--line)}
.pad button,.zcol button{border:1px solid var(--line2);background:var(--card);color:var(--fg);border-radius:16px;cursor:pointer;display:grid;place-items:center;font:inherit;font-size:11px;font-weight:650;color:var(--mut);transition:.12s;gap:0;padding:0}
.pad button svg,.zcol button svg{width:20px;height:20px;color:var(--fg)}
.pad button:hover,.zcol button:hover{border-color:var(--acc);color:var(--acc)}
.pad button:active,.zcol button:active{transform:scale(.94);background:var(--accbg)}
.pad .home{background:var(--acc);border-color:var(--acc);color:#fff;border-radius:50%}.pad .home svg{color:#fff}
.pad .home:hover{color:#fff;background:var(--acch)}
.pad .n{grid-area:1/2}.pad .w{grid-area:2/1}.pad .c{grid-area:2/2}.pad .e{grid-area:2/3}.pad .s{grid-area:3/2}
.zcol{display:grid;grid-template-rows:62px 40px 62px;gap:6px;width:68px}
.zcol .zh{border-radius:11px;font-size:11.5px}
.ecol{display:grid;gap:6px;width:108px}
.ecol .btn{height:44px}
.jogopts{display:flex;gap:14px;align-items:flex-end;flex-wrap:wrap;justify-content:space-between}
/* Print card: drag-and-drop zone and toggle switch */
.drop{display:flex;align-items:center;gap:14px;padding:18px;border:1.5px dashed var(--line2);border-radius:14px;background:var(--panel);cursor:pointer;transition:.15s}
.drop:hover,.drop.over{border-color:var(--acc);background:var(--accbg)}
.drop .ico{width:42px;height:42px;border-radius:12px;background:var(--accbg);color:var(--acc);display:grid;place-items:center;flex:0 0 auto}
.drop b{display:block;font-weight:600;word-break:break-all}.drop small{color:var(--mut)}
.switch{display:inline-flex;align-items:center;gap:10px;cursor:pointer;font-size:13px;color:var(--mut);user-select:none}
.switch input{appearance:none;-webkit-appearance:none;width:36px;height:21px;border-radius:99px;background:var(--line2);position:relative;cursor:pointer;padding:0;border:0;transition:.2s;flex:0 0 auto}
.switch input::after{content:"";position:absolute;top:2.5px;left:2.5px;width:16px;height:16px;border-radius:50%;background:#fff;transition:.2s;box-shadow:0 1px 3px rgba(0,0,0,.3)}
.switch input:checked{background:var(--acc)}.switch input:checked::after{left:17.5px}
.switch input:focus{box-shadow:none}
/* WiFi list: one expandable row per access point with signal bars */
.list{display:grid;gap:6px}
.ap{border:1px solid var(--line);border-radius:12px;background:var(--panel);overflow:hidden;transition:border-color .15s}
.ap:hover{border-color:var(--line2)}.ap.open{border-color:var(--acc)}
.ap-h{display:flex;align-items:center;gap:12px;padding:11px 14px;cursor:pointer}
.ap-h .nm{flex:1;min-width:0;font-weight:550;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ap-h .meta{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}
.ap-h svg.lock{width:14px;height:14px;color:var(--dim)}
.sig{display:inline-flex;align-items:flex-end;gap:2px;height:14px}.sig i{width:3px;border-radius:1px;background:var(--line2)}.sig i.on{background:var(--acc)}
.ap-b{display:flex;gap:8px;padding:0 14px 12px}.ap-b input{flex:1}
.badge{font-size:11px;font-weight:650;padding:2px 8px;border-radius:99px;background:var(--okbg);color:var(--ok);margin-left:8px}
.badge.mut{background:var(--card2);color:var(--mut)}
.empty{color:var(--mut);font-size:13px;padding:14px;text-align:center;border:1px dashed var(--line2);border-radius:12px}
.spin{width:14px;height:14px;border:2px solid var(--line2);border-top-color:var(--acc);border-radius:50%;animation:sp .8s linear infinite;display:inline-block;vertical-align:-2px;margin-right:8px}
@keyframes sp{to{transform:rotate(360deg)}}
/* Key/value list (System card) */
.kv{display:grid;grid-template-columns:auto 1fr;gap:9px 18px;font-size:13px}
.kv dt{color:var(--mut)}.kv dd{margin:0;font-family:var(--mono);font-size:12.5px;text-align:right;word-break:break-all}
/* RPC response pane with JSON syntax colours (k = key, s = string, n = number, b = bool/null) */
.out{margin:0;padding:16px 20px;max-height:420px;overflow:auto;font-family:var(--mono);font-size:12.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word;color:var(--mut);background:var(--panel);border-radius:0 0 18px 18px;min-height:120px}
.out .k{color:var(--acc)}.out .s{color:var(--ok)}.out .n{color:var(--heat)}.out .b{color:#c084fc}
.danger-zone{border:1px solid color-mix(in srgb,var(--bad) 30%,var(--line));border-radius:14px;padding:14px;display:flex;align-items:center;gap:14px;flex-wrap:wrap;background:color-mix(in srgb,var(--bad) 4%,transparent)}
.danger-zone .grow{flex:1;min-width:180px}.danger-zone b{display:block;font-size:13.5px}.danger-zone small{color:var(--mut)}
.hint{color:var(--mut);font-size:12.5px}
/* LCD mirror: bezel around the streamed 320x240 frame; focusable so arrow keys drive the dial */
.lcdwrap{display:flex;flex-wrap:wrap;gap:20px;align-items:center;justify-content:center}
.lcdbezel{background:#111;border:6px solid #2a2d33;border-radius:14px;padding:6px;cursor:pointer;outline:none;box-shadow:0 8px 30px rgba(0,0,0,.4);line-height:0}
.lcdbezel:focus{border-color:var(--acc)}
.lcdbezel img{display:block;width:min(560px,calc(100vw - 120px));aspect-ratio:4/3;height:auto;object-fit:fill;image-rendering:pixelated;background:#000;border-radius:4px}
.dial{display:flex;flex-direction:column;gap:10px;min-width:120px}
.dial .lg{padding:18px 12px;font-size:15px}
/* Camera view; data-r carries the user-chosen rotation */
.camwrap{display:flex;align-items:center;justify-content:center;background:#000;border-radius:12px;overflow:hidden;min-height:240px;max-height:70vh}
.camwrap img{max-width:100%;max-height:70vh;display:block;transition:transform .2s}
.camwrap img[data-r="90"],.camwrap img[data-r="270"]{max-width:70vh;max-height:none;width:auto;height:min(70vh,100%)}
.camwrap img:not([src]){display:none}
/* Toast notifications and the confirmation modal */
.toast{position:fixed;bottom:22px;left:50%;transform:translate(-50%,20px);opacity:0;pointer-events:none;transition:.25s;z-index:50;display:flex;align-items:center;gap:10px;padding:11px 16px;border-radius:12px;background:var(--card);border:1px solid var(--line2);box-shadow:0 12px 40px rgba(0,0,0,.35);font-weight:550;max-width:min(560px,92vw)}
.toast.show{opacity:1;transform:translate(-50%,0)}
.toast::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--acc);flex:0 0 auto}
.toast.ok::before{background:var(--ok)}.toast.bad::before{background:var(--bad)}
.modal{position:fixed;inset:0;z-index:60;background:rgba(5,7,10,.55);backdrop-filter:blur(4px);display:grid;place-items:center;padding:20px;animation:fade .15s}
@keyframes fade{from{opacity:0}}
.sheet{width:min(400px,100%);background:var(--card);border:1px solid var(--line2);border-radius:18px;padding:22px;box-shadow:0 30px 80px rgba(0,0,0,.45)}
.sheet h4{margin:0 0 6px;font-size:16px}.sheet p{margin:0 0 20px;color:var(--mut);line-height:1.6}
.sheet .row{justify-content:flex-end}
/* Responsive breakpoints: 1240 (3 tiles), 980 (single column, chip nav), 640 (phone) */
@media (max-width:1240px){.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:980px){.app{grid-template-columns:minmax(0,1fr)}.side{display:none}.chips{display:flex}.grid{grid-template-columns:minmax(0,1fr)}.top{padding:12px 16px}.content{padding:16px 16px 72px}}
@media (max-width:640px){.tiles{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.tile.wide{grid-column:1/-1}.big{font-size:26px}.top h1{font-size:16px}.hide-sm{display:none!important}.pad{grid-template-columns:repeat(3,54px);grid-template-rows:repeat(3,54px)}.jog{gap:14px}.ecol{width:100%;grid-template-columns:1fr 1fr}.ecol .hint{grid-column:1/-1}}
body{overflow-x:hidden}
</style></head><body>
<div class="app">
<!-- Sidebar: brand, section navigation, firmware/model footer -->
<aside class="side">
 <div class="brand"><div class="logo">Z18</div><div><b>MakerBot Z18</b><small id="side_name" data-t="app.connecting">Connecting…</small></div></div>
 <a class="nav on" href="#dash"><i data-i="grid"></i><span data-t="nav.dash">Dashboard</span></a>
 <a class="nav" href="#lcd"><i data-i="screen"></i><span data-t="nav.lcd">LCD screen</span></a>
 <a class="nav" href="#move"><i data-i="move"></i><span data-t="nav.move">Motion</span></a>
 <a class="nav" href="#temp"><i data-i="therm"></i><span data-t="nav.temp">Temperature · Filament</span></a>
 <a class="nav" href="#print"><i data-i="layers"></i><span data-t="nav.print">Print</span></a>
 <a class="nav" href="#calib"><i data-i="target"></i><span data-t="nav.calib">Calibration</span></a>
 <a class="nav" href="#wifi"><i data-i="wifi"></i><span data-t="nav.wifi">WiFi</span></a>
 <a class="nav" href="#camera"><i data-i="cam"></i><span data-t="nav.camera">Camera</span></a>
 <a class="nav" href="#device"><i data-i="sun"></i><span data-t="nav.device">Device</span></a>
 <a class="nav" href="#system"><i data-i="cpu"></i><span data-t="nav.system">System</span></a>
 <a class="nav" href="#console"><i data-i="term"></i><span data-t="nav.console">RPC console</span></a>
 <div class="side-foot">
  <div><span style="color:var(--mut);font-family:inherit" data-t="side.fw">Firmware</span> <span id="side_fw">—</span></div>
  <div><span style="color:var(--mut);font-family:inherit" data-t="side.model">Model</span> <span id="side_model">—</span></div>
 </div>
</aside>

<div class="main">
 <!-- Sticky header: printer name, connection pill, running-process pill, language selector, emergency stop -->
 <header class="top">
  <h1 id="h_name" data-t="nav.dash">Dashboard</h1>
  <span class="pill" id="conn"><span class="dot"></span><span id="conntxt" data-t="top.connecting">Connecting</span></span>
  <span class="pill hide-sm" id="procpill" data-t="top.idle">Idle</span>
  <span class="grow"></span>
  <select class="langsel" id="lang" onchange="setLang(this.value)" data-tt="side.lang" title="Language"></select>
  <button class="btn solid-danger sm" onclick="ask(t('estop.title'),t('estop.msg'),true).then(y=>y&&post('cancel',{force:true},t('estop.label')))"><i data-i="stop"></i><span class="hide-sm" data-t="top.estop">Emergency stop</span></button>
 </header>
 <!-- Small-screen replacement for the sidebar navigation -->
 <nav class="chips">
  <a href="#dash" data-t="chip.dash">Dashboard</a><a href="#lcd" data-t="chip.lcd">LCD</a><a href="#move" data-t="chip.move">Motion</a><a href="#temp" data-t="chip.temp">Temp</a><a href="#print" data-t="chip.print">Print</a><a href="#calib" data-t="chip.calib">Calib</a><a href="#wifi" data-t="chip.wifi">WiFi</a><a href="#camera" data-t="chip.camera">Camera</a><a href="#device" data-t="chip.device">Device</a><a href="#system" data-t="chip.system">System</a><a href="#console" data-t="chip.console">Console</a>
 </nav>

 <div class="content">
  <!-- Dashboard: live tiles refreshed by status() every 4 s -->
  <section id="dash">
   <div class="tiles">
    <div class="tile">
     <div class="lb"><i data-i="therm"></i><span data-t="tile.nozzle">Nozzle</span></div>
     <div class="big"><span id="t_ext">—</span><small>°C</small></div>
     <div class="gauge" id="g_ext"><i></i><b class="hide"></b></div>
     <div class="sub" id="t_ext_s">—</div>
    </div>
    <div class="tile">
     <div class="lb"><i data-i="box"></i><span data-t="tile.chamber">Chamber</span></div>
     <div class="big"><span id="t_cham">—</span><small>°C</small></div>
     <div class="gauge" id="g_cham"><i></i><b class="hide"></b></div>
     <div class="sub" id="t_cham_s">—</div>
    </div>
    <div class="tile">
     <div class="lb"><i data-i="move"></i><span data-t="tile.pos">Position (mm)</span></div>
     <div class="xyz"><div><small>X</small><span id="p_x">—</span></div><div><small>Y</small><span id="p_y">—</span></div><div><small>Z</small><span id="p_z">—</span></div></div>
     <div class="sub" id="p_sub"><span id="p_sub_t">Extruder A </span><span id="p_a" style="font-family:var(--mono)">—</span></div>
    </div>
    <div class="tile">
     <div class="lb"><i data-i="spool"></i><span data-t="tile.fil">Filament</span></div>
     <div class="big" id="t_fil" style="font-size:22px;margin-top:12px">—</div>
     <span class="tag mut" id="t_fil_tag">—</span>
    </div>
    <div class="tile wide">
     <div class="lb"><i data-i="net"></i><span data-t="tile.net">Network</span></div>
     <div class="ipbig" id="t_ip">—</div>
     <div class="sub" id="t_net">—</div>
    </div>
   </div>
   <!-- Shown while a firmware process (print, load filament, levelling...) is running -->
   <div class="banner hide" id="proc">
    <div><div class="t" id="proc_name">—</div><div class="s" id="proc_step">—</div></div>
    <div class="bar"><i id="proc_bar"></i></div>
    <div class="pct" id="proc_pct"></div>
    <div class="row" id="proc_btns"></div>
   </div>
  </section>

  <div class="grid">
   <!-- LCD mirror + virtual dial: click = push, wheel/arrows = rotate, Esc/Backspace = Back -->
   <section class="card span2" id="lcd">
    <div class="ch"><div class="ico"><i data-i="screen"></i></div><div class="grow"><h3 data-t="lcd.title">LCD screen · Dial</h3><p data-t="lcd.sub">Live mirror</p></div>
     <span class="tag" id="lcd_tag" data-t="lcd.connecting">Connecting</span></div>
    <div class="cb">
     <div class="lcdwrap">
      <div class="lcdbezel" id="lcd_box" tabindex="0" data-tt="lcd.boxtitle">
       <img id="lcd_img" data-ta="lcd.alt" alt="Printer LCD screen">
      </div>
      <div class="dial">
       <button class="btn" onclick="lcdRel(1)" data-tt="lcd.prevt"><i data-i="up"></i><span data-t="lcd.prev">Previous</span></button>
       <button class="btn pri lg" onclick="lcdPress()" data-tt="lcd.presst" data-t="lcd.press">Push</button>
       <button class="btn" onclick="lcdRel(-1)" data-tt="lcd.nextt"><i data-i="down"></i><span data-t="lcd.next">Next</span></button>
       <button class="btn" onclick="lcdBack()" data-tt="lcd.backt"><i data-i="back"></i><span data-t="lcd.back">Back</span></button>
      </div>
     </div>
     <div class="row" style="align-items:center;justify-content:space-between">
      <label class="switch"><input type="checkbox" id="lcd_live" checked onchange="lcdLive(this.checked)"><span data-t="lcd.live">Live mirror</span></label>
      <div class="row">
       <label class="field" style="flex-direction:row;align-items:center;gap:8px"><span class="hint" data-t="lcd.step1">1 click =</span><input id="lcd_step" type="number" value="1" min="1" max="8" style="width:56px"> <span class="hint" data-t="lcd.step2">steps</span></label>
       <button class="btn sm" onclick="lcdRefresh()"><i data-i="repeat"></i><span data-t="lcd.refresh">Refresh</span></button>
      </div>
     </div>
     <div class="hint" data-t="lcd.hint"></div>
    </div>
   </section>

   <!-- Motion: jog pad, Z column, extruder push/pull, absolute go-to -->
   <section class="card" id="move">
    <div class="ch"><div class="ico"><i data-i="move"></i></div><div class="grow"><h3 data-t="move.title">Motion</h3><p data-t="move.sub">Jog · Home · Go to</p></div>
     <button class="btn sm" onclick="post('park',{},t('move.park'))"><i data-i="park"></i><span data-t="move.park">Park</span></button></div>
    <div class="cb">
     <div class="jogopts">
      <div class="field"><label data-t="move.dist">Step (mm)</label>
       <div class="seg" id="steps"><button data-v="0.1" onclick="setStep(this)">0.1</button><button data-v="1" onclick="setStep(this)">1</button><button data-v="10" class="on" onclick="setStep(this)">10</button><button data-v="50" onclick="setStep(this)">50</button></div></div>
      <div class="field" style="width:120px"><label data-t="move.speed">Speed</label><div class="inp"><input id="jspeed" type="number" data-tp="move.auto" placeholder="Auto"><span>mm/s</span></div></div>
     </div>
     <div class="jog">
      <div class="pad">
       <button class="n" onclick="jog('y',1)" title="Y+"><i data-i="up"></i>Y+</button>
       <button class="w" onclick="jog('x',-1)" title="X−"><i data-i="left"></i>X−</button>
       <button class="c home" onclick="post('home',{axes:'xyz'},t('move.homexyz'))" data-tt="move.homeall"><i data-i="home"></i></button>
       <button class="e" onclick="jog('x',1)" title="X+"><i data-i="right"></i>X+</button>
       <button class="s" onclick="jog('y',-1)" title="Y−"><i data-i="down"></i>Y−</button>
      </div>
      <div class="zcol">
       <button onclick="jog('z',1)" data-tt="move.zup"><i data-i="up"></i>Z+</button>
       <button class="zh" onclick="post('home',{axes:'z'},t('move.zhome'))" data-t="move.zhome">Home Z</button>
       <button onclick="jog('z',-1)" title="Z−"><i data-i="down"></i>Z−</button>
      </div>
      <div class="ecol">
       <button class="btn" onclick="extrude(10)"><i data-i="down"></i><span data-t="move.push">Push 10</span></button>
       <button class="btn" onclick="extrude(-10)"><i data-i="up"></i><span data-t="move.pull">Pull 10</span></button>
       <span class="hint" style="text-align:center;font-size:11.5px" data-t="move.fila">Filament (A axis)</span>
      </div>
     </div>
     <div class="sec" data-t="move.goto">Go to coordinates</div>
     <div class="row">
      <div class="field f"><label>X</label><input id="gx" type="number" data-tp="move.keep" placeholder="keep"></div>
      <div class="field f"><label>Y</label><input id="gy" type="number" data-tp="move.keep" placeholder="keep"></div>
      <div class="field f"><label>Z</label><input id="gz" type="number" data-tp="move.keep" placeholder="keep"></div>
      <button class="btn pri" onclick="goto()" data-t="move.go">Go</button>
     </div>
    </div>
   </section>

   <!-- Temperature and filament: preheat / cool, load / unload at a chosen temperature -->
   <section class="card" id="temp">
    <div class="ch"><div class="ico"><i data-i="therm"></i></div><div class="grow"><h3 data-t="temp.title">Temperature · Filament</h3><p data-t="temp.sub">Preheat · Cool · Load / Unload</p></div></div>
    <div class="cb">
     <div class="row">
      <div class="field f"><label data-t="temp.nozzle">Nozzle target</label><div class="inp"><input id="temp_n" type="number" value="215" min="0" max="250"><span>°C</span></div></div>
      <div class="field f"><label data-t="temp.chamber">Chamber target</label><div class="inp"><input id="temp_c" type="number" value="0" min="0" max="70"><span>°C</span></div></div>
     </div>
     <div class="chipset">
      <button class="chip" onclick="$('temp_n').value=200">200°</button>
      <button class="chip" onclick="$('temp_n').value=215">PLA 215°</button>
      <button class="chip" onclick="$('temp_n').value=225">Tough 225°</button>
      <button class="chip" onclick="$('temp_c').value=40" data-t="temp.ch40">Chamber 40°</button>
      <button class="chip" onclick="$('temp_c').value=50" data-t="temp.ch50">Chamber 50°</button>
      <button class="chip" onclick="$('temp_c').value=0" data-t="temp.choff">Chamber off</button>
     </div>
     <div class="row">
      <button class="btn pri f" onclick="post('temp',{celsius:+$('temp_n').value,chamber:+$('temp_c').value},t('temp.preheatl'))"><i data-i="flame"></i><span data-t="temp.preheat">Start preheat</span></button>
      <button class="btn f" onclick="post('cool',{},t('temp.cool'))"><i data-i="snow"></i><span data-t="temp.cool">Cool down</span></button>
     </div>
     <div class="sec" data-t="temp.fil">Filament</div>
     <div class="row">
      <div class="field f"><label data-t="temp.load_t">Load temperature</label><div class="inp"><input id="temp_l" type="number" value="200" min="170" max="250"><span>°C</span></div></div>
     </div>
     <div class="row">
      <button class="btn f" onclick="fil('load')"><i data-i="down"></i><span data-t="temp.load">Load</span></button>
      <button class="btn f" onclick="fil('unload')"><i data-i="up"></i><span data-t="temp.unload">Unload</span></button>
     </div>
     <div class="hint" data-t="temp.hint"></div>
    </div>
   </section>

   <!-- Print: .makerbot upload, print again, queue and Z-pause controls -->
   <section class="card span2" id="print">
    <div class="ch"><div class="ico"><i data-i="layers"></i></div><div class="grow"><h3 data-t="print.title">Print</h3><p data-t="print.sub">.makerbot upload · Queue · Z-pause</p></div>
     <button class="btn sm danger" onclick="ask(t('print.cancel_t'),t('print.cancel_m'),true).then(y=>y&&post('cancel',{force:true},t('print.cancel_t')))" data-t="print.cancel">Cancel</button></div>
    <div class="cb">
     <label class="drop" id="drop">
      <input type="file" id="file" accept=".makerbot" class="hide">
      <div class="ico"><i data-i="upload"></i></div>
      <div style="min-width:0"><b id="fname" data-t="print.drop">Drop a .makerbot file here or click</b><small data-t="print.drops">OrcaSlicer G-code → mbotmake</small></div>
     </label>
     <div class="row" style="align-items:center;justify-content:space-between">
      <label class="switch"><input type="checkbox" id="plate"><span data-t="print.plate">Show the 'build plate clear' prompt</span></label>
      <div class="row">
       <button class="btn" onclick="r('print_again')"><i data-i="repeat"></i><span data-t="print.again">Print again</span></button>
       <button class="btn pri" onclick="doPrint()"><i data-i="play"></i><span data-t="print.go">Upload &amp; print</span></button>
      </div>
     </div>
     <div class="grid" style="margin-top:0;gap:16px">
      <div style="display:grid;gap:10px">
       <div class="sec" data-t="print.queue">Queue</div>
       <div class="row">
        <button class="btn sm" onclick="r('open_queue',{clear:true})" data-t="q.open">Open</button>
        <button class="btn sm" onclick="r('execute_queue')" data-t="q.exec">Run</button>
        <button class="btn sm" onclick="r('clear_queue')" data-t="q.clear">Clear</button>
        <button class="btn sm ghost" onclick="r('get_queue_status')" data-t="q.status">Status</button>
       </div>
      </div>
      <div style="display:grid;gap:10px">
       <div class="sec" data-t="print.zpause">Z-pause</div>
       <div class="row">
        <div class="inp f" style="max-width:150px"><input id="zp" type="number" data-tp="zp.height" placeholder="Height"><span>mm</span></div>
        <button class="btn sm" onclick="r('set_z_pause_mm',{z_pause_mm:+$('zp').value})" data-t="zp.set">Set</button>
        <button class="btn sm" onclick="r('enable_z_pause')" data-t="zp.on">Enable</button>
        <button class="btn sm" onclick="r('disable_z_pause')" data-t="zp.off">Disable</button>
        <button class="btn sm ghost" onclick="r('clear_all_z_pause')" data-t="zp.clear">Clear all</button>
       </div>
      </div>
     </div>
    </div>
   </section>

   <!-- Calibration: levelling routines and Z offset -->
   <section class="card" id="calib">
    <div class="ch"><div class="ico"><i data-i="target"></i></div><div class="grow"><h3 data-t="calib.title">Calibration</h3><p data-t="calib.sub">Bed levelling · Z offset</p></div></div>
    <div class="cb">
     <div class="bgrid">
      <button class="btn" onclick="post('level',{},t('calib.assist'))" data-t="calib.assist">Assisted levelling</button>
      <button class="btn" onclick="post('manuallevel',{},t('calib.manual'))" data-t="calib.manual">Manual levelling</button>
      <button class="btn" onclick="post('calibz',{},t('calib.z'))" data-t="calib.z">Calibrate Z offset</button>
      <button class="btn ghost" onclick="r('get_z_adjusted_offset')" data-t="calib.zcur">Current Z offset</button>
     </div>
     <div class="row">
      <div class="field f"><label data-t="calib.zset">Set Z offset directly</label><div class="inp"><input id="zoff" type="number" step="0.01" data-tp="calib.zph" placeholder="e.g. 0.05"><span>mm</span></div></div>
      <button class="btn" onclick="r('set_z_adjusted_offset',{offset:+$('zoff').value})" data-t="calib.apply">Apply</button>
     </div>
    </div>
   </section>

   <!-- Camera: snapshot proxy of the chamber camera, optional 3 s auto refresh -->
   <section class="card span2" id="camera">
    <div class="ch"><div class="ico"><i data-i="cam"></i></div><div class="grow"><h3 data-t="cam.title">Camera</h3><p data-t="cam.sub">Built-in chamber camera</p></div>
     <span class="tag" id="cam_tag" data-t="cam.idle">Idle</span></div>
    <div class="cb">
     <div class="camwrap"><img id="cam_img" data-ta="cam.alt" alt="Camera"></div>
     <div class="row" style="align-items:center;justify-content:space-between">
      <label class="switch"><input type="checkbox" id="cam_live" onchange="camLive(this.checked)"><span data-t="cam.live">Auto refresh (3 s)</span></label>
      <div class="row">
       <button class="btn" onclick="camRotate()"><i data-i="repeat"></i><span data-t="cam.rotate">Rotate</span></button>
       <button class="btn pri" onclick="camShot()"><i data-i="cam"></i><span data-t="cam.shot">Snapshot</span></button>
      </div>
     </div>
     <div class="hint" data-t="cam.hint"></div>
    </div>
   </section>

   <!-- Device: LEDs, sound, LCD reset / UI restart -->
   <section class="card" id="device">
    <div class="ch"><div class="ico"><i data-i="sun"></i></div><div class="grow"><h3 data-t="dev.title">Device</h3><p data-t="dev.sub">LEDs · Sound · Screen</p></div></div>
    <div class="cb">
     <div class="sec" data-t="dev.lights">Lights</div>
     <div class="row"><button class="btn f" onclick="post('leds',{state:'on'},t('dev.ledon'))" data-t="dev.ledon">LEDs on</button><button class="btn f" onclick="post('leds',{state:'off'},t('dev.ledoff'))" data-t="dev.ledoff">LEDs off</button></div>
     <div class="sec" data-t="dev.sound">Sound</div>
     <div class="row"><button class="btn f" onclick="r('toggle_sound',{state:true})" data-t="dev.soundon">Sound on</button><button class="btn f" onclick="r('toggle_sound',{state:false})" data-t="dev.soundoff">Sound off</button></div>
     <div class="sec" data-t="dev.lcd">LCD screen</div>
     <div class="row"><button class="btn f" onclick="r('reset_lcd')" data-t="dev.lcdreset">Reset screen</button>
      <button class="btn f" onclick="ask(t('dev.uirestart'),t('dev.uirestart_m')).then(y=>y&&post('sysrestartui',{},t('dev.uirestart')))" data-t="dev.uirestart">Restart UI</button></div>
    </div>
   </section>

   <!-- WiFi: scan list with inline password entry, saved networks, advanced toggles -->
   <section class="card" id="wifi">
    <div class="ch"><div class="ico"><i data-i="wifi"></i></div><div class="grow"><h3 data-t="wifi.title">WiFi</h3><p data-t="wifi.sub">Scan · Pick · Password · Connect</p></div>
     <button class="btn sm pri" onclick="wifiScan()"><i data-i="refresh"></i><span data-t="wifi.scan">Scan</span></button></div>
    <div class="cb">
     <div class="list" id="wifilist"><div class="empty" data-t="wifi.empty">Press ‘Scan’ to find nearby networks.</div></div>
     <div class="sec" data-t="wifi.saved">Saved networks</div>
     <div class="list" id="wifisaved"><div class="empty"><span class="spin"></span><span data-t="wifi.loading">Loading…</span></div></div>
     <div class="sec" data-t="wifi.adv">Advanced</div>
     <div class="row">
      <button class="btn sm" onclick="r('wifi_enable')" data-t="wifi.on">WiFi on</button>
      <button class="btn sm" onclick="r('wifi_disable')" data-t="wifi.off">WiFi off</button>
      <button class="btn sm ghost" onclick="r('network_state')" data-t="wifi.detail">Network details</button>
      <button class="btn sm danger" onclick="ask(t('wifi.reset_t'),t('wifi.reset_m'),true).then(y=>y&&r('wifi_reset'))" data-t="wifi.reset">Reset</button>
     </div>
    </div>
   </section>

   <!-- System: identity, statistics queries, maintenance, and the power/reset danger zone -->
   <section class="card" id="system">
    <div class="ch"><div class="ico"><i data-i="cpu"></i></div><div class="grow"><h3 data-t="sys.title">System</h3><p data-t="sys.sub">Device info · Maintenance</p></div></div>
    <div class="cb">
     <dl class="kv" style="margin:0">
      <dt data-t="sys.name">Name</dt><dd id="i_name">—</dd>
      <dt data-t="sys.model">Model</dt><dd id="i_model">—</dd>
      <dt data-t="sys.fw">Firmware / API</dt><dd id="i_fw">—</dd>
      <dt data-t="sys.ip">IP address</dt><dd id="i_ip">—</dd>
      <dt data-t="sys.misc">Sound · Auto unload</dt><dd id="i_misc">—</dd>
     </dl>
     <div class="row">
      <div class="field f"><label data-t="sys.pname">Printer name</label><input id="newname" data-tp="sys.newname" placeholder="New name"></div>
      <button class="btn" onclick="r('change_machine_name',{machine_name:$('newname').value})" data-t="sys.rename">Rename</button>
     </div>
     <div class="sec" data-t="sys.query">Queries</div>
     <div class="chipset">
      <button class="chip" onclick="r('get_statistics')" data-t="sys.stats">Statistics</button>
      <button class="chip" onclick="r('get_persistent_statistics')" data-t="sys.pstats">Lifetime statistics</button>
      <button class="chip" onclick="r('get_print_history')" data-t="sys.history">Print history</button>
      <button class="chip" onclick="r('get_tool_usage_stats')" data-t="sys.toolusage">Tool usage</button>
      <button class="chip" onclick="r('get_machine_config')" data-t="sys.mconfig">Machine config</button>
      <button class="chip" onclick="r('get_config')" data-t="sys.config">Settings</button>
      <button class="chip" onclick="r('get_unique_identifiers')" data-t="sys.ids">Identifiers</button>
      <button class="chip" onclick="r('is_endstop_triggered')" data-t="sys.endstop">Endstops</button>
      <button class="chip" onclick="r('get_authorized')" data-t="sys.auth">Auth status</button>
      <button class="chip" onclick="r('get_system_information')" data-t="sys.rawinfo">Raw info</button>
     </div>
     <div class="sec" data-t="sys.maint">Maintenance</div>
     <div class="bgrid">
      <button class="btn sm" onclick="r('run_diagnostics',{tests:[]})" data-t="sys.diag">Run diagnostics</button>
      <button class="btn sm" onclick="r('zip_logs',{zip_path:'logs.zip'})" data-t="sys.zip">Zip logs</button>
      <button class="btn sm" onclick="r('firmware_cleanup')" data-t="sys.fwclean">Firmware cleanup</button>
      <button class="btn sm" onclick="r('update_available_firmware',{only_notify:true})" data-t="sys.update">Check for updates</button>
     </div>
     <div class="danger-zone">
      <div class="grow"><b data-t="sys.danger">Power · Reset</b><small data-t="sys.dangers">Directly affects printer operation</small></div>
      <button class="btn sm" onclick="ask(t('sys.reboot'),t('sys.reboot_m')).then(y=>y&&post('sysreboot',{},t('sys.reboot')))"><i data-i="refresh"></i><span data-t="sys.reboot">Reboot</span></button>
      <button class="btn sm danger" onclick="ask(t('sys.poweroff'),t('sys.poweroff_m'),true).then(y=>y&&post('syskillpower',{},t('sys.poweroff')))"><i data-i="power"></i><span data-t="sys.poweroff">Power off</span></button>
      <button class="btn sm danger" onclick="ask(t('sys.sshoff'),t('sys.sshoff_m'),true).then(y=>y&&r('clear_ssh_id',{filepath:'/var/ssh/authorized_keys'}))" data-t="sys.sshoff">Disable SSH</button>
      <button class="btn sm danger" onclick="ask(t('sys.factory'),t('sys.factory_m'),true).then(y=>y&&r('reset_to_factory',{clear_calibration:false}))" data-t="sys.factory">Factory reset</button>
     </div>
    </div>
   </section>

   <!-- RPC console: any firmware method with a JSON parameter object -->
   <section class="card" id="console">
    <div class="ch"><div class="ico"><i data-i="term"></i></div><div class="grow"><h3 data-t="con.title">RPC console</h3><p data-t="con.sub">Call firmware methods directly</p></div></div>
    <div class="cb">
     <div class="row">
      <div class="field f" style="flex:3"><label data-t="con.method">Method</label><select id="m" onchange="fillParams()"></select></div>
      <div class="field" style="width:96px"><label data-t="con.timeout">Timeout</label><div class="inp"><input id="mto" type="number" value="60"><span data-t="con.sec">s</span></div></div>
     </div>
     <div class="field"><label data-t="con.params">Parameters (JSON)</label><textarea id="mp" rows="5">{}</textarea></div>
     <div class="row"><button class="btn pri" onclick="callRaw()"><i data-i="play"></i><span data-t="con.call">Call</span></button></div>
    </div>
   </section>

   <!-- Response pane shared by every action -->
   <section class="card span2" id="output">
    <div class="ch"><div class="ico"><i data-i="doc"></i></div><div class="grow"><h3 data-t="out.title">Response</h3><p id="outmeta" data-t="out.none">No calls yet</p></div>
     <button class="btn sm ghost" onclick="copyOut()"><i data-i="copy"></i><span data-t="out.copy">Copy</span></button>
     <button class="btn sm ghost" onclick="$('outbody').textContent='';$('outmeta').textContent=t('out.cleared')" data-t="out.clear">Clear</button></div>
    <pre class="out" id="outbody"></pre>
   </section>
  </div>
 </div>
</div>
</div>

<!-- Toast + confirmation modal used by ask() -->
<div class="toast" id="toast"></div>
<div class="modal hide" id="modal"><div class="sheet"><h4 id="mt"></h4><p id="mmsg"></p>
 <div class="row"><button class="btn ghost" id="mno" data-t="modal.cancel">Cancel</button><button class="btn pri" id="myes" data-t="modal.ok">OK</button></div></div></div>

<script>
// Short-hands and shared state.  CAT = RPC catalogue from /api/catalogue,
// STEP = selected jog distance (mm), LAST = last response text for the Copy button.
const $=id=>document.getElementById(id);
let CAT={params:{},groups:[]},STEP=10,LAST='';

// ---- i18n ----
// LANGS: {code: {key: text, _lang: native name}} for every web/i18n/*.json, embedded
// by the server.  Resolution order: localStorage choice -> Z18_LANG -> browser
// languages (zh variants mapped to Hans/Hant) -> English.
const LANGS=__LANGS__;
const DEFAULT_LANG=__DEFAULT_LANG__;
let LANG='en';
// Pick the initial language code (see order above).
function pickLang(){let s=null;try{s=localStorage.getItem('lang');}catch(e){}
 if(s&&LANGS[s])return s;if(DEFAULT_LANG&&LANGS[DEFAULT_LANG])return DEFAULT_LANG;
 for(const nl of (navigator.languages||[navigator.language||'en'])){const l=nl.toLowerCase();
  if(l.startsWith('zh')){if(/tw|hk|mo|hant/.test(l))return 'zh-Hant';return 'zh-Hans';}
  const base=l.split('-')[0];const hit=Object.keys(LANGS).find(c=>c.toLowerCase()===l||c.toLowerCase()===base);if(hit)return hit;}
 return 'en';}
// Translate key k; missing keys fall back to English, then to the key itself.
// v is an optional {name: value} map substituted into {name} placeholders.
function t(k,v){let s=(LANGS[LANG]&&LANGS[LANG][k])??(LANGS.en[k]??k);if(v)for(const x in v)s=s.split('{'+x+'}').join(v[x]);return s;}
// Re-render every keyed attribute for the current LANG and rebuild the console
// dropdown (group labels are translated).  PM_KEY is reset so process buttons re-render.
function applyLang(){document.documentElement.lang=LANG;document.title=t('app.title');
 document.querySelectorAll('[data-t]').forEach(e=>{e.textContent=t(e.dataset.t);});
 document.querySelectorAll('[data-tt]').forEach(e=>{e.title=t(e.dataset.tt);});
 document.querySelectorAll('[data-tp]').forEach(e=>{e.placeholder=t(e.dataset.tp);});
 document.querySelectorAll('[data-ta]').forEach(e=>{e.alt=t(e.dataset.ta);});
 $('p_sub_t').textContent=t('tile.extA');$('lang').value=LANG;PM_KEY='';loadCat();}
// Language dropdown handler: persist the choice and re-render.
function setLang(c){if(!LANGS[c])return;LANG=c;try{localStorage.setItem('lang',c);}catch(e){}applyLang();status();}
// Populate the language dropdown with each table's native name, then choose the language.
(function(){const sel=$('lang');Object.keys(LANGS).forEach(c=>{const o=document.createElement('option');o.value=c;o.textContent=LANGS[c]._lang||c;sel.appendChild(o);});LANG=pickLang();})();

// Inline SVG icon paths (24x24 stroke icons); <i data-i=name> placeholders are replaced below.
const ICONS={
 screen:'<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
 back:'<path d="M9 14L4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3"/>',
 cam:'<path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2"/>',
 grid:'<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
 move:'<path d="M5 9l-3 3 3 3M9 5l3-3 3 3M15 19l-3 3-3-3M19 9l3 3-3 3M2 12h20M12 2v20"/>',
 therm:'<path d="M14 4v10.54a4 4 0 1 1-4 0V4a2 2 0 0 1 4 0Z"/>',
 layers:'<path d="M12 2 2 7l10 5 10-5-10-5Z"/><path d="m2 17 10 5 10-5M2 12l10 5 10-5"/>',
 target:'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><path d="M12 1v4M12 19v4M1 12h4M19 12h4"/>',
 wifi:'<path d="M5 12.55a11 11 0 0 1 14.08 0M1.42 9a16 16 0 0 1 21.16 0M8.53 16.11a6 6 0 0 1 6.94 0M12 20h.01"/>',
 sun:'<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
 cpu:'<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/>',
 term:'<path d="m4 17 6-6-6-6M12 19h8"/>',
 stop:'<rect x="5" y="5" width="14" height="14" rx="2"/>',
 box:'<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
 spool:'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.5"/><path d="M12 3v6.5M12 14.5V21"/>',
 net:'<rect x="2" y="14" width="20" height="7" rx="2"/><path d="M6 17.5h.01M10 17.5h.01M12 14V8M8 5h8M12 8V5"/>',
 park:'<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M9 17V7h4a3 3 0 0 1 0 6H9"/>',
 up:'<path d="M12 19V5M5 12l7-7 7 7"/>',down:'<path d="M12 5v14M19 12l-7 7-7-7"/>',
 left:'<path d="M19 12H5M12 19l-7-7 7-7"/>',right:'<path d="M5 12h14M12 5l7 7-7 7"/>',
 home:'<path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1Z"/>',
 flame:'<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.07-2.14-.22-4.05 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.15.43-2.29 1-3a2.5 2.5 0 0 0 2.5 2.5Z"/>',
 snow:'<path d="M12 2v20M4.93 4.93l14.14 14.14M2 12h20M4.93 19.07 19.07 4.93"/>',
 upload:'<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"/>',
 play:'<path d="M6 4l14 8-14 8V4Z"/>',repeat:'<path d="m17 2 4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14M7 22l-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/>',
 refresh:'<path d="M21 12a9 9 0 1 1-2.64-6.36L21 8"/><path d="M21 3v5h-5"/>',
 power:'<path d="M12 2v10M18.36 6.64a9 9 0 1 1-12.73 0"/>',
 doc:'<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
 copy:'<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
 lock:'<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>'
};
const svg=n=>'<svg class="ic'+(n==='lock'?' lock':'')+'" viewBox="0 0 24 24">'+(ICONS[n]||'')+'</svg>';
document.querySelectorAll('[data-i]').forEach(e=>{e.outerHTML=svg(e.dataset.i);});

// HTML-escape untrusted text before using innerHTML.
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
// Syntax-colour a JSON value (or plain string) for the response pane.
function hl(o){const s=esc(typeof o==='string'?o:JSON.stringify(o,null,2));
 return s.replace(/(&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;)(\s*:)?|\b(true|false|null)\b|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/g,(m,str,colon,kw)=>{
  if(str)return colon?'<span class="k">'+str+'</span>'+colon:'<span class="s">'+str+'</span>';
  if(kw)return '<span class="b">'+m+'</span>';return '<span class="n">'+m+'</span>';});}
// Transient bottom notification; kind is '', 'ok' or 'bad'.
function toast(m,kind){const tt=$('toast');tt.textContent=m;tt.className='toast show '+(kind||'');clearTimeout(tt._);tt._=setTimeout(()=>tt.className='toast',2800);}
// Show a response in the output pane with a label and timestamp.
function out(o,label,ok){LAST=typeof o==='string'?o:JSON.stringify(o,null,2);$('outbody').innerHTML=hl(o);$('outmeta').textContent=(ok===false?t('out.fail'):'')+(label||t('out.resp'))+' · '+new Date().toLocaleTimeString();}
function copyOut(){navigator.clipboard&&navigator.clipboard.writeText(LAST).then(()=>toast(t('out.copied'),'ok'));}
// Confirmation modal returning a Promise<boolean>; Enter = OK, Esc/backdrop = cancel.
function ask(title,msg,danger){return new Promise(res=>{$('mt').textContent=title;$('mmsg').textContent=msg;const y=$('myes');y.className='btn '+(danger?'solid-danger':'pri');$('modal').classList.remove('hide');
 const done=v=>{$('modal').classList.add('hide');document.removeEventListener('keydown',kd);res(v);};
 const kd=e=>{if(e.key==='Escape')done(false);if(e.key==='Enter')done(true);};
 document.addEventListener('keydown',kd);y.onclick=()=>done(true);$('mno').onclick=()=>done(false);$('modal').onclick=e=>{if(e.target.id==='modal')done(false);};y.focus();});}

// POST /api/<cmd> with a JSON body.  Shows a toast, prints the result, and
// refreshes the status shortly after so the dashboard reflects the action.
async function post(cmd,body,label){const lb=label||cmd;
 try{const rs=await fetch('/api/'+cmd,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const j=await rs.json();
  if(!j.ok){toast(t('act.fail',{l:lb,e:j.error}),'bad');out(j,lb,false);}else{toast(t('act.done',{l:lb}),'ok');if(j.data!==undefined&&j.data!==null)out(j.data,lb,true);}
  setTimeout(status,600);return j;}catch(e){toast(t('act.fail',{l:lb,e}),'bad');}}
// Raw firmware RPC through the generic /api/rpc action.
const r=(m,p)=>post('rpc',{method:m,params:p||{}},m);

// ---- motion ----
function setStep(b){STEP=+b.dataset.v;document.querySelectorAll('#steps button').forEach(x=>x.classList.toggle('on',x===b));}
// Relative jog: axis letter and sign; distance comes from STEP, speed from the optional input.
function jog(a,s){const sp=parseFloat($('jspeed').value)||0;const b={axis:a,mm:STEP*s};if(sp)b.speed=sp;post('jog',b,a.toUpperCase()+(s>0?'+':'−')+STEP+'mm');}
// Extruder push/pull is a jog on the A axis.
function extrude(mm){post('jog',{axis:'a',mm},t(mm>0?'move.extrude':'move.retract',{mm:Math.abs(mm)}));}
// Absolute move; empty fields keep the current coordinate (server fills them in).
function goto(){const b={};['x','y','z'].forEach(k=>{const v=$('g'+k).value;if(v!=='')b[k]=+v;});post('goto',b,t('move.gotolabel'));}

// ---- LCD mirror + dial ----
// The server long-polls the printer-side helper; we long-poll the server:
// GET /api/lcd.png?seq=<last seq> returns as soon as a newer frame exists
// (X-Seq header carries its number) or after ~8 s with the same frame.
// Dial mapping: click / Enter / Space = push, wheel / arrows = rotate
// (positive = up/previous), Esc / Backspace = the physical Back button.
let lcdSeq=-1,lcdOn=true,lcdCtl=null;
// Long-poll loop; runs while the Live mirror switch is on.
async function lcdLoop(){while(lcdOn){try{lcdCtl=new AbortController();const rs=await fetch('/api/lcd.png?seq='+lcdSeq,{signal:lcdCtl.signal});
 if(!rs.ok){const j=await rs.json().catch(()=>({}));setLcdTag('bad',j.error||t('lcd.err'));await new Promise(z=>setTimeout(z,2000));continue;}
 const seq=+rs.headers.get('X-Seq');const b=await rs.blob();if(seq!==lcdSeq){const im=$('lcd_img');const u=URL.createObjectURL(b);im.onload=()=>URL.revokeObjectURL(u);im.src=u;lcdSeq=seq;}
 setLcdTag('ok',t('lcd.liveok'));}catch(e){if(!lcdOn)break;setLcdTag('bad',t('lcd.lost'));await new Promise(z=>setTimeout(z,2000));}}}
// Status tag next to the LCD title (ok / bad / neutral).
function setLcdTag(c,txt){const tg=$('lcd_tag');tg.className='tag '+c;tg.textContent=txt;tg.removeAttribute('data-t');}
// Live mirror switch: start the loop or abort the in-flight long-poll.
function lcdLive(on){lcdOn=on;if(on)lcdLoop();else{if(lcdCtl)lcdCtl.abort();setLcdTag('',t('lcd.stopped'));}}
// Send one dial command: {op:'rel',n} | {op:'press'} | {op:'back'} | {op:'refresh'}.
async function lcdSend(body){try{const j=await api('lcd',body);if(!j.ok)toast('LCD: '+j.error,'bad');}catch(e){toast('LCD: '+e,'bad');}}
function lcdRel(dir){const st=Math.max(1,Math.min(8,+$('lcd_step').value||1));lcdSend({op:'rel',n:dir*st});}
function lcdPress(){lcdSend({op:'press'});}
function lcdBack(){lcdSend({op:'back'});}
function lcdRefresh(){lcdSend({op:'refresh'});}
// Bind mouse / wheel / keyboard on the LCD bezel to the virtual dial and start streaming.
// Wheel events are rate-limited to one detent per 120 ms.
window.addEventListener('DOMContentLoaded',()=>{const box=$('lcd_box');let wl=0;
 box.addEventListener('click',()=>{lcdPress();box.focus();});
 box.addEventListener('wheel',e=>{e.preventDefault();const now=Date.now();if(now-wl<120)return;wl=now;lcdRel(e.deltaY>0?-1:1);},{passive:false});
 box.addEventListener('keydown',e=>{if(e.key==='ArrowDown'||e.key==='ArrowRight'){e.preventDefault();lcdRel(-1);}else if(e.key==='ArrowUp'||e.key==='ArrowLeft'){e.preventDefault();lcdRel(1);}else if(e.key==='Enter'||e.key===' '){e.preventDefault();lcdPress();}else if(e.key==='Escape'||e.key==='Backspace'){e.preventDefault();lcdBack();}});
 lcdLoop();});

// ---- camera ----
// Snapshots are fetched from /api/cam.jpg (the server proxies the printer's JPEG).
// The rotation chosen by the user is remembered in localStorage.
let camTimer=null,camRot=0;
try{camRot=+localStorage.getItem('camRot')||0;}catch(e){}
function camApply(){const im=$('cam_img');im.dataset.r=camRot;im.style.transform='rotate('+camRot+'deg)';}
function camRotate(){camRot=(camRot+90)%360;try{localStorage.setItem('camRot',camRot);}catch(e){}camApply();}
// Take one snapshot; preload the image so a failed capture never blanks the view.
function camShot(){return new Promise(res=>{const im=$('cam_img'),tg=$('cam_tag');tg.removeAttribute('data-t');tg.className='tag';tg.textContent=t('cam.taking');
 const u='/api/cam.jpg?t='+Date.now();const pre=new Image();
 pre.onload=()=>{im.src=u;camApply();tg.className='tag ok';tg.textContent=new Date().toLocaleTimeString();res(true);};
 pre.onerror=()=>{tg.className='tag bad';tg.textContent=t('cam.fail');res(false);};pre.src=u;});}
// Auto refresh: re-arm a 3 s timer after each completed snapshot.
function camLive(on){clearTimeout(camTimer);camTimer=null;if(on){const tick=async()=>{await camShot();if($('cam_live').checked)camTimer=setTimeout(tick,3000);};tick();}}
// Load / unload filament at the chosen nozzle temperature (chamber target passed along).
function fil(action){post('filament',{action,temp:+$('temp_l').value,chamber:+$('temp_c').value},t(action==='load'?'temp.loadl':'temp.unloadl'));}

// ---- print upload ----
// Drag-and-drop or click to pick a .makerbot file, then POST it as multipart
// to /api/print together with the plate-clear flag.
const drop=$('drop'),fileIn=$('file');
fileIn.onchange=()=>{const f=fileIn.files[0];const fn=$('fname');if(f){fn.removeAttribute('data-t');fn.textContent=f.name+' · '+(f.size/1048576).toFixed(1)+' MB';}else{fn.dataset.t='print.drop';fn.textContent=t('print.drop');}};
['dragenter','dragover'].forEach(e=>drop.addEventListener(e,ev=>{ev.preventDefault();drop.classList.add('over');}));
['dragleave','drop'].forEach(e=>drop.addEventListener(e,ev=>{ev.preventDefault();drop.classList.remove('over');}));
drop.addEventListener('drop',ev=>{if(ev.dataTransfer.files.length){fileIn.files=ev.dataTransfer.files;fileIn.onchange();}});
// Upload the selected file and start printing.
async function doPrint(){const f=fileIn.files[0];if(!f){toast(t('print.nofile'),'bad');return;}
 const fd=new FormData();fd.append('file',f);fd.append('plate_clear',$('plate').checked?'1':'0');toast(t('print.uploading',{f:f.name}));
 try{const res=await fetch('/api/print',{method:'POST',body:fd});const j=await res.json();toast(j.ok?t('print.started'):t('print.fail',{e:j.error}),j.ok?'ok':'bad');out(j.ok?j.data:j,t('print.label',{f:f.name}),j.ok);setTimeout(status,800);}catch(e){toast(t('print.fail',{e}),'bad');}}

// ---- console ----
// Prefill the parameter editor with the selected method's parameter names.
function fillParams(){const m=$('m').value;const o={};(CAT.params[m]||[]).forEach(k=>o[k]=null);$('mp').value=JSON.stringify(o,null,2);}
// Call the selected method with the JSON in the editor.
async function callRaw(){const m=$('m').value;let p;try{p=JSON.parse($('mp').value||'{}');}catch(e){toast(t('con.badjson'),'bad');return;}
 await post('rpc',{method:m,params:p,timeout:+$('mto').value||60},m);}
// Fetch the method catalogue once and (re)build the grouped dropdown in the current language.
async function loadCat(){try{if(!CAT.groups.length){CAT=await (await fetch('/api/catalogue')).json();}const sel=$('m');const cur=sel.value;sel.innerHTML='';
 CAT.groups.forEach(([g,names])=>{const og=document.createElement('optgroup');og.label=t(g);names.forEach(n=>{const o=document.createElement('option');o.value=n;o.textContent=n+'('+(CAT.params[n]||[]).join(', ')+')';og.appendChild(o);});sel.appendChild(og);});
 if(cur)sel.value=cur;fillParams();}catch(e){}}

// ---- wifi ----
// Four-bar signal indicator from a 0-100 strength value.
function sig(s){s=s||0;const lv=s>=70?4:s>=50?3:s>=30?2:1;let h='<span class="sig">';for(let i=1;i<=4;i++)h+='<i class="'+(i<=lv?'on':'')+'" style="height:'+(3+i*2.6)+'px"></i>';return h+'</span>';}
// Like post() but silent: returns the parsed JSON without toasts.
async function api(cmd,body){const rs=await fetch('/api/'+cmd,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});return rs.json();}
// Scan and render the access point list.
async function wifiScan(){const box=$('wifilist');box.innerHTML='<div class="empty"><span class="spin"></span>'+esc(t('wifi.scanning'))+'</div>';
 try{const j=await api('wifiscan');if(!j.ok){box.innerHTML='';box.appendChild(emptyEl(t('wifi.scanfail',{e:j.error})));return;}renderWifiList(j.data||[]);}catch(e){box.innerHTML='';box.appendChild(emptyEl(t('wifi.scanfail',{e})));}}
function emptyEl(txt){const d=document.createElement('div');d.className='empty';d.textContent=txt;return d;}
// Build the AP rows.  Open networks connect on click; locked ones expand a
// password field.  Saved networks get a Forget button.
function renderWifiList(list){const box=$('wifilist');box.innerHTML='';
 if(!list.length){box.appendChild(emptyEl(t('wifi.none')));return;}
 list.forEach(ap=>{
  const row=document.createElement('div');row.className='ap';
  const h=document.createElement('div');h.className='ap-h';
  const nm=document.createElement('span');nm.className='nm';nm.textContent=ap.name;
  if(ap.connected){const b=document.createElement('span');b.className='badge';b.textContent=t('wifi.connected');nm.appendChild(b);}
  else if(ap.saved){const b=document.createElement('span');b.className='badge mut';b.textContent=t('wifi.savedb');nm.appendChild(b);}
  const meta=document.createElement('span');meta.className='meta';
  meta.innerHTML=(ap.locked?svg('lock'):'')+sig(ap.strength)+'<span>'+(+ap.strength||0)+'%</span>';
  h.appendChild(nm);h.appendChild(meta);
  const b=document.createElement('div');b.className='ap-b hide';
  const pw=document.createElement('input');pw.type='password';pw.placeholder=t('wifi.pw');pw.autocomplete='off';
  const go=document.createElement('button');go.className='btn pri';go.textContent=t('wifi.connect');
  b.appendChild(pw);b.appendChild(go);
  if(ap.saved){const fg=document.createElement('button');fg.className='btn danger';fg.textContent=t('wifi.forget');
   fg.onclick=()=>ask(t('wifi.forget_t'),t('wifi.forget_m',{n:ap.name}),true).then(y=>y&&wifiForget(ap.path));b.appendChild(fg);}
  h.onclick=()=>{if(!ap.locked){wifiConnect(ap.path,ap.name,'');return;}
   const open=b.classList.toggle('hide')===false;row.classList.toggle('open',open);if(open)pw.focus();};
  pw.onkeydown=e=>{if(e.key==='Enter')wifiConnect(ap.path,ap.name,pw.value);};
  go.onclick=()=>wifiConnect(ap.path,ap.name,pw.value);
  row.appendChild(h);row.appendChild(b);box.appendChild(row);});}
// Connect to a service path and refresh the saved list / status afterwards.
async function wifiConnect(path,name,password){toast(t('wifi.connecting',{n:name}));
 try{const j=await api('wificonnect',{path,name,password});if(j.ok){toast(t('wifi.conn_ok',{n:name}),'ok');out(j.data,t('wifi.conn_label'),true);}else{toast(t('wifi.conn_fail',{e:j.error}),'bad');out(j,t('wifi.conn_label'),false);}}catch(e){toast(t('wifi.conn_fail',{e}),'bad');}
 wifiLoadSaved();setTimeout(status,800);}
async function wifiForget(path){try{const j=await api('wififorget',{path});toast(j.ok?t('wifi.forgot'):t('print.fail',{e:j.error}),j.ok?'ok':'bad');}catch(e){toast(t('print.fail',{e}),'bad');}wifiLoadSaved();}
// Render the networks connman has stored (favourites).
async function wifiLoadSaved(){const box=$('wifisaved');
 try{const j=await api('wifisaved');box.innerHTML='';if(!j.ok){box.appendChild(emptyEl(t('wifi.loadfail',{e:j.error})));return;}
  const list=j.data||[];if(!list.length){box.appendChild(emptyEl(t('wifi.nosaved')));return;}
  list.forEach(s=>{const row=document.createElement('div');row.className='ap';const h=document.createElement('div');h.className='ap-h';h.style.cursor='default';
   const nm=document.createElement('span');nm.className='nm';nm.textContent=s.name;
   if(s.connected){const b=document.createElement('span');b.className='badge';b.textContent=t('wifi.connected');nm.appendChild(b);}
   const btn=document.createElement('button');btn.className='btn sm danger';btn.textContent=t('wifi.forget');
   btn.onclick=()=>ask(t('wifi.forget_t'),t('wifi.forget_m',{n:s.name}),true).then(y=>y&&wifiForget(s.path));
   h.appendChild(nm);h.appendChild(btn);row.appendChild(h);box.appendChild(row);});
 }catch(e){box.innerHTML='';box.appendChild(emptyEl(t('wifi.loadfail',{e})));}}

// ---- status ----
// Temperature gauge: fill = current/max, marker = target; heat gradient while a target is set.
function gauge(id,cur,tgt,max){const g=$(id),bar=g.querySelector('i'),mk=g.querySelector('b');
 bar.style.width=Math.max(0,Math.min(100,(+cur||0)/max*100))+'%';g.classList.toggle('heat',(+tgt||0)>0);
 if((+tgt||0)>0){mk.classList.remove('hide');mk.style.left='calc('+Math.min(100,tgt/max*100)+'% - 1px)';}else mk.classList.add('hide');}
const n1=v=>v==null?'—':(+v).toFixed(1);
// Connection pill in the header.
function setConn(ok){$('conn').className='pill '+(ok?'ok':'bad');const c=$('conntxt');c.removeAttribute('data-t');c.textContent=t(ok?'conn.ok':'conn.bad');}
// One-line summary of the firmware's network_state object.
function fmtNet(n){if(!n||typeof n!=='object')return n?String(n):'—';const p=[];
 if(n.state)p.push(n.state==='ethernet'?t('net.eth'):n.state);if(n.gateway)p.push('GW '+n.gateway);if(n.wifi)p.push('WiFi '+n.wifi);if(n.static)p.push(t('net.static'));return p.join(' · ')||'—';}
// Process-method buttons: a running firmware process (print, load filament,
// levelling...) exposes the methods it currently accepts, e.g. stop_filament or
// acknowledge_level -- the confirmations normally given with the dial.  Known
// methods get a translated label (pm.* keys); unknown ones show their raw name.
const PM_KEYS=['stop_filament','acknowledge_level','continue_leveling','resume','suspend','acknowledged','done','retry','skip'];
const pmLabel=m=>PM_KEYS.includes(m)?t('pm.'+m):m;
let PM_KEY='';
// Rebuild the buttons only when the method set or cancellability changes.
function procButtons(pr){const box=$('proc_btns');const ms=pr&&Array.isArray(pr.methods)?pr.methods:[];
 const key=ms.join(',')+'|'+(pr&&pr.cancellable);if(key===PM_KEY)return;PM_KEY=key;box.innerHTML='';
 ms.forEach(m=>{const b=document.createElement('button');b.className='btn pri sm';b.textContent=pmLabel(m);
  b.onclick=()=>post('rpc',{method:'process_method',params:{method:m,params:{}}},pmLabel(m));box.appendChild(b);});
 if(pr&&pr.cancellable){const c=document.createElement('button');c.className='btn danger sm';c.textContent=t('pm.cancel');
  c.onclick=()=>ask(t('pm.cancel'),t('pm.cancel_m',{n:pr.name||t('pm.current')}),true).then(y=>y&&post('cancel',{force:false},t('pm.cancel')));box.appendChild(c);}}
// Poll /api/status and update every dashboard element.  Elements whose text
// becomes dynamic drop their data-t so applyLang() does not overwrite them.
async function status(){try{const j=await (await fetch('/api/status')).json();if(!j.ok)throw 0;const d=j.data;setConn(true);
 const fw=d.fw?`${d.fw.major}.${d.fw.minor}.${d.fw.bugfix}.${d.fw.build}`:'—';
 $('h_name').removeAttribute('data-t');$('h_name').textContent=d.name||'MakerBot Z18';$('side_name').removeAttribute('data-t');$('side_name').textContent=d.name||'—';$('side_fw').textContent=fw;$('side_model').textContent=d.bot_type||'—';
 $('t_ext').textContent=d.ext_cur==null?'—':Math.round(d.ext_cur);gauge('g_ext',d.ext_cur,d.ext_tgt,250);
 const ee=d.ext_err?(d.ext_err==80?t('st.nofil'):t('st.err',{e:d.ext_err})):t('st.ok');
 $('t_ext_s').textContent=(d.ext_tgt>0?t('st.target',{t:d.ext_tgt}):t('st.heatoff'))+' · '+ee;
 $('t_cham').textContent=d.cham_cur==null?'—':Math.round(d.cham_cur);gauge('g_cham',d.cham_cur,d.cham_tgt,70);
 $('t_cham_s').textContent=(d.cham_tgt>0?t('st.target',{t:d.cham_tgt}):t('st.heatoff'))+' · '+t('st.door')+' '+t(d.door_open?'st.open':'st.closed');
 const p=d.pos||[];$('p_x').textContent=n1(p[0]);$('p_y').textContent=n1(p[1]);$('p_z').textContent=n1(p[2]);$('p_a').textContent=n1(p[3]);$('p_sub_t').textContent=t(d.pos_stale?'st.posstale':'tile.extA');$('p_sub').style.color=d.pos_stale?'var(--warn)':'';
 $('t_fil').textContent=t(d.filament?'st.detected':'st.none');
 const tg=$('t_fil_tag');tg.className='tag '+(d.tool_present?(d.filament?'ok':'warn'):'bad');tg.textContent=d.tool_present?t('st.tool',{id:d.tool_id}):t('st.notool');
 $('t_ip').textContent=d.ip||'—';$('t_net').textContent=fmtNet(d.net);
 $('i_name').textContent=d.name||'—';$('i_model').textContent=(d.bot_type||'')+(d.machine_type?' / '+d.machine_type:'');
 $('i_fw').textContent=fw+' / '+(d.api||'?');$('i_ip').textContent=d.ip||'—';$('i_misc').textContent=t(d.sound?'st.on':'st.off')+' · '+d.auto_unload;
 const pr=d.process,pp=$('procpill');pp.removeAttribute('data-t');
 if(pr){const nm=pr.name||t('st.busy');pp.className='pill busy hide-sm';pp.innerHTML='<span class="spin" style="margin-right:2px;width:11px;height:11px"></span>';pp.appendChild(document.createTextNode(nm));
  $('proc').classList.remove('hide');$('proc_name').textContent=nm;$('proc_step').textContent=pr.step||'';
  const pc=typeof pr.progress==='number'?pr.progress:null;$('proc_bar').style.width=(pc||0)+'%';$('proc_pct').textContent=pc==null?'':pc+'%';procButtons(pr);}
 else{pp.className='pill hide-sm';pp.textContent=t('st.idle');$('proc').classList.add('hide');procButtons(null);}
 }catch(e){setConn(false);}}

// Highlight the sidebar entry of the section currently in view.
const navs=[...document.querySelectorAll('.nav')];
const io=new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting){navs.forEach(a=>a.classList.toggle('on',a.getAttribute('href')==='#'+e.target.id));}});},{rootMargin:'-30% 0px -60% 0px'});
navs.forEach(a=>{const tt=document.querySelector(a.getAttribute('href'));if(tt)io.observe(tt);});

// Boot: translate, first status, saved WiFi list, then poll status every 4 s.
applyLang();status();wifiLoadSaved();setInterval(status,4000);
</script></body></html>"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _lan_ip():
    """Best-effort local address other LAN devices can reach this panel on.

    Connecting a UDP socket towards the printer selects the interface that
    routes to it, without sending any packet.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((z18ctl.HOST, 9))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "<this-pc-ip>"


def main():
    """Serve forever on LISTEN; print the URLs to open."""
    srv = ThreadingHTTPServer(LISTEN, PanelHandler)
    print("Z18 web control panel  (printer %s, languages: %s)" % (z18ctl.HOST, ", ".join(sorted(LANGS))))
    print("  local:   http://127.0.0.1:%d" % LISTEN[1])
    print("  network: http://%s:%d   (open on phone/tablet on the same LAN)" % (_lan_ip(), LISTEN[1]), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
        sys.exit(0)


if __name__ == "__main__":
    main()
