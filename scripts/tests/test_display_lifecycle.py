#!/usr/bin/env python3
"""Exercise the paced production frontend with real TTY controls and shutdown.

The idle guest still pumps AppKit and samples its empty display mailbox. Native
pixel/input tests and the Linux desktop suite cover active display contents.
"""
import argparse
import os
import pty
import select
import signal
import subprocess
import termios
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTROL_TIMEOUT_SECONDS = 5


def check_controls(binary, backend, shutdown):
    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    process = None
    observed = bytearray()
    try:
        process = subprocess.Popen(
            [str(binary), "--backend", backend, "--image", str(ROOT / "build/guests/spin.elf"),
             "--display", "cocoa"], stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def wait_message(message):
            deadline = time.monotonic() + CONTROL_TIMEOUT_SECONDS
            while message not in observed:
                assert time.monotonic() < deadline, (message, observed)
                ready, _, _ = select.select([process.stderr], [], [], 0.1)
                if ready:
                    data = os.read(process.stderr.fileno(), 4096)
                    assert data, (message, observed, process.poll())
                    observed.extend(data)

        wait_message(b"Skopjemu:") # window, raw terminal and signal subscription are ready
        assert termios.tcgetattr(slave) != before
        # Ctrl-A is a TTY-only host escape, not a guest byte in these requests.
        for action, response in ((b"\x01p", b"Paused"), (b"\x01p", b"Running"),
                                 (b"\x01r", b"Reset requested")):
            os.write(master, action)
            wait_message(response)
        if shutdown == "signal":
            process.send_signal(signal.SIGTERM)
        else:
            os.write(master, b"\x01x")
        output, diagnostics = process.communicate(timeout=CONTROL_TIMEOUT_SECONDS)
        assert process.returncode == 0 and not output, (output, diagnostics, observed)
        after = termios.tcgetattr(slave)
        # Darwin may set PENDIN while queued input returns to canonical mode.
        before[3] &= ~termios.PENDIN
        after[3] &= ~termios.PENDIN
        assert before == after, "raw terminal settings were not restored"
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        os.close(slave)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve()
    for backend in ("interp", "jit", "hvf"):
        for shutdown in ("escape", "signal"):
            check_controls(binary, backend, shutdown)
        # A closed serial input must still permit deadline/timeout progress.
        result = subprocess.run(
            [str(binary), "--backend", backend, "--image", str(ROOT / "build/guests/spin.elf"),
             "--display", "cocoa", "--timeout-ms", "100"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=CONTROL_TIMEOUT_SECONDS)
        assert result.returncode == 124 and not result.stdout, result
        assert b"guest execution timed out" in result.stderr, result
        print(f"{backend}: graphical pause/resume/reset, quit, SIGTERM, TTY restore, EOF timeout PASS")


if __name__ == "__main__":
    main()
