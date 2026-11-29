#!/usr/bin/env python3
"""Real USB disk writes, flush, reset, persistence and read-only/overlay isolation.

Only disposable image files created by this test are changed. The matching Debian
installer initrd supplies xHCI/USB/SCSI modules and a full BusyBox for checksums.
"""
import argparse
import hashlib
from pathlib import Path
import re
import tempfile

from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

BUSYBOX = '/usr/local/bin/busybox'
IMAGE_BYTES = 4 * 1024 * 1024
IO_BYTES = 4096
WRITE_BLOCKS = 257  # crosses the controller/backend's 1 MiB request bound
BOOT_SECONDS = 60
SESSION_TIMEOUT_MS = 180000


def expect_line(report, value):
    assert re.search(rb'\r?\n' + re.escape(value.encode()) + rb'\r?\n', report), report


def ready(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
    report = issue(guest, 'modprobe sd_mod && '
                   'for attempt in 1 2 3 4 5; do test -e /sys/block/sda/size && break; sleep 1; done; '
                   'cat /sys/block/sda/size; cat /sys/block/sr0/ro; cat /proc/interrupts')
    expect_line(report, str(IMAGE_BYTES // 512))
    expect_line(report, '1')  # the independently attached DVD is still read-only
    assert b'ITS-PCI-MSIX-0000:00:07.0' in report, report


def check_hash(guest, expected):
    report = issue(guest, f'{BUSYBOX} sha256sum /dev/sda')
    assert hashlib.sha256(expected).hexdigest().encode() in report, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    logs = bytearray()
    original = bytes([0x53]) * IMAGE_BYTES
    changed = bytearray(original)
    changed[IO_BYTES:IO_BYTES * (1 + WRITE_BLOCKS)] = bytes(IO_BYTES * WRITE_BLOCKS)
    with tempfile.TemporaryDirectory(prefix='usb-disk-', dir=ROOT / 'build') as temporary:
        directory = Path(temporary)
        image = directory / 'disk.raw'
        optical = directory / 'optical.raw'
        optical.write_bytes(bytes(32 * 2048))  # separate whole-block optical fixture
        image.write_bytes(original)
        base = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                '--usb-disk', str(image), '--cdrom', str(optical), '--ram-mib', '1024',
                '--timeout-ms', str(SESSION_TIMEOUT_MS)]
        for mode in ('ephemeral', 'read-only', 'persistent', 'read-only'):
            flags = [] if mode == 'read-only' else ['--usb-disk-' + ('writable' if mode == 'persistent' else mode)]
            before = image.read_bytes()
            guest = Guest(base + flags, tty=True)
            try:
                ready(guest)
                check_hash(guest, before)
                expect_line(issue(guest, 'cat /sys/block/sda/ro'), '1' if mode == 'read-only' else '0')
                if mode == 'read-only':
                    report = issue(guest, f'if {BUSYBOX} dd if=/dev/zero of=/dev/sda bs=512 count=1 2>/dev/null; '
                                   'then echo UNEXPECTED_WRITE; else echo WRITE_DENIED; fi')
                    expect_line(report, 'WRITE_DENIED')
                else:
                    report = issue(guest, f'{BUSYBOX} dd if=/dev/zero of=/dev/sda bs={IO_BYTES} seek=1 '
                                   f'count={WRITE_BLOCKS} conv=fsync && echo WRITE_FLUSHED')
                    expect_line(report, 'WRITE_FLUSHED')
                    # A fresh board/kernel eliminates page-cache readback and
                    # proves that overlays remain owned across machine epochs.
                    start = len(guest.stdout)
                    guest.send(b'\x01r')
                    ready(guest, start)
                    check_hash(guest, changed)
                guest.send(b'poweroff -f\n')
                guest.finish()
                assert b'failed' not in guest.stderr, guest.stderr
                assert image.read_bytes() == (changed if mode == 'persistent' else before)
            finally:
                logs.extend(guest.stdout + guest.stderr)
                (ROOT / 'build' / f'{args.binary.parent.name}-usb-disk.log').write_bytes(logs)
                guest.close()
        assert optical.read_bytes() == bytes(32 * 2048)
    print('USB disk: DVD coexistence, 512-byte sectors, write/flush, reset, persistent reopen, overlay discard, read-only rejection')


if __name__ == '__main__':
    main()
