#!/usr/bin/env python3
"""Build a disposable virtio-fs Linux initramfs without mounts or downloads.

PC inputs are the pinned APKs from build_pc_linux_fixture.py. Arm inputs are an
uncompressed Image, matching uncompressed modules (in dependency order), and
BusyBox; a musl loader is required only for a dynamic BusyBox. Every input hash
is recorded. The supplied Arm kernel needs built-in PCI, virtio-pci and FUSE.
"""
import argparse
import hashlib
import json
from pathlib import Path
import stat

from build_linux_initramfs import interpreter, MUSL_PATH
from build_pc_linux_fixture import (package, KERNEL_PACKAGE, BUSYBOX_PACKAGE,
                                    RELEASE, driver_files, common_files, cpio)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=('arm64', 'x86_64', 'i686'), required=True)
    parser.add_argument('--inputs', type=Path)
    parser.add_argument('--kernel', type=Path)
    parser.add_argument('--busybox', type=Path)
    parser.add_argument('--musl', type=Path)
    # Arm shell device: ttyAMA0 is Skopjemu's PL011; hvc0 is the virtio console
    # that Apple's Virtualization.framework provides (skopjemu-apple-virt).
    parser.add_argument('--console', choices=('ttyAMA0', 'hvc0'), default='ttyAMA0',
                        help='Arm shell device (default ttyAMA0; hvc0 for skopjemu-apple-virt)')
    parser.add_argument('--module', type=Path, action='append', default=[])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    record = {'arch': args.arch, 'inputs': {}}

    def read(path):
        data = path.read_bytes()
        record['inputs'][str(path.resolve())] = digest(data)
        return data

    if args.arch == 'arm64':
        if not args.kernel or not args.busybox:
            parser.error('Arm requires --kernel and --busybox')
        kernel, busybox = read(args.kernel), read(args.busybox)
        if kernel[56:60] != b'ARM\x64':
            parser.error('Arm kernel must be an uncompressed Linux Image')
        files = common_files(busybox)
        loader = interpreter(busybox)
        if loader:
            if loader != MUSL_PATH or not args.musl:
                parser.error('dynamic BusyBox requires its matching --musl loader')
            files[MUSL_PATH.lstrip('/')] = (stat.S_IFREG | 0o755, read(args.musl))
            files['lib'] = (stat.S_IFDIR | 0o755, b'')
        drivers = []
        for module in args.module:
            data = read(module)
            if data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\0':
                parser.error('Arm modules must be uncompressed AArch64 ELF files')
            files['drivers/' + module.name] = (stat.S_IFREG | 0o644, data)
            drivers.append('/bin/busybox insmod /drivers/' + module.name)
        files['etc/load-drivers'] = (stat.S_IFREG | 0o755, ('#!/bin/sh\nset -eu\n' + '\n'.join(drivers) + '\n').encode())
        console = args.console
        if console != 'ttyAMA0':
            record['console'] = console
    else:
        if args.console != 'ttyAMA0':
            parser.error('--console applies to the Arm fixture only')
        if not args.inputs:
            parser.error('PC requires --inputs containing the pinned APKs')
        for filename in (KERNEL_PACKAGE, BUSYBOX_PACKAGE):
            read(args.inputs / filename)
        with package(args.inputs / KERNEL_PACKAGE, args.arch) as archive:
            members = {member.name: member for member in archive}
            kernel = archive.extractfile(members['boot/vmlinuz-lts']).read()
            drivers, order = driver_files(archive, members, args.arch, modules=('virtio_pci', 'virtiofs'))
            record['release'], record['modules'] = RELEASE, order
        with package(args.inputs / BUSYBOX_PACKAGE, args.arch) as archive:
            busybox = archive.extractfile('bin/busybox.static').read()
        files = common_files(busybox)
        files.update(drivers)
        console = 'ttyS0'
    files['drivers'] = (stat.S_IFDIR | 0o755, b'')
    for applet in ('ln', 'rmdir', 'find'):
        files['bin/' + applet] = (stat.S_IFLNK | 0o777, b'busybox')
    files['init'] = (stat.S_IFREG | 0o755, f'''#!/bin/sh
set -eu
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
/bin/sh /etc/load-drivers
export PS1='shared-fs# '
echo SHARED_FS_READY
exec setsid sh -c 'exec sh -i </dev/{console} >/dev/{console} 2>&1'
'''.encode())
    initrd = cpio(files)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'kernel').write_bytes(kernel)
    (args.output / 'init.cpio').write_bytes(initrd)
    record.update(kernel_sha256=digest(kernel), initrd_sha256=digest(initrd))
    (args.output / 'manifest.json').write_text(json.dumps(record, indent=2) + '\n')
    print(args.output)


if __name__ == '__main__':
    main()
