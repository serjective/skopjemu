#!/usr/bin/env python3
"""Independent PL031 guest: WFI alarms, wraparound, pause and both reset paths."""
import argparse
from pathlib import Path
import struct
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT

IO_TIMEOUT_SECONDS = 6  # The wrap test waits for three real seconds on HVF.
PAUSE_SECONDS = 2.2  # Longer than two RTC ticks, so a running RTC would be visible.
FIXTURE_EPOCH_SECONDS = 100  # Independently chosen by tests/guests/rtc.S.
SESSION_TIMEOUT_MS = 25000  # Bound a guest stuck waiting for a missing alarm IRQ.


def read_time(guest):
    start = len(guest.stdout)
    guest.send(b"r")
    deadline = time.monotonic() + IO_TIMEOUT_SECONDS
    while len(guest.stdout) < start + 4:
        guest.pump()
        assert time.monotonic() < deadline, (guest.stdout, guest.stderr)
    return struct.unpack("<I", guest.stdout[start:start + 4])[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    for backend in ("interp", "jit", "hvf"):
        guest = Guest([str(args.binary.resolve()), "--backend", backend, "--image",
                       str(ROOT / "build/guests/rtc.elf"), "--timeout-ms", str(SESSION_TIMEOUT_MS)], tty=True)
        try:
            guest.expect(b"R")
            assert FIXTURE_EPOCH_SECONDS <= read_time(guest) <= FIXTURE_EPOCH_SECONDS + 1
            for command in (b"a", b"w"):
                start = len(guest.stdout)
                guest.send(command)
                guest.expect(b"A", start=start, timeout=IO_TIMEOUT_SECONDS)
                assert guest.stdout[start:] == b"A", guest.stdout
            before = read_time(guest)
            diagnostic = len(guest.stderr)
            guest.send(b"\x01p")
            guest.expect(b"Paused", start=diagnostic, diagnostic=True)
            deadline = time.monotonic() + PAUSE_SECONDS
            while time.monotonic() < deadline:
                guest.pump(0.02)
            guest.send(b"\x01p")
            guest.expect(b"Running", start=diagnostic, diagnostic=True)
            after = read_time(guest)
            assert 0 <= after - before <= 1, (backend, before, after)
            for reset in (b"b", b"\x01r"):
                start = len(guest.stdout)
                guest.send(reset)
                guest.expect(b"R", start=start)
                assert FIXTURE_EPOCH_SECONDS <= read_time(guest) <= FIXTURE_EPOCH_SECONDS + 1
            guest.send(b"q")
            guest.finish()
            print(f"{backend} RTC: alarm IRQ/clear, WFI, wrap, pause, PSCI/host reset")
        finally:
            (ROOT / "build" / f"{args.binary.parent.name}-{backend}-rtc.log").write_bytes(guest.stdout)
            guest.close()


if __name__ == "__main__":
    main()
