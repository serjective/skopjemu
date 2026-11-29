#!/usr/bin/env python3
"""Build an offline, pinned Xvfb/spice-vdagent clipboard acceptance initramfs.

Appends to a matching Arm shell or PC guest-agent fixture. Package scripts never
run; only checked ELF dependencies and X11 keyboard/font assets enter the guest.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat

from build_guest_agent_fixture import dependencies, ELF_ARCH
from build_linux_desktop import load_lock, package_path, read_archive, resolve_file, verify_package, fetch_packages
from build_linux_initramfs import entry

PROGRAMS = ('usr/bin/spice-vdagent', 'usr/sbin/spice-vdagentd', 'usr/bin/xclip', 'usr/bin/Xvfb', 'usr/bin/xkbcomp')
ASSETS = ('usr/share/X11/xkb/', 'usr/share/fonts/')


def program_files(lock, cache, programs=PROGRAMS):
    files = {}
    for package in lock['packages']:
        path = package_path(cache, package)
        verify_package(path, package)
        for name, item in read_archive(path.read_bytes(), apk=True).items():
            if name in files and not (item[0].isdir() and files[name][0].isdir()):
                raise ValueError(f'package collision: {name}')
            files[name] = item
    selected = {}
    pending = list(programs)
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        data = resolve_file(files, name)
        selected[name] = (stat.S_IFREG | 0o755, data)
        # Alpine Mesa's LLVM has this absolute guest RUNPATH. Dependencies are
        # still selected from the package set, never from host search paths.
        for library in dependencies(data, lock['architecture'], allowed_runpaths=('/usr/lib/llvm20',)):
            candidates = (library,) if '/' in library else ('lib/' + library, 'usr/lib/' + library)
            path = next((candidate for candidate in candidates if candidate in files), None)
            if path is None:
                raise ValueError(f'missing ELF dependency: {library}')
            pending.append(path)
    return files, selected


def build(lock, cache, base):
    files, selected = program_files(lock, cache)
    for name, (info, _) in files.items():
        if name.startswith(ASSETS) and not info.isdir():
            selected[name] = (stat.S_IFREG | 0o644, resolve_file(files, name))
    # No display hardware, session bus, or host clipboard access is needed. This
    # is the same X11 selection path used by the real desktop session agent.
    selected['init'] = (stat.S_IFREG | 0o755, b'''#!/bin/sh
set -eu
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
if [ -f /etc/load-drivers ]; then /bin/sh /etc/load-drivers; fi
mkdir -p /run /tmp/.X11-unix
export DISPLAY=:0
export HOME=/tmp
Xvfb :0 -screen 0 640x480x24 -nolisten tcp -ac -noreset -extension GLX >/tmp/xvfb.log 2>&1 &
for port in /sys/class/virtio-ports/*; do
    if [ "$(cat "$port/name")" = com.redhat.spice.0 ]; then
        ln -sf /dev/${port##*/} /tmp/spice-port
    fi
done
spice-vdagentd -x -d -f -u /dev/null -s /tmp/spice-port -S /run/spice-vdagentd.sock >/tmp/vdagentd.log 2>&1 &
echo $! >/tmp/vdagentd.pid
export PS1='clipboard# '
echo CLIPBOARD_READY
exec /bin/busybox setsid /bin/sh -c 'exec /bin/sh -i </dev/console >/dev/console 2>&1'
''')
    selected['bin/start-clipboard-agent'] = (stat.S_IFREG | 0o755, b'''#!/bin/sh
exec spice-vdagent -x -d -s /tmp/spice-port -S /run/spice-vdagentd.sock
''')
    directories = {str(parent) for name in selected for parent in PurePosixPath(name).parents if str(parent) != '.'}
    archive = bytearray(base)
    inode = 4000  # independent newc archive, no hard links
    for name in sorted(directories, key=lambda path: (path.count('/'), path)):
        archive.extend(entry(name, stat.S_IFDIR | 0o755, inode=inode))
        inode += 1
    for name, (mode, data) in sorted(selected.items()):
        archive.extend(entry(name, mode, data, inode=inode))
        inode += 1
    archive.extend(entry('TRAILER!!!', 0, inode=inode))
    return bytes(archive), sorted(selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('lock', 'cache', 'base', 'kernel', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--fetch', action='store_true')
    args = parser.parse_args()
    lock = load_lock(args.lock, architectures=tuple(ELF_ARCH))
    if args.fetch:
        fetch_packages(lock, args.cache)
    base, kernel = args.base.read_bytes(), args.kernel.read_bytes()
    initrd, files = build(lock, args.cache, base)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'kernel').write_bytes(kernel)
    (args.output / 'init.cpio').write_bytes(initrd)
    sha = lambda data: hashlib.sha256(data).hexdigest()
    (args.output / 'manifest.json').write_text(json.dumps({'architecture': lock['architecture'], 'packages': lock,
        'base_sha256': sha(base), 'kernel_sha256': sha(kernel), 'initrd_sha256': sha(initrd), 'files': files}, indent=2) + '\n')
    print(f'Built clipboard fixture: {args.output}')


if __name__ == '__main__':
    main()
