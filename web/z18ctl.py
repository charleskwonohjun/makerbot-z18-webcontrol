#!/usr/bin/env python3
"""
z18ctl -- command-line control of a MakerBot Replicator Z18 over the network.

Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
SPDX-License-Identifier: MIT

The printer's ``kaiten`` service exposes a JSON-RPC 2.0 API over TLS on port
12309.  This module wraps that API in a small client class (:class:`Z18`) that
is shared by the web panel (``z18web.py``) and the settings tool
(``firmware/settings/apply_settings.py``), and adds a CLI covering the tasks
normally done on the printer's own jog dial.

The client is *buttonless*: it reauthorises with the ``local_code`` that
``z18_enable_ssh.py`` obtained during the one-time setup (the only moment a
dial press is ever required), so a printer with a broken dial stays usable.

Examples::

    python3 z18ctl.py info
    python3 z18ctl.py pos
    python3 z18ctl.py temp 215          # preheat extruder to 215 C (no wait)
    python3 z18ctl.py cool
    python3 z18ctl.py home              # home all axes
    python3 z18ctl.py jog z +10         # relative move; axis x/y/z/a
    python3 z18ctl.py goto --x 0 --y 0 --z 50
    python3 z18ctl.py loadfil           # load filament (heats + feeds)
    python3 z18ctl.py unloadfil
    python3 z18ctl.py level             # assisted levelling
    python3 z18ctl.py calibz            # calibrate Z offset
    python3 z18ctl.py print model.makerbot
    python3 z18ctl.py cancel
    python3 z18ctl.py leds off
    python3 z18ctl.py reboot
    python3 z18ctl.py rpc get_system_information '{}'

Environment:
    Z18_HOST   printer IP address (default 192.168.2.15)
"""
import argparse
import binascii
import json
import os
import socket
import ssl
import time
from typing import Any, Dict, Optional

# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #

HOST = os.environ.get("Z18_HOST", "192.168.2.15")
PORT = 12309                      # kaiten JSON-RPC over TLS (plain 9999 cannot authorise)
HERE = os.path.dirname(os.path.abspath(__file__))
LOCALCODE_FILE = os.path.join(HERE, "z18_local_code.json")

# Axis indices as understood by pymachine: x=0 y=1 z=2 a=3 (extruder) b=4.
AXES = {"x": 0, "y": 1, "z": 2, "a": 3, "b": 4}


# --------------------------------------------------------------------------- #
# Transport                                                                   #
# --------------------------------------------------------------------------- #

def _ctx() -> ssl.SSLContext:
    """Build a TLS context that can talk to the printer's 2013-era OpenSSL.

    The server presents a self-signed certificate and only offers cipher
    suites and protocol versions that a modern OpenSSL rejects at its default
    security level, so verification is disabled and the security level is
    lowered.  The connection stays on the local network; this is a trade-off
    for compatibility, not a recommendation.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except Exception:
        pass                      # older Python without TLSVersion
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except Exception:
        pass                      # LibreSSL / non-OpenSSL back-ends
    return ctx


class Z18:
    """One JSON-RPC session with the printer.

    kaiten does not frame its messages: JSON objects are simply concatenated
    on the socket, and the server also pushes notifications and its own
    requests (for example LCD prompts) on the same connection.  ``_recv``
    therefore decodes object-by-object from a growing buffer and ``call``
    ignores anything whose ``id`` does not match the pending request.

    Keep sessions short.  The server allows at most 96 simultaneous sockets
    and a connection with an unanswered request stays counted, so callers
    should open a fresh session per task rather than retry on a stale one.
    """

    def __init__(self, host: str = HOST, port: int = PORT, timeout: float = 20):
        raw = socket.create_connection((host, port), timeout=timeout)
        self.s = _ctx().wrap_socket(raw, server_hostname=None)
        self.buf = ""             # undecoded text received so far
        self.id = 0               # last JSON-RPC request id used
        self.timeout = timeout

    # -- low level ---------------------------------------------------------- #

    def _recv(self, timeout: float) -> Any:
        """Return the next complete JSON value from the socket."""
        self.s.settimeout(timeout)
        decoder = json.JSONDecoder()
        while True:
            text = self.buf.lstrip()
            if text:
                try:
                    obj, end = decoder.raw_decode(text)
                except ValueError:
                    pass          # incomplete object: read more
                else:
                    self.buf = text[end:]
                    return obj
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed by printer")
            self.buf += chunk.decode("utf-8", "ignore")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None,
             timeout: Optional[float] = None, raw: Optional[bytes] = None) -> Any:
        """Invoke ``method`` and return its ``result``.

        ``raw`` is appended verbatim after the JSON request; this is how the
        ``put_raw`` transfer RPC expects the file payload to arrive.
        Raises ``RuntimeError`` on a JSON-RPC error and ``TimeoutError`` if no
        matching response arrives within ``timeout`` seconds.
        """
        timeout = timeout or self.timeout
        self.id += 1
        mid = self.id
        blob = json.dumps({"jsonrpc": "2.0", "method": method,
                           "params": params or {}, "id": mid}).encode()
        if raw is not None:
            blob += raw
        self.s.sendall(blob)
        t0 = time.time()
        while time.time() - t0 < timeout:
            obj = self._recv(timeout)
            # Skip notifications and server-initiated requests.
            if isinstance(obj, dict) and obj.get("id") == mid:
                if "error" in obj:
                    raise RuntimeError("%s -> %r" % (method, obj["error"]))
                return obj.get("result")
        raise TimeoutError(method)

    # -- pymachine pass-throughs ------------------------------------------- #
    # Both RPCs call getattr(pymachine, machine_func)(**params); ``params`` is a
    # dict of keyword arguments, not a positional list.

    def query(self, func: str, **kw: Any) -> Any:
        """Read-only machine call (e.g. ``get_axes_position``)."""
        return self.call("machine_query_command",
                         {"machine_func": func, "params": kw})

    def action(self, func: str, name: Optional[str] = None,
               ignore_tool_errors: bool = False, **kw: Any) -> Any:
        """Machine call that moves something (e.g. ``move_axis``).

        Actions run as a short-lived kaiten process; the generous timeout
        covers slow Z travel across the 457 mm axis.
        """
        return self.call("machine_action_command",
                         {"machine_func": func, "params": kw,
                          "name": name, "ignore_tool_errors": ignore_tool_errors},
                         timeout=120)

    # -- session setup ------------------------------------------------------ #

    def handshake(self) -> Any:
        """Mandatory first call; returns basic machine information."""
        return self.call("handshake",
                         {"username": "z18ctl", "host_version": "1.0.0"}, 15)

    def auth(self) -> None:
        """Raise the session to privilege level 2 using the saved local_code."""
        if not os.path.exists(LOCALCODE_FILE):
            raise SystemExit("no %s -- run z18_enable_ssh.py once (needs one knob press)"
                             % LOCALCODE_FILE)
        with open(LOCALCODE_FILE) as fh:
            cred = json.load(fh)
        self.call("reauthorize", {"username": cred["username"],
                                  "local_secret": cred["local_secret"],
                                  "local_code": cred["local_code"]}, 30)

    # -- file transfer ------------------------------------------------------ #

    def upload(self, local_path: str, remote_name: Optional[str] = None,
               fid: int = 7) -> str:
        """Upload a file in one block with put_init / put_raw / put_term.

        Transfer paths are chrooted under ``/home`` on the printer; the
        returned string is the absolute path to pass to ``print``.
        """
        with open(local_path, "rb") as fh:
            data = fh.read()
        remote_name = remote_name or os.path.basename(local_path)
        crc = binascii.crc32(data) & 0xffffffff
        self.call("put_init", {"file_path": remote_name, "file_id": fid,
                               "block_size": len(data), "length": len(data)}, 60)
        self.call("put_raw", {"file_id": fid, "length": len(data)}, 120, raw=data)
        self.call("put_term", {"file_id": fid, "length": len(data), "crc": crc}, 60)
        return "/home/" + remote_name


def connect(auth: bool = True) -> Z18:
    """Open a session, perform the handshake and (by default) authenticate."""
    z = Z18()
    z.handshake()
    if auth:
        z.auth()
    return z


# --------------------------------------------------------------------------- #
# Command line                                                                #
# --------------------------------------------------------------------------- #

def _build_parser() -> argparse.ArgumentParser:
    """Define the CLI sub-commands."""
    ap = argparse.ArgumentParser(description="Z18 network control")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="system information, extruder state, position")
    sub.add_parser("pos", help="current axes position")
    p = sub.add_parser("temp", help="preheat the extruder (no wait)")
    p.add_argument("celsius", type=int)
    sub.add_parser("cool", help="turn all heaters off")
    p = sub.add_parser("home", help="home axes (default xyz)")
    p.add_argument("axes", nargs="?", default="xyz")
    sub.add_parser("park", help="park the gantry")

    p = sub.add_parser("jog", help="relative move of one axis")
    p.add_argument("axis", choices=list(AXES))
    p.add_argument("mm", type=float)
    p.add_argument("--speed", type=float, default=None, help="mm/s (default z 3, others 50)")

    p = sub.add_parser("goto", help="absolute move; omitted axes keep their position")
    for axis in "xyz":
        p.add_argument("--" + axis, type=float, default=None)
    p.add_argument("--speed", type=float, default=100.0)

    p = sub.add_parser("loadfil", help="load filament")
    p.add_argument("--temp", type=int, default=None)
    p.add_argument("--tool", type=int, default=0)
    p = sub.add_parser("unloadfil", help="unload filament")
    p.add_argument("--temp", type=int, default=None)
    p.add_argument("--tool", type=int, default=0)

    sub.add_parser("level", help="assisted levelling")
    sub.add_parser("manuallevel", help="manual levelling")
    sub.add_parser("calibz", help="calibrate Z offset")

    p = sub.add_parser("print", help="upload a .makerbot file and print it")
    p.add_argument("file")
    p.add_argument("--plate-clear", action="store_true",
                   help="ask for the 'build plate clear' confirmation on the LCD")
    p = sub.add_parser("cancel", help="cancel the current process")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("leds", help="chamber and knob LEDs")
    p.add_argument("state", choices=["on", "off"])
    sub.add_parser("reboot", help="reboot the printer")

    p = sub.add_parser("rpc", help="call any kaiten method with a JSON params object")
    p.add_argument("method")
    p.add_argument("params", nargs="?", default="{}")
    return ap


def _cmd_info(z: Z18) -> None:
    """Print a compact summary of the machine state."""
    si = z.call("get_system_information", {}, 20)
    ex = si.get("toolheads", {}).get("extruder", [{}])[0]
    print("name :", si.get("machine_name"))
    print("fw   :", si.get("firmware_version"), "api", si.get("api_version"))
    print("proc :", si.get("current_process"))
    print("ext  : cur %sC / tgt %sC  filament=%s  err=%s" % (
        ex.get("current_temperature"), ex.get("target_temperature"),
        ex.get("filament_presence"), ex.get("error")))
    print("pos  :", z.query("get_axes_position"))


def main() -> None:
    """Parse arguments, connect, run one command."""
    args = _build_parser().parse_args()

    # Every command, including the read-only ones, runs authenticated: the
    # machine_* RPCs require privilege level 2 and the cost is one round trip.
    z = connect(auth=True)

    if args.cmd == "info":
        _cmd_info(z)

    elif args.cmd == "pos":
        print(z.query("get_axes_position"))

    elif args.cmd == "temp":
        # temperature_settings = [nozzle, chamber]; 0 leaves the chamber off.
        print(z.call("preheat", {"temperature_settings": [args.celsius, 0]}, 30))
        print("preheating to %dC (no wait)" % args.celsius)

    elif args.cmd == "cool":
        print(z.call("cool", {"ignore_tool_errors": True}, 30))
        print("cooling")

    elif args.cmd == "home":
        axes = [c for c in args.axes.lower() if c in "xyz"]
        print(z.call("home", {"axes": axes, "preheat": False}, 120))
        print("homed", axes)

    elif args.cmd == "park":
        print(z.call("park", {}, 120))
        print("parked")

    elif args.cmd == "jog":
        # Z is a lead screw lifting the whole build plate: keep it slow.
        speed = args.speed or (3.0 if args.axis == "z" else 50.0)
        print(z.action("move_axis", name="jog", ignore_tool_errors=True,
                       axis=AXES[args.axis], point_mm=args.mm,
                       mm_per_second=speed, relative=True))
        print("jogged %s %+g mm @ %g mm/s" % (args.axis, args.mm, speed))

    elif args.cmd == "goto":
        cur = z.query("get_axes_position")
        point = [args.x if args.x is not None else cur[0],
                 args.y if args.y is not None else cur[1],
                 args.z if args.z is not None else cur[2],
                 0.0]                                   # extruder (a) untouched
        print(z.action("move", name="goto", ignore_tool_errors=True,
                       point_mm=point, mm_per_second=args.speed,
                       relative=[False, False, False, False]))
        print("moved to", point[:3])

    elif args.cmd == "loadfil":
        # None -> the extruder profile's print_temperature_default is used.
        settings = [args.temp, 0] if args.temp else None
        print(z.call("load_filament",
                     {"tool_index": args.tool, "temperature_settings": settings}, 300))
        print("loading filament (follow prompts if any)")

    elif args.cmd == "unloadfil":
        settings = [args.temp, 0] if args.temp else None
        print(z.call("unload_filament",
                     {"tool_index": args.tool, "temperature_settings": settings}, 300))
        print("unloading filament")

    elif args.cmd == "level":
        print(z.call("assisted_level", {}, 600))
        print("assisted leveling started")

    elif args.cmd == "manuallevel":
        print(z.call("manual_level", {}, 600))

    elif args.cmd == "calibz":
        print(z.call("calibrate_z_offset", {}, 600))

    elif args.cmd == "print":
        remote = z.upload(args.file)
        print("uploaded ->", remote)
        print(z.call("print", {"filepath": remote,
                               "ensure_build_plate_clear": bool(args.plate_clear)}, 120))
        print("print started:", os.path.basename(args.file))

    elif args.cmd == "cancel":
        print(z.call("cancel", {"force": args.force}, 60))
        print("cancelled")

    elif args.cmd == "leds":
        if args.state == "off":
            print(z.call("disable_leds", {"disable_knob": True, "disable_chamber": True}, 20))
        else:
            print(z.call("enable_leds", {"enable_knob": True, "enable_chamber": True}, 20))

    elif args.cmd == "reboot":
        # The printer drops the connection while answering; that is success.
        try:
            print(z.call("reboot", {}, 10))
        except Exception as exc:
            print("(connection dropped as expected)", exc)

    elif args.cmd == "rpc":
        result = z.call(args.method, json.loads(args.params), 60)
        print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
