#!/usr/bin/env python3
"""Compare real UEFI splash pixels with the builder's BMP, then boot the shell."""
import argparse
import base64
import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import time

import script_paths  # noqa: F401 -- shared monitor and PPM reader
from monitor import Client
from test_gpu import read_ppm

# Real firmware/device initialization may be slow on a loaded host. These are
# host-time bounds, not changes to the firmware's boot menu or guest clock.
BOOT_SECONDS = 30
# Allow display initialization, shell startup and guest shutdown their own budget.
SESSION_MILLISECONDS = 3 * BOOT_SECONDS * 1000
MONITOR_POLL_SECONDS = 0.05
RGB_BYTES_PER_PIXEL = 3


def bitmap_rgb(path):
    data = path.read_bytes()
    assert data[:2] == b'BM', 'expected a BMP reference'
    offset = struct.unpack_from('<I', data, 10)[0]
    header_size, width, height, planes, bits, compression = struct.unpack_from('<IiiHHI', data, 14)
    assert (header_size, planes, bits, compression) == (40, 1, 24, 0)
    assert 0 < width <= 3072 and 0 < height <= 3072
    row_bytes = width * RGB_BYTES_PER_PIXEL
    stride = (row_bytes + 3) // 4 * 4  # BMP rows end on DWORD boundaries.
    assert len(data) == offset + stride * height
    rgb = bytearray()
    for row in range(height - 1, -1, -1):
        bgr = data[offset + row * stride:offset + row * stride + row_bytes]
        for pixel in range(0, row_bytes, RGB_BYTES_PER_PIXEL):
            rgb.extend(bgr[pixel:pixel + RGB_BYTES_PER_PIXEL][::-1])
    assert any(rgb), 'an all-black reference cannot verify logo publication'
    return width, height, bytes(rgb)


def until(predicate):
    deadline = time.monotonic() + BOOT_SECONDS
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('firmware display startup timed out')
        time.sleep(MONITOR_POLL_SECONDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'bitmap', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--expected-resolution', required=True, metavar='WIDTHxHEIGHT')
    args = parser.parse_args()
    screen_width, screen_height = map(int, args.expected_resolution.split('x'))
    logo_width, logo_height, logo_rgb = bitmap_rgb(args.bitmap)
    assert logo_width <= screen_width and logo_height <= screen_height
    # Independent expectation: the entire logo is centred, unscaled and intact.
    left = (screen_width - logo_width) // 2
    top = (screen_height - logo_height) // 2
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    variables = output / 'vars.fd'
    shutil.copyfile(args.variables_template, variables)
    monitor = output / 'monitor'
    with (output / 'serial.log').open('wb') as serial, (output / 'stderr.log').open('wb') as stderr:
        guest = subprocess.Popen([str(args.binary.resolve()), '--backend', 'hvf',
            '--machine', 'virt-aarch64-v2', '--ram-mib', '512', '--firmware', str(args.firmware.resolve()),
            '--uefi-vars', str(variables), '--display', 'headless', '--gpu', 'ramfb',
            '--monitor-dir', str(monitor), '--timeout-ms', str(SESSION_MILLISECONDS)],
            stdin=subprocess.DEVNULL, stdout=serial, stderr=stderr)
        try:
            until(lambda: (monitor / 'control.sock').exists() or guest.poll() is not None)
            assert guest.poll() is None, f'firmware process failed; inspect {output}'
            with Client(monitor) as client:
                # Ramfb first publishes its reset mode, then GraphicsConsoleDxe
                # selects the configured GOP mode before drawing the boot logo.
                def preferred_mode():
                    info = client.request({'command': 'screen.info'})
                    return info['active'] and (info['width'], info['height']) == (screen_width, screen_height)
                until(preferred_mode)
                info = client.request({'command': 'screen.info'})
                assert (info['width'], info['height']) == (screen_width, screen_height), info
                digest = hashlib.sha256(logo_rgb).hexdigest()
                result = client.request({'command': 'screen.wait', 'condition': 'digest', 'digest': digest,
                    'left': left, 'top': top, 'width': logo_width, 'height': logo_height,
                    'timeout_ms': BOOT_SECONDS * 1000})
                assert result['digest'] == digest, result
                picture = output / 'splash.ppm'
                client.request({'command': 'screen.capture', 'path': str(picture), 'cursor': False})
                width, height, rgb = read_ppm(picture)
                assert (width, height) == (screen_width, screen_height)
                crop = b''.join(rgb[((top + row) * width + left) * RGB_BYTES_PER_PIXEL:
                                   ((top + row) * width + left + logo_width) * RGB_BYTES_PER_PIXEL]
                                for row in range(logo_height))
                assert crop == logo_rgb, 'captured firmware splash differs from reference'
                client.request({'command': 'serial.wait', 'pattern_base64': base64.b64encode(b'Shell>').decode(),
                                'offset': 0, 'timeout_ms': BOOT_SECONDS * 1000})
                client.request({'command': 'serial.write',
                                'data_base64': base64.b64encode(b'reset -s\r').decode()})
                assert guest.wait(timeout=BOOT_SECONDS) == 0
        finally:
            if guest.poll() is None:
                guest.terminate()
                try:
                    guest.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    guest.kill()
                    guest.wait()
    print(f'UEFI logo: exact centred {logo_width}x{logo_height} pixels at '
          f'{screen_width}x{screen_height}; shell and shutdown passed; {output / "splash.ppm"}')


if __name__ == '__main__':
    main()
