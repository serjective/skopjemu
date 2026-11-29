#!/usr/bin/env python3
"""Boot a supplied Linux Image/initramfs and exercise the real serial shell."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import subprocess
import termios
import time

ROOT = Path(__file__).resolve().parents[2]
PROMPT = b"skopjemu-linux# "


class Guest:
    def __init__(self, command, tty=False, environment=None):
        self.master = self.slave = None
        if tty:
            self.master, self.slave = pty.openpty()
            self.before = termios.tcgetattr(self.slave)
        self.process = subprocess.Popen(command, stdin=self.slave if tty else subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.streams = [self.process.stdout, self.process.stderr]

    def pump(self, timeout=0.1):
        ready, _, _ = select.select(self.streams, [], [], timeout)
        for stream in ready:
            data = os.read(stream.fileno(), 65536)
            if not data:
                self.streams.remove(stream)
            elif stream is self.process.stdout:
                self.stdout.extend(data)
            else:
                self.stderr.extend(data)

    def expect(self, marker, *, start=0, diagnostic=False, timeout=10):
        deadline = time.monotonic() + timeout
        source = self.stderr if diagnostic else self.stdout
        while marker not in source[start:]:
            self.pump()
            if time.monotonic() >= deadline or (self.process.poll() is not None and not self.streams):
                raise AssertionError((marker, self.process.poll(), bytes(self.stdout[-2500:]), bytes(self.stderr)))

    def send(self, data):
        if self.master is not None:
            os.write(self.master, data)
        else:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def finish(self):
        deadline = time.monotonic() + 10
        while self.process.poll() is None or self.streams:
            self.pump()
            if time.monotonic() > deadline:
                raise AssertionError("guest did not shut down")
        assert self.process.returncode == 0, (self.process.returncode, self.stderr)
        assert b"Kernel panic" not in self.stdout and b"Internal error:" not in self.stdout

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.master is not None:
            os.close(self.master)
            os.close(self.slave)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--initrd", type=Path, required=True)
    args = parser.parse_args()
    command = [str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
               "--initrd", str(args.initrd.resolve()), "--timeout-ms", "30000"]
    results = []
    guest = Guest(command)
    try:
        guest.expect(PROMPT)
        # A single newline remains below PL011's FIFO threshold. It must be
        # delivered by its receive-timeout interrupt, with no extra input.
        start = len(guest.stdout)
        guest.send(b"\n")
        guest.expect(PROMPT, start=start, timeout=3)
        start = len(guest.stdout)
        guest.send(b"echo SERIAL_OK; uname -m; sleep 1; echo TIMER_OK; cat /proc/interrupts\n")
        guest.expect(b"\r\nSERIAL_OK\r\n", start=start)
        guest.expect(b"\r\naarch64\r\n", start=start)
        guest.expect(b"\r\nTIMER_OK\r\n", start=start)
        guest.expect(PROMPT, start=start)
        report = bytes(guest.stdout[start:])
        assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+27\s+Level\s+arch_timer", report), report
        assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+33\s+Level\s+uart-pl011", report), report
        guest.send(b"poweroff -f\n")
        guest.finish()
        assert b"reboot: Power down" in guest.stdout and not guest.stderr
        results.append("shell, single-byte RX, commands, timer/UART IRQs, PSCI poweroff")
    finally:
        (ROOT / "build" / f"{args.binary.parent.name}-linux-shell.log").write_bytes(guest.stdout)
        guest.close()

    guest = Guest(command, tty=True)
    try:
        guest.expect(PROMPT)
        guest.send(b"\x01p")
        guest.expect(b"Paused", diagnostic=True)
        guest.send(b"\x01p")
        guest.expect(b"Running", diagnostic=True)
        start = len(guest.stdout)
        guest.send(b"\x01r")
        guest.expect(b"Reset requested", diagnostic=True)
        guest.expect(b"SKOPJEMU_LINUX_READY", start=start)
        guest.expect(PROMPT, start=start)
        start = len(guest.stdout)
        guest.send(b"reboot -f\n")
        guest.expect(b"reboot: Restarting system", start=start)
        guest.expect(b"SKOPJEMU_LINUX_READY", start=start)
        guest.expect(PROMPT, start=start)
        start = len(guest.stdout)
        guest.send(b"echo RESET_OK\n")
        guest.expect(b"\r\nRESET_OK\r\n", start=start)
        guest.send(b"\x01x")
        guest.finish()
        after = termios.tcgetattr(guest.slave)
        after[3] &= ~termios.PENDIN
        guest.before[3] &= ~termios.PENDIN
        assert after == guest.before, "terminal settings not restored"
        assert b"truncated" not in guest.stderr and b"failed" not in guest.stderr
        results.append("TTY pause/resume, host reset, PSCI reset, fresh input, quit/restore")
    finally:
        (ROOT / "build" / f"{args.binary.parent.name}-linux-lifecycle.log").write_bytes(guest.stdout)
        guest.close()

    evidence = {"passed": results, "kernel_sha256": hashlib.sha256(args.kernel.read_bytes()).hexdigest(),
                "initrd_sha256": hashlib.sha256(args.initrd.read_bytes()).hexdigest()}
    (ROOT / "build" / f"{args.binary.parent.name}-linux.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence), flush=True)


if __name__ == "__main__":
    main()
