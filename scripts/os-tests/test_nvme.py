#!/usr/bin/env python3
"""Exercise real UEFI NVMe boot and Linux queues, DMA, persistence and reset."""
import argparse
import hashlib
from pathlib import Path
import shutil
import tempfile
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

BUSYBOX = '/usr/local/bin/busybox'
DISK_BYTES = 8 * 1024**3  # sparse; test 64-bit byte offsets without an 8 GiB allocation
BLOCK_BYTES = 65536
HIGH_BLOCK = (4 * 1024**3) // BLOCK_BYTES + 1
MARKER = b'SKOPJEMU_NVME_DURABLE\n'


def stop(guest):
    guest.send(b'poweroff -f\n')
    guest.finish()


def save(guest, label, binary):
    (ROOT / 'build' / f'{binary.parent.name}-nvme-{label}.log').write_bytes(guest.stdout + guest.stderr)
    guest.close()


def ready(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=60)
    # Late USB enumeration messages can split a successful shell result marker
    # on the shared serial console. Retain them in dmesg (checked below), while
    # keeping informational kernel output out of the command-response stream.
    report = issue(guest, 'dmesg -n 1; modprobe nvme; for attempt in 1 2 3 4 5; do test -e /sys/block/nvme0n1/size && break; sleep 1; done; cat /sys/block/nvme0n1/size')
    assert str(DISK_BYTES // 512).encode() in report, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'kernel', 'initrd', 'boot-disk'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    base = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', '4',
            '--ram-mib', '1024', '--usb', '--disk-interface', 'nvme', '--timeout-ms', '180000']
    with tempfile.TemporaryDirectory(prefix='nvme-', dir=ROOT / 'build') as temporary:
        directory = Path(temporary)
        disk = directory / 'disk.raw'
        # Independent byte pattern, larger than a single MDTS transfer; Linux
        # splits it across commands and PRP lists. Host and guest compare hashes.
        payload = bytes((i * 37 + 11) % 256 for i in range(BLOCK_BYTES * 8))
        checksum = hashlib.sha256(payload).hexdigest()
        with disk.open('wb') as stream:
            stream.truncate(DISK_BYTES)
            stream.seek(HIGH_BLOCK * BLOCK_BYTES)
            stream.write(payload)
        linux = base + ['--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()), '--disk', str(disk)]
        for acpi in (False, True):
            command = linux + ['--disk-writable']
            if acpi:
                variables = directory / 'vars.fd'
                shutil.copyfile(args.variables_template, variables)
                command += ['--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables)]
            guest = Guest(command, tty=True)
            try:
                for epoch in range(2):
                    start = len(guest.stdout)
                    if epoch:
                        guest.send(b'\x01r')
                    ready(guest, start)
                    report = issue(guest, f'{BUSYBOX} dd if=/dev/nvme0n1 bs={BLOCK_BYTES} skip={HIGH_BLOCK} count=8 2>/dev/null | {BUSYBOX} sha256sum')
                    assert checksum.encode() in report, report
                    report = issue(guest, f'echo SKOPJEMU_NVME_DURABLE | {BUSYBOX} dd of=/dev/nvme0n1 bs=512 seek=16 conv=sync; {BUSYBOX} sync; {BUSYBOX} dd if=/dev/nvme0n1 bs=512 skip=16 count=1 2>/dev/null | {BUSYBOX} head -c {len(MARKER)}')
                    assert b'\r\nSKOPJEMU_NVME_DURABLE\r\n' in report, report
                    report = issue(guest, f'{BUSYBOX} dd if=/dev/nvme0n1 of=/dev/nvme0n1 bs={BLOCK_BYTES} skip={HIGH_BLOCK} seek=32 count=8 conv=fsync; echo COPY_RESULT:$?; {BUSYBOX} dd if=/dev/nvme0n1 bs={BLOCK_BYTES} skip=32 count=8 2>/dev/null | {BUSYBOX} sha256sum')
                    assert b'\r\nCOPY_RESULT:0\r\n' in report and checksum.encode() in report, report
                    report = issue(guest, 'cat /proc/interrupts; dmesg')
                    assert b'ITS-PCI-MSIX-0000:00:01.0' in report and b'nvme0q4' in report, report
                    assert b'I/O Error' not in report and b'timeout, aborting' not in report, report
                stop(guest)
            finally:
                save(guest, 'acpi' if acpi else 'dt', args.binary)
            with disk.open('rb') as stream:
                stream.seek(16 * 512)
                assert stream.read(len(MARKER)) == MARKER
                stream.seek(32 * BLOCK_BYTES)
                assert stream.read(len(payload)) == payload
        # Ephemeral writes use exactly the same NVMe command path, but may not
        # change the persistent image. Read-only writes must return an error.
        for mode in ('ephemeral', 'read-only'):
            command = linux + (['--disk-ephemeral'] if mode == 'ephemeral' else [])
            guest = Guest(command)
            try:
                ready(guest)
                report = issue(guest, f'echo PRIVATE_OVERLAY | {BUSYBOX} dd of=/dev/nvme0n1 bs=512 seek=16 conv=sync,fsync; echo WRITE_RESULT:$?')
                if mode == 'ephemeral':
                    assert b'\r\nWRITE_RESULT:0\r\n' in report, report
                else:
                    assert b'\r\nWRITE_RESULT:0\r\n' not in report, report
                stop(guest)
            finally:
                save(guest, mode, args.binary)
            with disk.open('rb') as stream:
                stream.seek(16 * 512)
                assert stream.read(len(MARKER)) == MARKER
        # Firmware must load the complete UKI from the PCI NVMe disk, with no
        # fw_cfg direct kernel/initrd path. Its root is the embedded initramfs.
        variables = directory / 'disk-boot.fd'
        shutil.copyfile(args.variables_template, variables)
        guest = Guest(base + ['--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables), '--disk', str(args.boot_disk.resolve())])
        try:
            guest.expect(PROMPT, timeout=60)
            assert b'EFI' in guest.stdout
            stop(guest)
        finally:
            save(guest, 'firmware', args.binary)
    print('NVMe: UEFI disk-only boot, Linux DT/ACPI, four MSI-X I/O queues, PRP transfers above 4 GiB, persistence/reset, read-only and ephemeral modes')


if __name__ == '__main__':
    main()
