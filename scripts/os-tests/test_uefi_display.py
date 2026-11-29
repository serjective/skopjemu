#!/usr/bin/env python3
"""Real UEFI GOP scanout and USB keyboard through portable session boundaries."""
import argparse
from pathlib import Path
import shutil
import tempfile
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import ROOT
from test_uefi import SHELL, ANSI
from test_input import InputGuest, KEY_A, KEY_B, ENTER, PAUSE, RESET, STOP
from test_gpu import read_ppm


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--expected-resolution', metavar='WIDTHxHEIGHT',
                        help='require this GOP mode after boot and reset; omit for older firmware')
    args = parser.parse_args()
    expected = None
    if args.expected_resolution:
        try:
            width, height = map(int, args.expected_resolution.split('x'))
            # Independent expected profile bound, not imported from production.
            if not (0 < width <= 3072 and 0 < height <= 3072):
                raise ValueError()
            expected = (width, height)
        except ValueError:
            parser.error('--expected-resolution must be WIDTHxHEIGHT within the 3072-pixel scanout limit')
    with tempfile.TemporaryDirectory(prefix='uefi-display-', dir=ROOT / 'build') as directory:
        temporary = Path(directory)
        variables = temporary / 'vars.fd'
        picture = temporary / 'firmware.ppm'
        shutil.copyfile(args.variables_template, variables)
        guest = InputGuest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--usb',
                            '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables),
                            '--display', 'headless', '--gpu', 'ramfb', '--screenshot', str(picture),
                            '--ram-mib', '512', '--timeout-ms', '120000'])
        try:
            for epoch in range(2):
                start = len(guest.stdout)
                if epoch:
                    guest.operation(RESET)
                guest.expect(SHELL, start=start, timeout=50)
                assert b'Ramfb: SetMode' in guest.stdout[start:]
                if expected:
                    mode = f'({expected[0]}x{expected[1]})'.encode()
                    assert any(b'Ramfb: SetMode' in line and mode in line
                               for line in guest.stdout[start:].splitlines()), 'requested GOP mode not selected'
                assert b'VirtioGpuDriverBindingStart: produced GOP' not in guest.stdout[start:]
                # USB key reports, not serial bytes: UEFI must echo and execute
                # an intentionally absent command. This also checks key release.
                start = len(guest.stdout)
                guest.press(KEY_A)
                guest.press(KEY_B)
                guest.press(ENTER)
                guest.expect(b"is not recognized", start=start, timeout=15)
                guest.expect(SHELL, start=start)
                assert b"'ab' is not recognized" in ANSI.sub(b'', bytes(guest.stdout[start:]))
                guest.operation(PAUSE, 1)
                guest.expect(b'INPUT_PAUSED', diagnostic=True)
                if epoch == 0:
                    guest.operation(PAUSE, 0)
                    guest.expect(b'INPUT_RUNNING', diagnostic=True)
            guest.operation(STOP)
            guest.finish()
            width, height, pixels = read_ppm(picture)
            if expected:
                assert (width, height) == expected, (width, height)
            else:
                # Accept retained pre-desktop ROMs as well as the builder's new
                # default. Use --expected-resolution when validating a new ROM.
                assert (width, height) in ((640, 480), (800, 600), (1024, 768),
                                          (1280, 720), (1280, 800), (1600, 900),
                                          (1920, 1080), (2560, 1440), (2880, 1800)), (width, height)
            nonblack = sum(pixel != b'\0\0\0' for pixel in (pixels[i:i + 3] for i in range(0, len(pixels), 3)))
            assert nonblack > 1000, 'firmware console did not produce visible pixels'
            # Retain reviewable evidence outside the temporary variables image.
            shutil.copyfile(picture, ROOT / 'build' / f'{args.binary.parent.name}-uefi-ramfb.ppm')
            print(f'UEFI USB keyboard and GOP {width}x{height}: reset, pause, owned screenshot; {nonblack} visible pixels')
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-uefi-display.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()


if __name__ == '__main__':
    main()
