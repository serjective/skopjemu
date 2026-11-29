#!/usr/bin/env python3
"""Build a FAT-capable PC Linux initramfs from the existing pinned offline APKs."""
import argparse
import hashlib
import json
from pathlib import Path
import stat

from build_pc_linux_fixture import (package, KERNEL_PACKAGE, BUSYBOX_PACKAGE,
                                    RELEASE, driver_files, common_files, cpio)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=('i686', 'x86_64'), required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with package(args.inputs / KERNEL_PACKAGE, args.arch) as archive:
        members = {member.name: member for member in archive}
        kernel = archive.extractfile(members['boot/vmlinuz-lts']).read()
        drivers, order = driver_files(archive, members, args.arch, modules=(
            'ata_piix', 'sd_mod', 'sr_mod', 'isofs', 'vfat', 'nls_cp437', 'nls_iso8859-1', 'nls_utf8'))
    with package(args.inputs / BUSYBOX_PACKAGE, args.arch) as archive:
        busybox = archive.extractfile('bin/busybox.static').read()
    files = common_files(busybox)
    files.update(drivers)
    for directory in ('drivers', 'mnt', 'tmp'):
        files[directory] = (stat.S_IFDIR | 0o755, b'')
    files['init'] = (stat.S_IFREG | 0o755, b'''#!/bin/sh
set -eu
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs tmpfs /tmp
/bin/sh /etc/load-drivers
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    { [ -b /dev/sda1 ] || [ -b /dev/sr0 ]; } && break
    sleep 1
done
if [ -b /dev/sr0 ]; then
    mount -t iso9660 -o ro,iocharset=utf8 /dev/sr0 /mnt
else
    mount -t vfat -o ro,iocharset=utf8 /dev/sda1 /mnt
fi
echo FOLDER_DRIVE_READY
export PS1='folder-drive# '
exec setsid sh -c 'exec sh -i </dev/ttyS0 >/dev/ttyS0 2>&1'
''')
    initrd = cpio(files)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'kernel').write_bytes(kernel)
    (args.output / 'init.cpio').write_bytes(initrd)
    record = {'arch': args.arch, 'release': RELEASE, 'modules': order,
              'kernel_sha256': hashlib.sha256(kernel).hexdigest(),
              'initrd_sha256': hashlib.sha256(initrd).hexdigest(),
              'inputs': {name: hashlib.sha256((args.inputs / name).read_bytes()).hexdigest()
                         for name in (KERNEL_PACKAGE, BUSYBOX_PACKAGE)}}
    (args.output / 'manifest.json').write_text(json.dumps(record, indent=2) + '\n')
    print(f'Built folder-drive fixture: {args.output}')


if __name__ == '__main__':
    main()
