#!/usr/bin/env python3
"""Add a serial test shell to a supplied Debian Arm64 CD installer initramfs.

Retain the distribution's kernel modules, firmware and modprobe metadata. Append
one deterministic newc archive; never mount, extract, or change the input image.
The supplied full BusyBox provides checksum tools missing from installer BusyBox.
--modules selects what /init loads: the USB acceptance list by default, or e.g.
virtio_net for the user-network IPv6 test, whose netboot initrd carries it.
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import stat
from build_linux_initramfs import entry, interpreter, MUSL_PATH

# Loaded by /init, in order; modprobe also loads each module's dependencies.
USB_MODULES = ('xhci-pci', 'usbhid', 'hid-generic', 'usb-storage', 'sr_mod', 'isofs')


def init_script(modules):
    for module in modules:
        if not module or not all(char.isalnum() or char in '-_' for char in module):
            raise ValueError(f'invalid kernel module name: {module!r}')
    return ('''#!/bin/sh
export PATH=/sbin:/usr/sbin:/bin:/usr/bin
mount -t proc proc /proc || exit 1
mount -t sysfs sysfs /sys || exit 1
mount -t devtmpfs devtmpfs /dev || exit 1
for module in %s; do
    modprobe "$module" || exit 1
done
export PS1='skopjemu-linux# '
echo SKOPJEMU_LINUX_READY
exec sh -i </dev/ttyAMA0 >/dev/ttyAMA0 2>&1
''' % ' '.join(modules)).encode()


def build(installer, busybox, musl=None, modules=USB_MODULES):
    loader = interpreter(busybox)
    if loader is not None and (loader != MUSL_PATH or musl is None):
        raise ValueError('dynamic BusyBox requires its matching AArch64 musl via --musl')
    if musl is not None and (loader is None or interpreter(musl) is not None):
        raise ValueError('unexpected musl loader or static BusyBox')
    archive = bytearray(gzip.decompress(installer))
    if not archive.startswith(b'070701'):
        raise ValueError('expected gzip-compressed newc Debian installer initramfs')
    archive.extend(bytes(-len(archive) % 4))
    additions = [
        ('usr/local', stat.S_IFDIR | 0o755, b''),
        ('usr/local/bin', stat.S_IFDIR | 0o755, b''),
        # BusyBox dispatches by basename: this path must end in "busybox".
        ('usr/local/bin/busybox', stat.S_IFREG | 0o755, busybox),
        ('init', stat.S_IFREG | 0o755, init_script(modules)),
    ]
    if musl is not None:
        # Debian 13's /lib symlink resolves to /usr/lib inside the guest.
        additions.append(('usr/lib/ld-musl-aarch64.so.1', stat.S_IFREG | 0o755, musl))
    additions.append(('TRAILER!!!', 0, b''))
    for inode, (name, mode, data) in enumerate(additions, 1):
        archive.extend(entry(name, mode, data, inode=inode))
    return bytes(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installer-initrd', type=Path, required=True)
    parser.add_argument('--busybox', type=Path, required=True)
    parser.add_argument('--musl', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--modules', default=','.join(USB_MODULES),
                        help='comma-separated kernel modules /init loads (default: the USB acceptance list)')
    args = parser.parse_args()
    modules = tuple(args.modules.split(','))
    inputs = {'installer_initrd': args.installer_initrd, 'busybox': args.busybox}
    if args.musl:
        inputs['musl'] = args.musl
    data = {name: path.read_bytes() for name, path in inputs.items()}
    output = build(data['installer_initrd'], data['busybox'], data.get('musl'), modules)
    manifest = args.output.with_suffix(args.output.suffix + '.json')
    if args.output.exists() or manifest.exists():
        parser.error('output or manifest already exists; choose new paths')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('xb') as stream:
        stream.write(output)
    evidence = {name: {'path': str(path.resolve()), 'sha256': hashlib.sha256(data[name]).hexdigest()}
                for name, path in inputs.items()}
    evidence['output'] = {'path': str(args.output.resolve()), 'sha256': hashlib.sha256(output).hexdigest()}
    evidence['modules'] = list(modules)
    with manifest.open('x') as stream:
        json.dump(evidence, stream, indent=2)
        stream.write('\n')
    print(manifest)


if __name__ == '__main__':
    main()
