#!/usr/bin/env python3
"""Check the production PowerMac Cocoa loop with synthetic VGA/SCC firmware.

Requires an available macOS desktop. The shared display_adapter test checks
native pixel geometry and input; this checks the PPC launch/session lifecycle.
It does not inject native keyboard/mouse events or boot an operating system.
"""
import argparse
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import tempfile
import termios
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_powerpc_cli import HOST_TIMEOUT, SPIN, echo, read_exact
from test_powerpc_display import STOP, fixture, load
from test_powerpc_firmware_probe import rom
from build_powerpc_input_fixture import build as input_fixture
from check_powerpc_input_capture import ENDPOINT_FORMAT, parse_reports

# 500,000 functional ticks at 25 MHz allow a 20-ms interval after the fill,
# covering the 60-Hz VGA sampler before a ready marker or deliberate failure.
SCANOUT_WAIT_TICKS = 500_000
MAX_PREFLIGHT_REPORTS = 32  # Bound a broken fixture that keeps one endpoint busy but starves the other.


def paint() -> tuple[list[int], bytes]:
    # DISPI XRES aligns to eight pixels. This mode crosses both 128-pixel tile
    # axes and is different from the 800x600 advertised firmware preference.
    words, pixels = fixture(32, 264, 129, ports=False, little=False)
    words[-1:] = load(7, SCANOUT_WAIT_TICKS) + [0x7CE903A6, 0x42000000]  # mtctr; bdnz .
    return words, pixels


def controls(binary: Path, root: Path, firmware: Path, pixels: bytes,
             name: str, options: list[str], shutdown: str) -> None:
    master, slave = pty.openpty()
    original = termios.tcgetattr(slave)
    screenshot = root / f"{name}.ppm"
    child = None
    try:
        child = subprocess.Popen([str(binary), "--firmware", str(firmware), "--ram-mib", "128",
                                  "--display", "cocoa", "--screenshot", str(screenshot), *options],
                                 stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert read_exact(child.stdout, 1) == b"R"  # Guest finished filling VGA and programming SCC.
        assert termios.tcgetattr(slave) != original
        diagnostics = bytearray()

        def control(action: bytes, message: bytes) -> None:
            start = len(diagnostics)
            os.write(master, action)
            deadline = time.monotonic() + HOST_TIMEOUT
            while message not in diagnostics[start:]:
                remaining = deadline - time.monotonic()
                assert remaining > 0, (name, message, diagnostics)
                assert select.select([child.stderr], [], [], remaining)[0], (name, message)
                data = os.read(child.stderr.fileno(), 4096)
                assert data, (name, child.poll(), diagnostics)
                diagnostics.extend(data)

        control(b"\x01p", b"Paused")
        control(b"\x01p", b"Running")
        os.write(master, b"\x01a")
        assert read_exact(child.stdout, 1) == b"\x01", name
        control(b"\x01r", b"Reset requested")
        assert read_exact(child.stdout, 1) == b"R", "reset did not reconstruct the VGA/SCC epoch"
        os.write(master, b"Q")
        assert read_exact(child.stdout, 1) == b"Q", name
        if shutdown == "signal":
            child.send_signal(signal.SIGTERM)
        else:
            os.write(master, b"\x01x")
        output, final_diagnostics = child.communicate(timeout=HOST_TIMEOUT)
        assert child.returncode == 0 and not output, (name, output, diagnostics, final_diagnostics)
        assert screenshot.read_bytes() == pixels, "final guest frame changed across Cocoa reset/stop"
        restored = termios.tcgetattr(slave)
        # Darwin's transient PENDIN bookkeeping is not a changed terminal mode.
        original[3] &= ~termios.PENDIN
        restored[3] &= ~termios.PENDIN
        assert restored == original, "Cocoa shutdown left the terminal in raw mode"
    finally:
        if child and child.poll() is None:
            child.kill()
            child.communicate()
        os.close(master)
        os.close(slave)


def input_preflight(binary: Path, root: Path, pointer: str, idle_device: int | None) -> None:
    firmware_bytes, expected = input_fixture(pointer, idle_device)
    name = f"input-{pointer}-idle-{idle_device}"
    firmware = root / f"{name}.elf"
    firmware.write_bytes(firmware_bytes)
    screenshot = root / f"{name}.ppm"
    child = subprocess.Popen([str(binary), "--firmware", str(firmware), "--ram-mib", "128",
                              "--display", "headless", "--usb", "--pointer", pointer,
                              "--screenshot", str(screenshot)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    pointer_bytes = 7 if pointer == "absolute" else 5
    sizes = {b"K": 8, b"P": pointer_bytes}
    counts = {b"K": 0, b"P": 0}
    # Four reports from the one SET_IDLE endpoint prove progress after both
    # initial releases. The other endpoint must remain at exactly one report.
    required = {b"K": 4 if idle_device == 1 else 1, b"P": 4 if idle_device == 2 else 1}
    serial = bytearray()
    try:
        while any(counts[tag] < required[tag] for tag in sizes):
            tag = read_exact(child.stdout, 1)
            assert tag in sizes, (name, "unknown endpoint tag", tag)
            payload = read_exact(child.stdout, sizes[tag] + 1)
            assert payload == bytes(sizes[tag]) + b"R", (name, payload)
            serial.extend(tag + payload)
            counts[tag] += 1
            assert sum(counts.values()) <= MAX_PREFLIGHT_REPORTS, (name, "one endpoint starved", counts)
        child.send_signal(signal.SIGTERM)
        output, diagnostics = child.communicate(timeout=HOST_TIMEOUT)
        assert child.returncode == 0 and not diagnostics, (name, child.returncode, diagnostics)
        serial.extend(output)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    reports = parse_reports(bytes(serial), pointer_bytes, ENDPOINT_FORMAT)
    assert all(report == bytes(8) for report in reports.keyboard), name
    assert all(report == bytes(pointer_bytes) for report in reports.pointer), name
    if idle_device != 1:
        assert len(reports.keyboard) == 1, (name, "idle keyboard fabricated reports")
    if idle_device != 2:
        assert len(reports.pointer) == 1, (name, "idle pointer fabricated reports")
    assert screenshot.read_bytes() == expected, name


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    with tempfile.TemporaryDirectory(prefix="skopjemu-ppc-window-") as temporary:
        root = Path(temporary)
        words, pixels = paint()
        firmware = root / "interactive.elf"
        firmware.write_bytes(rom(words + echo(None)))
        for name, options, shutdown in (
            ("adb_native", [], "escape"),
            ("usb_absolute_native", ["--usb"], "signal"),
            ("usb_relative_fit", ["--usb", "--pointer", "relative", "--display-scaling", "fit"], "escape"),
        ):
            controls(binary, root, firmware, pixels, name, options, shutdown)
        for name, ending, status, timeout in (
            ("failure", STOP, 1, []),
            ("eof_timeout", SPIN, 124, ["--timeout-ms", "1500"]),
        ):
            firmware = root / f"{name}.elf"
            firmware.write_bytes(rom(words + [ending]))
            screenshot = root / f"{name}.ppm"
            result = subprocess.run([str(binary), "--firmware", str(firmware), "--ram-mib", "128",
                                     "--display", "cocoa", "--screenshot", str(screenshot), *timeout],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=HOST_TIMEOUT)
            assert result.returncode == status and not result.stdout, (name, result)
            assert screenshot.read_bytes() == pixels, (name, "last complete VGA frame was lost")
        for pointer in ("absolute", "relative"):
            for idle_device in (None, 1, 2):
                input_preflight(binary, root, pointer, idle_device)
    print("PowerMac Cocoa: five lifecycle cases and six input-fixture preflights passed")


if __name__ == "__main__":
    main()
