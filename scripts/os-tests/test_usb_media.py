#!/usr/bin/env python3
"""Read real USB optical media through Linux xHCI/BOT/SCSI, including reset."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

OPTICAL_BLOCK_BYTES = 2048
SAMPLE_BLOCKS = 32
BUSYBOX = '/usr/local/bin/busybox'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd', 'cdrom'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    size = args.cdrom.stat().st_size
    assert size % OPTICAL_BLOCK_BYTES == 0 and size >= SAMPLE_BLOCKS * OPTICAL_BLOCK_BYTES
    blocks = size // OPTICAL_BLOCK_BYTES
    # Beyond byte offset4GiB catches accidental truncation in host storage paths.
    offsets = {0, 16, blocks // 2, blocks - SAMPLE_BLOCKS}
    if blocks > (1 << 32) // OPTICAL_BLOCK_BYTES + SAMPLE_BLOCKS:
        offsets.add((1 << 32) // OPTICAL_BLOCK_BYTES + 1)
    expected = {}
    with args.cdrom.open('rb') as stream:
        for offset in sorted(offsets):
            stream.seek(offset * OPTICAL_BLOCK_BYTES)
            expected[offset] = hashlib.sha256(stream.read(SAMPLE_BLOCKS * OPTICAL_BLOCK_BYTES)).hexdigest()
    before = digest(args.cdrom)
    command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--usb',
               '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
               '--cdrom', str(args.cdrom.resolve()), '--ram-mib', '1024', '--timeout-ms', '180000']
    guest = Guest(command, tty=True)
    try:
        for epoch in range(2):
            start = len(guest.stdout)
            if epoch:
                guest.send(b'\x01r')
            guest.expect(PROMPT, start=start, timeout=60)
            # USB storage scanning continues asynchronously after modprobe.
            issue(guest, 'for attempt in 1 2 3 4 5; do test -e /sys/block/sr0/size && break; sleep 1; done')
            report = issue(guest, 'cat /sys/block/sr0/ro; cat /sys/block/sr0/size; cat /proc/interrupts')
            assert re.search(rb'\r?\n1\r?\n', report), report
            assert str(size // 512).encode() in report, report  # sysfs size uses 512-byte sectors
            assert b'ITS-PCI-MSIX-0000:00:07.0' in report, report
            for offset, checksum in expected.items():
                report = issue(guest, f'{BUSYBOX} dd if=/dev/sr0 bs={OPTICAL_BLOCK_BYTES} skip={offset} count={SAMPLE_BLOCKS} 2>/dev/null | {BUSYBOX} sha256sum')
                assert checksum.encode() in report, (offset, checksum, report)
        guest.send(b'poweroff -f\n')
        guest.finish()
    finally:
        (ROOT / 'build' / f'{args.binary.parent.name}-usb-media.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()
    assert digest(args.cdrom) == before, 'read-only optical image changed'
    evidence = {'cdrom_sha256': before, 'kernel_sha256': digest(args.kernel), 'initrd_sha256': digest(args.initrd),
                'block_bytes': OPTICAL_BLOCK_BYTES, 'samples': expected, 'epochs': 2}
    (ROOT / 'build' / f'{args.binary.parent.name}-usb-media.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print('USB media: independently matched samples, end of media, 64-bit byte offsets, reset, unchanged source')


if __name__ == '__main__':
    main()
