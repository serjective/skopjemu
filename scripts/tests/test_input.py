#!/usr/bin/env python3
"""Session input driver and independent bare-metal input/display acceptance."""
import argparse
from pathlib import Path
import struct
import tempfile
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT
from test_gpu import read_ppm

SERIAL, KEY, ABSOLUTE, BUTTON, SCROLL, RELEASE = range(6)
PAUSE, RESET, STOP, SAVE_TOKEN, STALE_KEY = range(6, 11)
# Operations 11/12 are screenshot and preferred size; 13/14 add relative motion.
RELATIVE, STALE_RELATIVE = 13, 14
KEY_A, KEY_B, LEFT_SHIFT, RIGHT_SHIFT, CAPS_LOCK, ENTER = range(6)


class InputGuest(Guest):
    def operation(self, operation, a=0, b=0):
        super().send(struct.pack("<4I", operation, a & 0xffffffff, b & 0xffffffff, 0))

    def send(self, data):
        # Serial stays byte-transparent at the session boundary; only this
        # dedicated harness wraps bytes to share a deterministic control pipe.
        super().send(b"".join(struct.pack("<4I", SERIAL, byte, 0, 0) for byte in data))

    def press(self, key):
        self.operation(KEY, key, 1)
        self.operation(KEY, key, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    for backend in ("interp", "jit", "hvf"):
        with tempfile.TemporaryDirectory(prefix="input-guest-", dir=ROOT / "build") as temporary:
            picture = Path(temporary) / "input.ppm"
            guest = InputGuest([str(args.binary.resolve()), "--backend", backend, "--display", "headless",
                                "--image", str(ROOT / "build/guests/virtio_input.elf"),
                                "--screenshot", str(picture), "--timeout-ms", "20000"])
            try:
                guest.expect(b"GI")
                guest.press(KEY_A)
                guest.expect(b"K")  # independent guest decoded KEY_A press and painted
                guest.operation(ABSOLUTE, 16384, 16384)
                guest.operation(BUTTON, 0, 1)
                guest.operation(BUTTON, 0, 0)
                guest.expect(b"P")
                guest.operation(SCROLL, -1, 2)
                guest.expect(b"W")
                for reset in (lambda: guest.operation(RESET), lambda: guest.send(b"b")):
                    start = len(guest.stdout)
                    reset()
                    guest.expect(b"GI", start=start)
                    guest.press(KEY_A)
                    guest.expect(b"K", start=start)
                guest.send(b"q")
                guest.finish()
                width, height, pixels = read_ppm(picture)
                assert (width, height) == (320, 240)
                assert pixels[:3] == bytes((255, 0, 255)), pixels[:3]  # A painted magenta
                assert b"F" not in guest.stdout and b"INPUT_" not in guest.stderr.replace(b"INPUT_RESET", b""), guest.stderr
                print(f"{backend}: keyboard/pointer/wheel reports, pixels, host and guest reset")
            finally:
                guest.close()


if __name__ == "__main__":
    main()
