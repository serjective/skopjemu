#!/usr/bin/env python3
"""Real Linux evdev records, IRQs, LED feedback and session input barriers."""
import argparse
from pathlib import Path
import re
import struct
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import PROMPT, ROOT
from test_input import InputGuest, KEY, ABSOLUTE, BUTTON, SCROLL, RELEASE, PAUSE, RESET, STOP, SAVE_TOKEN, STALE_KEY, KEY_A, KEY_B, CAPS_LOCK, RELATIVE, STALE_RELATIVE

EVENT_BYTES = 24  # AArch64 Linux input_event: two 64-bit timeval fields, u16/u16/s32
PRESS_REPORT_BYTES = 2 * EVENT_BYTES  # KEY/BTN event followed by SYN_REPORT


def command(guest, text, timeout=15):
    start = len(guest.stdout)
    guest.send(text.encode() + b"; echo INPUT_STATUS_$?; echo INPUT_COMMAND_DONE\n")
    guest.expect(b"\r\nINPUT_COMMAND_DONE\r\n", start=start, timeout=timeout)
    guest.expect(PROMPT, start=start)
    report = bytes(guest.stdout[start:])
    assert b"\r\nINPUT_STATUS_0\r\n" in report, report
    return report


def boot(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=25)
    report = command(guest, 'for p in /sys/class/input/event*; do echo "$p:$(cat $p/device/name)"; done')
    devices = {}
    for path, kind in re.findall(rb"(/sys/class/input/event\d+):Skopjemu (keyboard|pointer)\r\n", report):
        devices[kind.decode()] = "/dev/input/" + path.decode().rsplit("/", 1)[1]
    assert devices.keys() == {"keyboard", "pointer"}, report
    return devices


def arm(guest, path, count):
    # Open evdev synchronously in the shell before announcing readiness. Starting
    # dd in the background alone races its open() against host input injection.
    command(guest, f"exec 3<{path}; /bin/busybox dd bs={EVENT_BYTES} count={count} of=/tmp/events <&3 2>/tmp/dd.err & reader=$!")


def collect(guest):
    report = command(guest, "wait $reader; exec 3<&-; echo INPUT_DATA_BEGIN; /bin/busybox od -An -v -tx1 /tmp/events; echo INPUT_DATA_END")
    match = re.search(rb"\r\nINPUT_DATA_BEGIN\r\n(.*?)\r\nINPUT_DATA_END\r\n", report, re.S)
    assert match, report
    raw = bytes.fromhex(match[1].decode())
    assert len(raw) % EVENT_BYTES == 0, raw
    return [(family, code, value) for _, _, family, code, value in struct.iter_unpack("<QQHHi", raw)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "kernel", "initrd"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--pointer", choices=("absolute", "relative"), default="absolute")
    args = parser.parse_args()
    guest = InputGuest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                        "--initrd", str(args.initrd.resolve()), "--display", "headless", "--pointer", args.pointer, "--timeout-ms", "90000"])
    try:
        devices = boot(guest)
        arm(guest, devices["keyboard"], 4)
        guest.press(KEY_A)
        assert collect(guest) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        arm(guest, devices["pointer"], 10)
        if args.pointer == "relative":
            guest.operation(RELATIVE, -1234, 23456)
        else:
            guest.operation(ABSOLUTE, 1234, 23456)
        guest.operation(BUTTON, 0, 1)
        guest.operation(BUTTON, 0, 0)
        guest.operation(SCROLL, -2, 3)
        motion = [(2, 0, -1234), (2, 1, 23456)] if args.pointer == "relative" else [(3, 0, 1234), (3, 1, 23456)]
        assert collect(guest) == motion + [(0, 0, 0),
                                  (1, 0x110, 1), (0, 0, 0), (1, 0x110, 0), (0, 0, 0),
                                  (2, 6, -2), (2, 8, 3), (0, 0, 0)]
        if args.pointer == "relative":
            # Hold a pointer button across pause. Old-generation motion and
            # input while paused must not reach evdev after resuming.
            arm(guest, devices["pointer"], 6)
            guest.operation(BUTTON, 0, 1)
            command(guest, f"while [ $(/bin/busybox stat -c%s /tmp/events) -lt {PRESS_REPORT_BYTES} ]; do sleep .01; done")
            guest.operation(SAVE_TOKEN)
            guest.expect(b"INPUT_TOKEN_SAVED", diagnostic=True)
            guest.operation(PAUSE, 1)
            guest.expect(b"INPUT_PAUSED", diagnostic=True)
            start = len(guest.stderr)
            guest.operation(RELATIVE, 99, 99)
            guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=start)
            guest.operation(PAUSE, 0)
            guest.expect(b"INPUT_RUNNING", diagnostic=True)
            start = len(guest.stderr)
            guest.operation(STALE_RELATIVE, 99, 99)
            guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=start)
            guest.operation(RELATIVE, 0, -7)
            assert collect(guest) == [(1, 0x110, 1), (0, 0, 0), (1, 0x110, 0), (0, 0, 0),
                                      (2, 1, -7), (0, 0, 0)]
        arm(guest, devices["keyboard"], 4)
        guest.operation(KEY, KEY_A, 1)
        command(guest, f"while [ $(/bin/busybox stat -c%s /tmp/events) -lt {PRESS_REPORT_BYTES} ]; do sleep .01; done")
        guest.operation(RELEASE)  # focus loss releases actual delivered held state
        assert collect(guest) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        arm(guest, devices["keyboard"], 4)
        guest.operation(KEY, KEY_A, 1)
        command(guest, f"while [ $(/bin/busybox stat -c%s /tmp/events) -lt {PRESS_REPORT_BYTES} ]; do sleep .01; done")
        guest.operation(SAVE_TOKEN)
        guest.expect(b"INPUT_TOKEN_SAVED", diagnostic=True)
        guest.operation(PAUSE, 1)
        guest.expect(b"INPUT_PAUSED", diagnostic=True)
        start = len(guest.stderr)
        guest.operation(KEY, KEY_B, 1)
        guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=start)
        guest.operation(PAUSE, 0)
        guest.expect(b"INPUT_RUNNING", diagnostic=True)
        start = len(guest.stderr)
        guest.operation(STALE_KEY, KEY_A, 1)
        guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=start)
        assert collect(guest) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        arm(guest, devices["keyboard"], 4)
        guest.press(KEY_B)
        assert collect(guest) == [(1, 48, 1), (0, 0, 0), (1, 48, 0), (0, 0, 0)]
        arm(guest, devices["keyboard"], 4)
        guest.operation(KEY, KEY_A, 1)
        repeated = collect(guest)
        assert repeated[:3] == [(1, 30, 1), (0, 0, 0), (1, 30, 2)], repeated
        # SYN_REPORT.value has no defined meaning; Linux uses one here.
        assert repeated[3][:2] == (0, 0), repeated
        guest.operation(KEY, KEY_A, 0)
        # LED requests travel through statusq. Linux must retain an operational
        # device afterward; no host LED is changed.
        command(guest, "for p in /sys/class/leds/*::capslock/brightness; do echo 1 >$p; echo 0 >$p; done")
        report = command(guest, "cat /proc/interrupts")
        for intid in (52, 53):
            assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+" + str(intid).encode() + rb"\s+Level\s+virtio", report), report
        for reset in (lambda: guest.operation(RESET), lambda: guest.send(b"reboot -f\n")):
            token_start = len(guest.stderr)
            guest.operation(SAVE_TOKEN)
            guest.expect(b"INPUT_TOKEN_SAVED", diagnostic=True, start=token_start)
            start = len(guest.stdout)
            reset()
            devices = boot(guest, start)
            stale_start = len(guest.stderr)
            guest.operation(STALE_KEY, KEY_A, 1)
            guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=stale_start)
            arm(guest, devices["keyboard"], 4)
            guest.press(KEY_B)
            assert collect(guest) == [(1, 48, 1), (0, 0, 0), (1, 48, 0), (0, 0, 0)]
            if args.pointer == "relative":
                start = len(guest.stderr)
                guest.operation(STALE_RELATIVE, 99, 99)
                guest.expect(b"INPUT_INACTIVE", diagnostic=True, start=start)
                arm(guest, devices["pointer"], 3)
                guest.operation(RELATIVE, -3, 4)
                assert collect(guest) == [(2, 0, -3), (2, 1, 4), (0, 0, 0)]
        guest.send(b"poweroff -f\n")
        guest.finish()
        print(f"Linux {args.pointer} input: evdev identity/records, signed wheel, focus/pause/stale-generation barriers, LEDs, INTID52/53, host/guest reset")
    finally:
        (ROOT / "build" / f"{args.binary.parent.name}-linux-input-{args.pointer}.log").write_bytes(guest.stdout)
        guest.close()


if __name__ == "__main__":
    main()
