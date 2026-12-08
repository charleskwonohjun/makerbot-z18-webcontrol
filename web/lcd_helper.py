# z18 LCD helper -- runs ON THE PRINTER (Python 3.4.3).
#
# Copyright (c) 2026 Charles KWON OhJun <charleskwonohjun@gmail.com>
# SPDX-License-Identifier: MIT
#
# z18web.py uploads this file to /home/z18_lcdh.py and runs it over one
# persistent SSH session.  It mirrors the LCD framebuffer to the web panel and
# injects dial/button events so the physical jog dial is not needed.
#
# Protocol (binary-safe, newline-delimited):
#   stdout: "F <len>\n" + <len> raw RGB565 bytes   whenever the LCD changes
#           "E <message>\n"                        on an injection error
#   stdin : "rel <n>"             rotate the dial n detents
#                                 (+ = up/previous, - = down/next)
#           "key <code> [hold]"   press a gpio key for <hold> seconds
#                                 (57 = dial push, 28 = Back; default 0.12 s)
#           "frame"               resend the current frame even if unchanged
#
# Hardware facts this relies on:
#   /dev/fb0            320x480 RGB565 virtual framebuffer; the visible
#                       320x240 page is the first 153 600 bytes.
#   /dev/input/event0   rotary encoder: EV_REL / REL_X, value +-1 per detent.
#   /dev/input/event2   gpio-keys: EV_KEY, code 57 (dial push), 28 (Back).
# Writing an input_event struct to an evdev node is delivered to every reader,
# including the Qt UI, so no uinput module is required.
#
# Must stay compatible with Python 3.4: no f-strings, no type hints.
import select
import struct
import sys
import time

FRAME_BYTES = 320 * 240 * 2
FB_DEV = '/dev/fb0'
DIAL_DEV = '/dev/input/event0'
KEYS_DEV = '/dev/input/event2'

EV_SYN, EV_KEY, EV_REL = 0, 1, 2
POLL_S = 0.15            # framebuffer poll interval
DETENT_GAP_S = 0.06      # pause between consecutive dial detents
DEFAULT_HOLD_S = 0.12    # key press duration


def ev(ev_type, code, value):
    """Pack one struct input_event (32-bit kernel: two longs for the timestamp)."""
    return struct.pack('<llHHi', 0, 0, ev_type, code, value)


def inject(dev, packets):
    """Write a batch of packed events (ending in a SYN_REPORT) to an evdev node."""
    f = open(dev, 'wb', 0)
    f.write(packets)
    f.close()


def rotate(n):
    """Turn the dial n detents; sign selects the direction."""
    step = 1 if n > 0 else -1
    for _ in range(abs(n)):
        inject(DIAL_DEV, ev(EV_REL, 0, step) + ev(EV_SYN, 0, 0))
        time.sleep(DETENT_GAP_S)


def press(code, hold):
    """Press and release a gpio key, holding it for `hold` seconds."""
    inject(KEYS_DEV, ev(EV_KEY, code, 1) + ev(EV_SYN, 0, 0))
    time.sleep(hold)
    inject(KEYS_DEV, ev(EV_KEY, code, 0) + ev(EV_SYN, 0, 0))


def handle(line, out):
    """Execute one command line from stdin; returns True to force a frame resend."""
    args = line.split()
    try:
        if args and args[0] == b'rel':
            rotate(int(args[1]))
        elif args and args[0] == b'key':
            hold = float(args[2]) if len(args) > 2 else DEFAULT_HOLD_S
            press(int(args[1]), hold)
        elif args and args[0] == b'frame':
            return True
    except Exception as exc:
        out.write(('E %s\n' % exc).encode())
        out.flush()
    return False


def main():
    """Stream frames on change and service commands until stdin closes."""
    out = sys.stdout.buffer
    inp = sys.stdin.buffer
    fb = open(FB_DEV, 'rb', 0)
    last = None
    while True:
        ready, _, _ = select.select([inp], [], [], POLL_S)
        if ready:
            line = inp.readline()
            if not line:
                break            # SSH session closed: exit cleanly
            if handle(line, out):
                last = None
        fb.seek(0)
        frame = fb.read(FRAME_BYTES)
        if frame != last:
            last = frame
            out.write(('F %d\n' % len(frame)).encode())
            out.write(frame)
            out.flush()


if __name__ == '__main__':
    main()
