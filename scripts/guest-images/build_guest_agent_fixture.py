#!/usr/bin/env python3
"""Build a pinned upstream QEMU Guest Agent overlay for the Linux shell initrd.

Downloads are explicit (--fetch); package scripts never execute on the host.
Only qemu-ga and its ELF dependency closure enter the overlay. Append this to
the shell archive through test_guest_agent.py --agent-initrd OUTPUT.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import struct

from build_linux_desktop import fetch_packages, load_lock, package_path, read_archive, resolve_file, verify_package
from build_linux_initramfs import entry, ROOT



# ELF gABI identities: ELFCLASS32/64 and EM_386/EM_X86_64/EM_AARCH64.
ELF_ARCH = {'aarch64': (2, 183, '/lib/ld-musl-aarch64.so.1'),
            'x86_64': (2, 62, '/lib/ld-musl-x86_64.so.1'),
            'x86': (1, 3, '/lib/ld-musl-i386.so.1')}
PT_LOAD, PT_DYNAMIC, PT_INTERP = 1, 2, 3
DT_NULL, DT_NEEDED, DT_STRTAB, DT_STRSZ, DT_RPATH, DT_RUNPATH = 0, 1, 5, 10, 15, 29


def dependencies(data, architecture, *, allowed_runpaths=()):
    elf_class, machine, expected_loader = ELF_ARCH[architecture]
    header_bytes = 64 if elf_class == 2 else 52
    if (len(data) < header_bytes or data[:7] != b'\x7fELF' + bytes((elf_class, 1, 1))
            or struct.unpack_from('<H', data, 18)[0] != machine):
        raise ValueError(f'expected little-endian {architecture} ELF')
    # ELF64 and ELF32 differ in both header offsets and program-header layout.
    table = struct.unpack_from('<Q' if elf_class == 2 else '<I', data, 32 if elf_class == 2 else 28)[0]
    size, count = struct.unpack_from('<HH', data, 54 if elf_class == 2 else 42)
    if size != (56 if elf_class == 2 else 32) or table + size * count > len(data):
        raise ValueError('invalid ELF program-header table')
    segments, dynamic, result = [], [], []
    for index in range(count):
        fields = struct.unpack_from('<II6Q' if elf_class == 2 else '<8I', data, table + index * size)
        kind = fields[0]
        offset, virtual, length = (fields[2], fields[3], fields[5]) if elf_class == 2 else (fields[1], fields[2], fields[4])
        if offset + length > len(data):
            raise ValueError('ELF segment exceeds file')
        segments.append((kind, offset, virtual, length))
        if kind == PT_INTERP:
            if data[offset:offset + length] != expected_loader.encode() + b'\0':
                raise ValueError('unexpected guest interpreter')
            result.append(expected_loader.lstrip('/'))
        if kind == PT_DYNAMIC:
            entry_bytes = 16 if elf_class == 2 else 8
            if length % entry_bytes:
                raise ValueError('invalid ELF dynamic segment')
            for at in range(offset, offset + length, entry_bytes):
                tag, value = struct.unpack_from('<qQ' if elf_class == 2 else '<iI', data, at)
                if tag == DT_NULL:
                    break
                dynamic.append((tag, value))
    names = [value for tag, value in dynamic if tag == DT_NEEDED]
    paths = [value for tag, value in dynamic if tag in (DT_RPATH, DT_RUNPATH)]
    if paths and not allowed_runpaths:
        raise ValueError('agent fixture does not allow custom library search paths')
    if not names and not paths:
        return result
    fields = dict(dynamic)
    address, length = fields.get(DT_STRTAB), fields.get(DT_STRSZ)
    if address is None or length is None:
        raise ValueError('ELF dependencies have no string table')
    for kind, offset, virtual, size in segments:
        if kind == PT_LOAD and virtual <= address and address + length <= virtual + size:
            start = offset + address - virtual
            strings = data[start:start + length]
            break
    else:
        raise ValueError('ELF dynamic strings are not file backed')
    for offset in paths:
        end = strings.find(b'\0', offset)
        if offset >= length or end < 0 or strings[offset:end].decode('ascii') not in allowed_runpaths:
            raise ValueError('ELF has an unapproved library search path')
    for offset in names:
        end = strings.find(b'\0', offset)
        if offset >= length or end < 0:
            raise ValueError('invalid ELF dependency name')
        name = strings[offset:end].decode('ascii')
        if not name or '/' in name:
            raise ValueError('ELF dependency must be a library basename')
        result.append(name)
    return result


def build(lock, cache):
    files = {}
    for package in lock['packages']:
        path = package_path(cache, package)
        verify_package(path, package)
        for name, item in read_archive(path.read_bytes(), apk=True).items():
            if name in files and not (item[0].isdir() and files[name][0].isdir()):
                raise ValueError(f'package collision: {name}')
            files[name] = item
    selected = {}
    pending = ['usr/bin/qemu-ga']
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        data = resolve_file(files, name)
        selected[name] = data
        for library in dependencies(data, lock['architecture']):
            candidates = (library,) if '/' in library else tuple(f'{directory}/{library}' for directory in ('lib', 'usr/lib'))
            path = next((candidate for candidate in candidates if candidate in files), None)
            if path is None:
                raise ValueError(f'missing agent dependency: {library}')
            pending.append(path)
    archive = bytearray()
    inode = 2000  # independent archive inode namespace, no hard links
    directories = {str(parent) for name in selected for parent in PurePosixPath(name).parents if str(parent) != '.'}
    for name in sorted(directories, key=lambda p: (p.count('/'), p)):
        archive.extend(entry(name, stat.S_IFDIR | 0o755, inode=inode))
        inode += 1
    for name, data in sorted(selected.items()):
        archive.extend(entry(name, stat.S_IFREG | 0o755, data, inode=inode))
        inode += 1
    archive.extend(entry('TRAILER!!!', 0, inode=inode))
    return bytes(archive), sorted(selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', type=Path, default=ROOT / 'guests/guest-agent/packages.lock.json')
    parser.add_argument('--cache', type=Path, default=ROOT / 'build/guest-agent-fixture')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/guest-agent-fixture/agent.cpio')
    parser.add_argument('--fetch', action='store_true')
    args = parser.parse_args()
    lock = load_lock(args.lock, architectures=tuple(ELF_ARCH))
    if args.fetch:
        fetch_packages(lock, args.cache)
    data, files = build(lock, args.cache)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(data)
    args.output.with_suffix('.json').write_text(json.dumps({
        'packages': lock, 'files': files, 'sha256': hashlib.sha256(data).hexdigest(),
    }, indent=2) + '\n')
    print(f'Built {args.output}: {len(files)} files, {len(data)} bytes')


if __name__ == '__main__':
    main()
