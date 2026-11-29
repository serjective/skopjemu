#!/usr/bin/env python3
"""Build an offline PC Linux/QEMU Guest Agent initramfs from pinned APKs."""
import argparse
import hashlib
import json
from pathlib import Path
import stat

from build_pc_linux_fixture import (package, KERNEL_PACKAGE, BUSYBOX_PACKAGE, RELEASE,
                                    driver_files, common_files, cpio)
from build_guest_agent_fixture import build, ELF_ARCH
from build_linux_desktop import load_lock


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=('x86_64', 'i686'), required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--agent-cache', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    package_arch = 'x86' if args.arch == 'i686' else args.arch
    lock_path = Path(__file__).resolve().parents[2] / 'guests/guest-agent' / f'packages.{package_arch}.lock.json'
    lock = load_lock(lock_path, architectures=tuple(ELF_ARCH))
    agent, agent_files = build(lock, args.agent_cache)
    with package(args.inputs / KERNEL_PACKAGE, args.arch) as archive:
        members = {member.name: member for member in archive}
        kernel = archive.extractfile(members['boot/vmlinuz-lts']).read()
        # Both pinned kernels build RTC_CMOS in; only the virtio/packet modules
        # require explicit initramfs loading.
        drivers, order = driver_files(archive, members, args.arch,
                                     modules=('virtio_pci', 'virtio_console', 'virtio_net', 'af_packet',
                                              'virtio-rng', 'virtio_balloon'))
    with package(args.inputs / BUSYBOX_PACKAGE, args.arch) as archive:
        busybox = archive.extractfile('bin/busybox.static').read()
    files = common_files(busybox)
    files.update(drivers)
    for directory in ('drivers', 'sbin', 'run'):
        files[directory] = (stat.S_IFDIR | 0o755, b'')
    for name in ('ln', 'date', 'ip', 'init', 'hwclock'):
        files['bin/' + name] = (stat.S_IFLNK | 0o777, b'busybox')
    files['sbin/hwclock'] = (stat.S_IFLNK | 0o777, b'/bin/busybox')
    files['sbin/shutdown'] = (stat.S_IFREG | 0o755, b'''#!/bin/sh
[ "$1" = -h ] || exit 1
case "$2" in
-P) exec /bin/busybox poweroff;;
-r) exec /bin/busybox reboot;;
*) exit 1;;
esac
''')
    files['etc/inittab'] = (stat.S_IFREG | 0o644,
        b'ttyS0::respawn:/bin/sh -i\n::shutdown:/bin/sh /etc/agent-shutdown\n')
    files['etc/agent-shutdown'] = (stat.S_IFREG | 0o755,
        b'#!/bin/sh\necho AGENT_OS_SHUTDOWN\n/bin/busybox sync\n')
    files['init'] = (stat.S_IFREG | 0o755, b'''#!/bin/sh
set -eu
export PATH=/bin:/sbin:/usr/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
/bin/sh /etc/load-drivers
export PS1='pc-agent# '
echo PC_AGENT_READY
exec /bin/busybox init
''')
    initrd = cpio(files) + agent
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'kernel').write_bytes(kernel)
    (args.output / 'init.cpio').write_bytes(initrd)
    record = {'arch': args.arch, 'release': RELEASE, 'modules': order, 'agent': lock,
              'agent_files': agent_files, 'kernel_sha256': digest(kernel), 'initrd_sha256': digest(initrd),
              'inputs': {name: digest((args.inputs / name).read_bytes()) for name in (KERNEL_PACKAGE, BUSYBOX_PACKAGE)}}
    (args.output / 'manifest.json').write_text(json.dumps(record, indent=2) + '\n')
    print(f'Built {args.arch} QGA fixture: {args.output}')


if __name__ == '__main__':
    main()
