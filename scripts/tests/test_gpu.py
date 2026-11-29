#!/usr/bin/env python3
"""Independent GPU guest on all backends; inspect exact presented RGB pixels."""
import argparse
from pathlib import Path
import tempfile
import subprocess
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT

WIDTH, HEIGHT = 320, 240  # Independent assembly fixture extent.
SESSION_TIMEOUT_MS = 30000


def read_ppm(path):
    magic, extent, maximum, pixels = path.read_bytes().split(b"\n", 3)
    assert magic == b"P6" and maximum == b"255"
    width, height = map(int, extent.split())
    assert len(pixels) == width * height * 3
    return width, height, pixels


def expected_pattern(updated=False):
    red, green, blue, white = (bytes(color) for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)))
    upper = red * (WIDTH // 2) + green * (WIDTH // 2)
    lower = blue * (WIDTH // 2) + white * (WIDTH // 2)
    pixels = upper * (HEIGHT // 2) + lower * (HEIGHT // 2)
    return b"\xff\x00\xff" + pixels[3:] if updated else pixels


def exercise(binary, backend, scenario, path):
    guest = Guest([str(binary), "--backend", backend, "--image", str(ROOT / "build/guests/virtio_gpu.elf"),
                   "--display", "headless", "--screenshot", str(path), "--timeout-ms", str(SESSION_TIMEOUT_MS)], tty=True)
    try:
        guest.expect(b"G", timeout=20)
        if scenario == "updated":
            guest.send(b"u")
            guest.expect(b"U")
        if scenario == "lifecycle":
            start = len(guest.stderr)
            guest.send(b"\x01p")
            guest.expect(b"Paused", diagnostic=True, start=start)
            guest.send(b"u")
            guest.pump(0.2)
            assert b"U" not in guest.stdout, "GPU updated while paused"
            guest.send(b"\x01p")
            guest.expect(b"U")
            for reset in (b"d", b"b", b"\x01r"):  # device, PSCI and host reset
                start = len(guest.stdout)
                guest.send(reset)
                guest.expect(b"G", start=start, timeout=20)
        guest.send(b"q")
        guest.finish()
        assert b"F" not in guest.stdout and b"failed" not in guest.stderr, (guest.stdout, guest.stderr)
        width, height, pixels = read_ppm(path)
        assert (width, height) == (WIDTH, HEIGHT)
        assert pixels == expected_pattern(scenario == "updated"), (backend, scenario)
    finally:
        guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    for invalid in (("--display", "invalid"), ("--display", "headless", "--display", "cocoa"),
                    ("--screenshot", "unused.ppm"), ("--display", "headless", "--screenshot", "")):
        result = subprocess.run([str(args.binary.resolve()), "--image", str(ROOT / "build/guests/virtio_gpu.elf"), *invalid],
                                capture_output=True, timeout=5)
        assert result.returncode == 2 and result.stderr, (invalid, result)
    with tempfile.TemporaryDirectory(prefix="gpu-", dir=ROOT / "build") as temporary:
        for backend in ("interp", "jit", "hvf"):
            for scenario in ("baseline", "updated", "lifecycle"):
                exercise(args.binary.resolve(), backend, scenario, Path(temporary) / f"{backend}-{scenario}.ppm")
                print(f"GPU {backend}: {scenario} pixels, fences and used-ring interrupts passed")


if __name__ == "__main__":
    main()
