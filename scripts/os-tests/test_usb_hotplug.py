#!/usr/bin/env python3
"""Live USB disk attach/eject with disposable images and a real Linux USB stack."""
import argparse
import fcntl
import hashlib
from pathlib import Path
import tempfile

from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue
from test_usb_disk import BUSYBOX, expect_line

IMAGE_BYTES = 4 * 1024 * 1024


def media(guest, command, expected):
    start = len(guest.stderr)
    guest.send(b'\x01u' + command.encode() + b'\n')
    guest.expect(expected.encode(), diagnostic=True, start=start, timeout=20)


def wait_disk(guest, present):
    predicate = '-e' if present else '! -e'
    report = issue(guest, f'for n in 1 2 3 4 5 6 7 8 9 10; do '
                   f'test {predicate} /sys/block/sda/size && break; sleep 1; done; '
                   f'test {predicate} /sys/block/sda/size && echo DISK_STATE_OK')
    expect_line(report, 'DISK_STATE_OK')


def digest(guest, data):
    report = issue(guest, f'{BUSYBOX} sha256sum /dev/sda')
    assert hashlib.sha256(data).hexdigest().encode() in report, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='usb-hotplug-', dir=ROOT / 'build') as tmp:
        directory = Path(tmp)
        first = directory / 'first disk.raw'  # literal paths preserve spaces
        second = directory / 'second.raw'
        initial = bytes([0x53]) * IMAGE_BYTES
        replacement = bytes([0x7a]) * IMAGE_BYTES
        first.write_bytes(initial)
        second.write_bytes(replacement)
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--usb', '--ram-mib', '1024', '--timeout-ms', '180000'], tty=True)
        try:
            guest.expect(PROMPT, timeout=60)
            issue(guest, 'modprobe sd_mod')
            media(guest, f'attach rw {directory / "missing.raw"}', 'could not inspect existing disk image')
            media(guest, f'attach rw {first}', 'USB disk: attached')
            wait_disk(guest, True)
            digest(guest, initial)
            # Attached image lock excludes another cooperating persistent opener.
            with first.open('r+b') as file:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError('attached writable image is not locked')
            media(guest, f'attach ro {second}', 'disk occupied')
            report = issue(guest, f'{BUSYBOX} dd if=/dev/zero of=/dev/sda bs=512 count=1 conv=fsync && echo WRITE_OK')
            expect_line(report, 'WRITE_OK')
            changed = bytes(512) + initial[512:]
            media(guest, 'eject', 'USB disk: ejected')
            wait_disk(guest, False)
            assert first.read_bytes() == changed
            # Completion means the image is reusable, not merely disconnected.
            with first.open('r+b') as file:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            media(guest, f'attach temp {second}', 'USB disk: attached')
            wait_disk(guest, True)
            digest(guest, replacement)
            issue(guest, f'{BUSYBOX} dd if=/dev/zero of=/dev/sda bs=512 count=1 conv=fsync')
            start = len(guest.stdout)
            guest.send(b'\x01r')
            guest.expect(PROMPT, start=start, timeout=60)
            issue(guest, 'modprobe sd_mod')
            wait_disk(guest, True)
            digest(guest, bytes(512) + replacement[512:])
            media(guest, 'eject', 'USB disk: ejected')
            wait_disk(guest, False)
            assert second.read_bytes() == replacement
            media(guest, f'attach ro {first}', 'USB disk: attached')
            wait_disk(guest, True)
            digest(guest, changed)
            expect_line(issue(guest, 'cat /sys/block/sda/ro'), '1')
            # Controller halt/VM pause does not consume pending guest transfers.
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True)
            media(guest, 'eject', 'USB eject unavailable')
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True)
            media(guest, 'eject', 'USB disk: ejected')
            wait_disk(guest, False)
            # Queue attachment and pause in one host-input batch. The opener
            # may finish while paused; reset must adopt it or complete the
            # pending connection, never acknowledge an absent peripheral.
            diagnostic_start = len(guest.stderr)
            guest.send(b'\x01u' + f'attach ro {second}\n'.encode() + b'\x01p')
            guest.expect(b'Paused', diagnostic=True, start=diagnostic_start)
            start = len(guest.stdout)
            guest.send(b'\x01r')
            guest.expect(PROMPT, start=start, timeout=60)
            issue(guest, 'modprobe sd_mod')
            wait_disk(guest, True)
            digest(guest, replacement)
            media(guest, 'eject', 'USB disk: ejected')
            wait_disk(guest, False)
            # Stop with a new attachment potentially awaiting a paused board.
            # Final shutdown must not depend on guest enumeration/acknowledgment.
            diagnostic_start = len(guest.stderr)
            guest.send(b'\x01u' + f'attach ro {first}\n'.encode() + b'\x01p')
            guest.expect(b'Paused', diagnostic=True, start=diagnostic_start)
            guest.send(b'\x01x')
            guest.finish()
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-usb-hotplug.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
    print('USB hotplug: empty boot, open failure, live attach/eject/swap, locks, writes, read-only, overlay reset/discard, pause gate, pending attach reset/stop')


if __name__ == '__main__':
    main()
