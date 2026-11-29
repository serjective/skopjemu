#!/usr/bin/env python3
"""Append pinned Git/GCC/Make packages to an existing virtio-fs Linux fixture.

Packages are verified offline; no package script or guest executable runs on
the host. Headers, compiler helpers and startup objects are retained for GCC.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import struct

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_guest_agent_fixture import dependencies, ELF_ARCH
from build_linux_desktop import load_lock, package_path, read_archive, verify_package, fetch_packages, link_target, resolve_file
from build_linux_initramfs import entry
from test_shared_fs_linux import digest


def overlay(lock, cache):
    files = {}
    for package in lock['packages']:
        path = package_path(cache, package)
        verify_package(path, package)
        for name, value in read_archive(path.read_bytes(), apk=True, allow_hardlinks=True).items():
            if name in files and not (value[0].isdir() and files[name][0].isdir()):
                raise ValueError(f'package collision: {name}')
            files[name] = value
    architecture = lock['architecture']
    for name, (info, data) in files.items():
        for parent in PurePosixPath(name).parents:
            if str(parent) != '.' and (str(parent) not in files or not files[str(parent)][0].isdir()):
                raise ValueError(f'package parent is not a directory: {name}')
        if info.issym():
            link_target(name, info.linkname)
        if not data.startswith(b'\x7fELF'):
            continue
        if struct.unpack_from('<H', data, 18)[0] != ELF_ARCH[architecture][1]:
            raise ValueError(f'wrong ELF architecture: {name}')
        elf_type = struct.unpack_from('<H', data, 16)[0]
        if elf_type == 1:  # ET_REL startup objects are linked by the guest compiler.
            continue
        # Alpine GCC 14.2's debugger plugins spell /usr/lib this way. Permit
        # that exact guest path, with all libraries still resolved from the pin.
        for library in dependencies(data, architecture, allowed_runpaths=('/usr/lib/../lib',)):
            candidates = (library,) if '/' in library else ('lib/' + library, 'usr/lib/' + library)
            selected = next((candidate for candidate in candidates if candidate in files), None)
            if selected is None:
                raise ValueError(f'{name}: missing ELF dependency {library}')
            resolve_file(files, selected)
    archive = bytearray()
    # Independent newc archive appended after the base trailer; no hard links.
    for inode, (name, (info, data)) in enumerate(sorted(files.items()), start=1):
        mode = info.mode
        if info.isdir():
            mode |= stat.S_IFDIR
        elif info.issym():
            mode |= stat.S_IFLNK
            data = info.linkname.encode()
        else:
            mode |= stat.S_IFREG
        archive.extend(entry(name, mode, data, inode=inode))
    archive.extend(entry('TRAILER!!!', 0, inode=len(files) + 1))
    return bytes(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('lock', 'cache', 'base-fixture', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--fetch', action='store_true')
    args = parser.parse_args()
    lock = load_lock(args.lock, architectures=('aarch64', 'x86_64'))
    base = json.loads((args.base_fixture / 'manifest.json').read_text())
    expected = 'arm64' if lock['architecture'] == 'aarch64' else 'x86_64'
    if base['arch'] != expected:
        parser.error('package and base fixture architectures differ')
    for name, key in (('kernel', 'kernel_sha256'), ('init.cpio', 'initrd_sha256')):
        if digest(args.base_fixture / name) != base[key]:
            raise ValueError(f'base fixture hash mismatch: {name}')
    if args.fetch:
        fetch_packages(lock, args.cache)
    initrd = (args.base_fixture / 'init.cpio').read_bytes() + overlay(lock, args.cache)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / 'init.cpio').write_bytes(initrd)
    (args.output / 'kernel').write_bytes((args.base_fixture / 'kernel').read_bytes())
    manifest = {'arch': base['arch'], 'base': base, 'packages': lock, 'kernel_sha256': base['kernel_sha256'],
                'initrd_sha256': hashlib.sha256(initrd).hexdigest()}
    (args.output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print('Built development fixture:', args.output)


if __name__ == '__main__':
    main()
