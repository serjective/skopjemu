#!/usr/bin/env python3
"""Real Linux virtio-blk discovery, raw reads, mounted writes, flush and persistence.

Only disposable files under build/ are formatted. BusyBox mkfs.vfat runs inside
Linux; no host filesystem tools, mounts, root privileges or downloads are used.
"""
import argparse
import hashlib
from pathlib import Path
import re
import tempfile
from test_linux import Guest, PROMPT, ROOT


def command(guest, text, expected):
    start = len(guest.stdout)
    guest.send(text.encode() + b'\n')
    guest.expect(expected, start=start, timeout=20)
    guest.expect(PROMPT, start=start, timeout=20)
    return bytes(guest.stdout[start:])


def shutdown(guest):
    guest.send(b'poweroff -f\n')
    guest.finish()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    base = [str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()), '--initrd',
            str(args.initrd.resolve()), '--timeout-ms', '60000']
    logs = bytearray()
    with tempfile.TemporaryDirectory(prefix='linux-storage-', dir=ROOT / 'build') as temporary:
        image = Path(temporary) / 'disk.raw'
        original = b'TEST' + bytes(i % 251 for i in range(1024 * 1024 - 4))
        image.write_bytes(original)
        digest = hashlib.sha256(original).hexdigest().encode()
        guest = Guest([*base, '--disk', str(image)])
        try:
            guest.expect(PROMPT)
            command(guest, '/bin/busybox sha256sum /dev/vda', digest)
            command(guest, 'cat /sys/block/vda/ro', b'\r\n1\r\n')
            command(guest, 'if echo DENIED | /bin/busybox dd of=/dev/vda; then echo BAD_WRITE; else echo RO_DENIED; fi', b'\r\nRO_DENIED\r\n')
            report = command(guest, 'cat /proc/interrupts; echo IRQ_DONE', b'\r\nIRQ_DONE\r\n')
            assert re.search(rb'\d+:\s+[1-9]\d*\s+GICv3\s+48\s+Level\s+virtio', report), report
            shutdown(guest)
            assert not guest.stderr, guest.stderr
            assert image.read_bytes() == original
        finally:
            logs.extend(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-linux-storage.log').write_bytes(logs)
            guest.close()

        # A sparse 16 MiB file is enough for BusyBox's FAT filesystem. The guest
        # itself formats it, exercising ordinary block writes and flushes.
        with image.open('wb') as disk:
            disk.truncate(16 * 1024 * 1024)
        guest = Guest([*base, '--disk', str(image), '--disk-writable'], tty=True)
        try:
            guest.expect(PROMPT)
            command(guest, '/bin/busybox mkfs.vfat /dev/vda && /bin/busybox mkdir /tmp/disk && '
                    'mount -t vfat /dev/vda /tmp/disk && echo PERSIST_OK >/tmp/disk/proof && '
                    '/bin/busybox sync && /bin/busybox umount /tmp/disk && echo WRITE_DONE', b'\r\nWRITE_DONE\r\n')
            for reset in (b'reboot -f\n', b'\x01r'):
                start = len(guest.stdout)
                if reset == b'\x01r':
                    guest.send(b'echo IO_ACTIVE; /bin/busybox dd if=/dev/vda of=/dev/null bs=4096\n')
                    guest.expect(b'\r\nIO_ACTIVE\r\n', start=start)
                    # Pause/reset during a read workload; disk I/O must not hold
                    # the CPU worker or reference the next epoch's RAM.
                    diagnostic = len(guest.stderr)
                    guest.send(b'\x01p')
                    guest.expect(b'Paused', start=diagnostic, diagnostic=True, timeout=3)
                guest.send(reset)
                guest.expect(b'SKOPJEMU_LINUX_READY', start=start)
                guest.expect(PROMPT, start=start)
                command(guest, '/bin/busybox mkdir /tmp/disk && mount -t vfat /dev/vda /tmp/disk && '
                        'cat /tmp/disk/proof && /bin/busybox umount /tmp/disk', b'\r\nPERSIST_OK\r\n')
            shutdown(guest)
            assert b'failed' not in guest.stderr and b'truncated' not in guest.stderr, guest.stderr
        finally:
            logs.extend(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-linux-storage.log').write_bytes(logs)
            guest.close()
        persisted = hashlib.sha256(image.read_bytes()).digest()
        guest = Guest([*base, '--disk', str(image)])
        try:
            guest.expect(PROMPT)
            command(guest, '/bin/busybox mkdir /tmp/disk && mount -t vfat -o ro /dev/vda /tmp/disk && '
                    'cat /tmp/disk/proof && /bin/busybox umount /tmp/disk', b'\r\nPERSIST_OK\r\n')
            shutdown(guest)
            assert not guest.stderr, guest.stderr
            assert hashlib.sha256(image.read_bytes()).digest() == persisted
        finally:
            logs.extend(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-linux-storage.log').write_bytes(logs)
            guest.close()
    (ROOT / 'build' / f'{args.binary.parent.name}-linux-storage.log').write_bytes(logs)
    print('Linux storage: read hash, RO rejection, INTID48, FAT mount/write/sync, guest reboot, host reset, new-process persistence')


if __name__ == '__main__':
    main()
