#!/usr/bin/env python3
"""Real Linux USB HID enumeration, reports, interrupt delivery and reset barriers."""
import argparse
from pathlib import Path
import re
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_input import InputGuest, KEY, KEY_A, KEY_B, ABSOLUTE, RELATIVE, RELEASE, PAUSE, RESET, SAVE_TOKEN, STALE_KEY
from test_linux import ROOT, PROMPT
from test_linux_input import command, arm, collect


def boot(guest, start=0, intx=False):
    guest.expect(PROMPT, start=start, timeout=30)
    report = command(guest, 'for i in $(/bin/busybox seq 1 100); do test -e /dev/input/event1 && break; sleep .05; done; '
                     'for p in /sys/class/input/event*; do echo "$p:$(cat $p/device/name)"; done')
    devices = {}
    for path, kind in re.findall(rb'(/sys/class/input/event\d+):Skopjemu USB (keyboard|pointer)\r\n', report):
        devices[kind.decode()] = '/dev/input/' + path.decode().rsplit('/', 1)[1]
    assert devices.keys() == {'keyboard', 'pointer'}, report
    report = command(guest, 'cat /proc/interrupts')
    if intx:
        assert re.search(rb'GICv3\s+38 Level\s+xhci-hcd:usb1', report), report  # slot7 INTA swizzles to SPI38
    else:
        assert b'ITS-PCI-MSIX-0000:00:07.0' in report and b'xhci_hcd' in report, report
    return devices


def keys(events):
    # HID adds MSC_SCAN events carrying USB usage-page/usage encodings. Validate
    # the portable evdev key and synchronization records independently of those
    # diagnostic scan records (virtio-input does not emit them).
    return [event for event in events if event[0] != 4]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--pointer', choices=('absolute', 'relative'), default='absolute')
    parser.add_argument('--intx', action='store_true', help='disable guest MSI to exercise the DT interrupt-map and INTx fallback')
    args = parser.parse_args()
    options = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--usb',
                        '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                        '--display', 'headless', '--pointer', args.pointer, '--timeout-ms', '90000']
    if args.intx:
        options += ['--append', 'console=ttyAMA0 rdinit=/init pci=nomsi']
    guest = InputGuest(options)
    try:
        devices = boot(guest, intx=args.intx)
        arm(guest, devices['keyboard'], 6)
        guest.press(KEY_A)
        assert keys(collect(guest)) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        if args.pointer == 'absolute':
            arm(guest, devices['pointer'], 3)
            guest.operation(ABSOLUTE, 1234, 23456)
            assert collect(guest) == [(3, 0, 1234), (3, 1, 23456), (0, 0, 0)]
        else:
            arm(guest, devices['pointer'], 8)
            guest.operation(RELATIVE, 300, -130)  # split across signed8-bit HID packets
            motion = collect(guest)
            assert sum(v for t, c, v in motion if (t, c) == (2, 0)) == 300, motion
            assert sum(v for t, c, v in motion if (t, c) == (2, 1)) == -130, motion
            assert sum(1 for t, c, v in motion if (t, c, v) == (0, 0, 0)) == 3, motion
        arm(guest, devices['keyboard'], 6)
        guest.operation(KEY, KEY_A, 1)
        command(guest, 'while [ $(/bin/busybox stat -c%s /tmp/events) -lt 72 ]; do sleep .01; done')
        guest.operation(SAVE_TOKEN)
        guest.expect(b'INPUT_TOKEN_SAVED', diagnostic=True)
        guest.operation(PAUSE, 1)
        guest.expect(b'INPUT_PAUSED', diagnostic=True)
        guest.operation(PAUSE, 0)
        guest.expect(b'INPUT_RUNNING', diagnostic=True)
        guest.operation(STALE_KEY, KEY_B, 1)
        guest.expect(b'INPUT_INACTIVE', diagnostic=True)
        assert keys(collect(guest)) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        arm(guest, devices['keyboard'], 6)
        guest.operation(KEY, KEY_A, 1)
        command(guest, 'while [ $(/bin/busybox stat -c%s /tmp/events) -lt 72 ]; do sleep .01; done')
        guest.operation(RELEASE)
        assert keys(collect(guest)) == [(1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0)]
        start = len(guest.stdout)
        guest.operation(RESET)
        devices = boot(guest, start, intx=args.intx)
        arm(guest, devices['keyboard'], 6)
        guest.press(KEY_B)
        assert keys(collect(guest)) == [(1, 48, 1), (0, 0, 0), (1, 48, 0), (0, 0, 0)]
        guest.send(b'poweroff -f\n')
        guest.finish()
        assert b'HC died' not in guest.stdout and b'ERROR' not in guest.stdout
        print(f'USB HID {args.pointer}: real enumeration/evdev, {"INTx" if args.intx else "MSI-X"}, packet splitting, release/pause/reset barriers')
    finally:
        suffix = '-intx' if args.intx else ''
        (ROOT / 'build' / f'{args.binary.parent.name}-usb-{args.pointer}{suffix}.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()


if __name__ == '__main__':
    main()
