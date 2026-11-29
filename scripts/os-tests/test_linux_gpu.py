#!/usr/bin/env python3
"""Linux virtio-gpu/fbcon, IRQ, framebuffer DMA, pause and reset acceptance."""
import argparse
from pathlib import Path
import re
import tempfile
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, PROMPT, ROOT
from test_gpu import read_ppm

WIDTH, HEIGHT = 1024, 768  # Device's independently expected preferred mode.
PIXEL_BYTES = 4
FRAME_BYTES = WIDTH * HEIGHT * PIXEL_BYTES
BOOT_TIMEOUT_SECONDS = 25
SESSION_TIMEOUT_MS = 90000


def command(guest, text):
    start = len(guest.stdout)
    guest.send(text.encode() + b"; echo GPU_STATUS_$?; echo GPU_COMMAND_DONE\n")
    guest.expect(b"\r\nGPU_COMMAND_DONE\r\n", start=start, timeout=15)
    guest.expect(PROMPT, start=start)
    report = bytes(guest.stdout[start:])
    assert b"\r\nGPU_STATUS_0\r\n" in report, report
    return report


def check_boot(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=BOOT_TIMEOUT_SECONDS)
    report = command(guest, "cat /sys/class/graphics/fb0/name; cat /sys/class/graphics/fb0/virtual_size; cat /sys/class/graphics/fb0/bits_per_pixel")
    assert b"virtio_gpudrmfb\r\n1024,768\r\n32\r\n" in report, report
    report = command(guest, "cat /proc/interrupts")
    match = re.search(rb"\d+:\s+(\d+)\s+GICv3\s+51\s+Level\s+virtio", report)
    assert match and int(match[1]) > 0, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "kernel", "initrd"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="linux-gpu-", dir=ROOT / "build") as temporary:
        image = Path(temporary) / "linux.ppm"
        guest = Guest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                       "--initrd", str(args.initrd.resolve()), "--display", "headless", "--screenshot", str(image),
                       "--append", "console=tty0 console=ttyAMA0 earlycon=pl011,0x09000000 rdinit=/init",
                       "--timeout-ms", str(SESSION_TIMEOUT_MS)], tty=True)
        try:
            check_boot(guest)
            assert b"fb0: virtio_gpudrmfb frame buffer device" in guest.stdout
            # Pause remains a terminal control with a GPU attached.
            start = len(guest.stderr)
            guest.send(b"\x01p")
            guest.expect(b"Paused", diagnostic=True, start=start)
            guest.pump(0.2)
            guest.send(b"\x01p")
            guest.expect(b"Running", diagnostic=True, start=start)
            for reset in (b"reboot -f\n", b"\x01r"):
                start = len(guest.stdout)
                guest.send(reset)
                check_boot(guest, start)
            # fbcon is active, then direct fbdev writes exercise the Linux DRM
            # driver's damage/transfer/flush path. Four corners detect channel
            # swaps, stride errors, truncation and vertical inversion.
            command(guest, "printf '\\033[?25l' > /dev/tty0; echo 0 > /sys/class/graphics/fbcon/cursor_blink")
            command(guest, f"/bin/busybox dd if=/dev/zero of=/dev/fb0 bs=4096 count={FRAME_BYTES // 4096} 2>/dev/null")
            corners = [(0, 0, (255, 0, 0)), (WIDTH - 1, 0, (0, 255, 0)),
                       (0, HEIGHT - 1, (0, 0, 255)), (WIDTH - 1, HEIGHT - 1, (255, 255, 255))]
            for x, y, (red, green, blue) in corners:
                encoded = "".join(f"\\{byte:03o}" for byte in (blue, green, red, 0))
                offset = (y * WIDTH + x) * PIXEL_BYTES
                command(guest, f"printf '{encoded}' | /bin/busybox dd of=/dev/fb0 bs=1 seek={offset} conv=notrunc 2>/dev/null")
            command(guest, "sleep 1")  # fbdev deferred I/O must reach TRANSFER/FLUSH
            guest.send(b"\x01x")
            guest.finish()
            width, height, pixels = read_ppm(image)
            assert (width, height) == (WIDTH, HEIGHT)
            for x, y, color in corners:
                offset = (y * WIDTH + x) * 3
                assert pixels[offset:offset + 3] == bytes(color), (x, y, pixels[offset:offset + 3])
            assert b"failed" not in guest.stderr, guest.stderr
            print("Linux GPU: DRM/fbcon, 1024x768 BGRX, INTID51, exact corner pixels, pause and guest/host reset")
        finally:
            (ROOT / "build" / f"{args.binary.parent.name}-linux-gpu.log").write_bytes(guest.stdout)
            guest.close()


if __name__ == "__main__":
    main()
