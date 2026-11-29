#!/usr/bin/env python3
"""Independent ISO/Joliet decoding of the production folder-media builder."""
import argparse
import re
import select
import struct
import subprocess
import tempfile
from pathlib import Path

BLOCK = 2048  # ISO logical block size; independent of the production encoder.


class Disc:
    def __init__(self, data, joliet):
        self.data = data
        self.joliet = joliet
        self.descriptor = (17 if joliet else 16) * BLOCK
        d = self.descriptor
        assert data[d:d + 7] == bytes([2 if joliet else 1]) + b'CD001\x01'
        assert self.both(d + 80, 4) * BLOCK == len(data)
        assert self.both(d + 128, 2) == BLOCK
        assert data[18 * BLOCK:18 * BLOCK + 7] == b'\xffCD001\x01'
        if joliet:
            assert data[d + 88:d + 91] == b'%/E'
        # ECMA-119 filler for the unused volume-set/publisher/application and
        # copyright/abstract/bibliographic identifiers, including 37-byte fields.
        assert data[d + 190:d + 813] == bytes([0 if joliet else 32]) * (813 - 190)
        self.files = {}
        self.directories = {}
        self.walk(self.record(d + 156), '')
        self.check_paths()

    def both(self, offset, width):
        little = int.from_bytes(self.data[offset:offset + width], 'little')
        big = int.from_bytes(self.data[offset + width:offset + 2 * width], 'big')
        assert little == big
        return little

    def record(self, offset):
        length = self.data[offset]
        assert length >= 34 and offset % BLOCK + length <= BLOCK
        extent, size = self.both(offset + 2, 4) * BLOCK, self.both(offset + 10, 4)
        assert extent + size <= len(self.data)
        assert self.both(offset + 28, 2) == 1
        name_bytes = self.data[offset + 32]
        assert length == 33 + name_bytes + (not name_bytes % 2)
        name = self.data[offset + 33:offset + 33 + name_bytes]
        return extent, size, self.data[offset + 25] & 2, name

    def decode(self, name):
        if self.joliet:
            return name.decode('utf-16-be')
        return name.decode('ascii').removesuffix(';1').rstrip('.')

    def walk(self, record, path):
        start, size, directory, _ = record
        assert directory and size % BLOCK == 0
        assert start not in self.directories
        self.directories[start] = path
        offset = start
        identifiers = []
        while offset < start + size:
            length = self.data[offset]
            if not length:
                end = min((offset // BLOCK + 1) * BLOCK, start + size)
                assert not any(self.data[offset:end])
                offset = end
                continue
            item = self.record(offset)
            extent, count, is_dir, name = item
            offset += length
            if name in (b'\0', b'\1'):
                continue
            identifiers.append(name)
            if not self.joliet:
                assert re.fullmatch(rb'[A-Z0-9_]{1,8}' if is_dir else
                                    rb'[A-Z0-9_]{1,8}\.[A-Z0-9_]{0,3};1', name)
            child = path + self.decode(name)
            if is_dir:
                self.walk(item, child + '/')
            else:
                assert child not in self.files
                self.files[child] = self.data[extent:extent + count]
                tail = (extent + count + BLOCK - 1) // BLOCK * BLOCK
                assert not any(self.data[extent + count:tail])
        assert identifiers == sorted(identifiers)

    def check_paths(self):
        d = self.descriptor
        size = self.both(d + 132, 4)
        tables = []
        for field, endian in ((140, 'little'), (148, 'big')):
            start = int.from_bytes(self.data[d + field:d + field + 4], endian) * BLOCK
            offset = start
            entries = []
            while offset < start + size:
                length = self.data[offset]
                assert length
                extent = int.from_bytes(self.data[offset + 2:offset + 6], endian) * BLOCK
                parent = int.from_bytes(self.data[offset + 6:offset + 8], endian)
                name = self.data[offset + 8:offset + 8 + length]
                assert extent in self.directories and 1 <= parent <= len(entries) + 1
                entries.append((extent, parent, name))
                offset += 8 + length + length % 2
            assert offset == start + size
            tables.append(entries)
        assert tables[0] == tables[1]
        # Parents appear before children; within one parent names are sorted.
        keys = [(parent, name) for _, parent, name in tables[0][1:]]
        assert keys == sorted(keys)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', '--driver', dest='driver', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='skopjemu-folder-cd-') as temporary:
        root = Path(temporary)
        source = root / 'source'
        source.mkdir()
        expected = {'README.TXT': b'legacy names\n', 'Macedonia music ♫.txt': b'Unicode\n',
                    'empty': b'', 'plain.': b'trailing dot', 'plain': b'no dot', 'many blocks.bin': bytes(range(256)) * 65}
        for directory in ['Z', 'a', 'long directory', 'a/Z', 'a/aa']:
            (source / directory).mkdir()
            expected[directory + '/note.txt'] = directory.encode()
        for name, content in expected.items():
            (source / name).write_bytes(content)
        # Enough mixed name lengths to cross several directory blocks.
        for index in range(130):
            name = f'entry {index:03d}' + 'x' * (index % 35) + '.txt'
            expected[name] = str(index).encode()
            (source / name).write_bytes(expected[name])
        output = root / 'disc.iso'
        with subprocess.Popen([args.driver, source, output, 'cd'], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            assert select.select([process.stdout], [], [], 30)[0]
            assert process.stdout.readline() == b'READY\n'
            (source / 'README.TXT').write_text('host changes after preparation')
            stdout, stderr = process.communicate(b'1', timeout=60)
            assert process.returncode == 0, (stdout, stderr)
        data = output.read_bytes()
        primary, joliet = Disc(data, False), Disc(data, True)
        assert joliet.files == expected
        assert sorted(primary.files.values()) == sorted(expected.values())
        for invalid in ['emoji 😀', 'a' * 65, 'bad:name']:
            path = source / invalid
            path.write_text('invalid Joliet name')
            result = subprocess.run([args.driver, source, root / 'invalid.iso', 'cd'],
                                    input=b'1', capture_output=True, timeout=30)
            assert result.returncode != 0, invalid
            assert not (root / 'invalid.iso').exists()
            path.unlink()
    print('folder CD: primary/Joliet trees, path tables, aliases, contents, isolation and limits passed')


if __name__ == '__main__':
    main()
