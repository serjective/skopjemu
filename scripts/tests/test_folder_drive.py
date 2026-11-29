#!/usr/bin/env python3
"""Decode production folder snapshots independently; exercise host failure policy."""
import argparse
import os
from pathlib import Path
import select
import shutil
import struct
import subprocess
import tempfile
import threading
import time

SECTOR = 512  # ATA logical sector and on-disk BPB sector size.


class FatReader:
    def __init__(self, image):
        self.image = image
        self.u16 = lambda at: struct.unpack_from('<H', image, at)[0]
        self.u32 = lambda at: struct.unpack_from('<I', image, at)[0]
        assert image[510:512] == b'\x55\xaa'
        assert image[446] == 0 and image[450] in (4, 6)
        start, sectors = self.u32(454), self.u32(458)
        assert (start + sectors) * SECTOR <= len(image)
        assert not any(image[(start + sectors) * SECTOR:])
        boot = start * SECTOR
        assert self.u16(boot + 11) == SECTOR and image[boot + 16] == 2
        self.cluster_bytes = image[boot + 13] * SECTOR
        fat_bytes = self.u16(boot + 22) * SECTOR
        fat_start = boot + self.u16(boot + 14) * SECTOR
        self.fat = image[fat_start:fat_start + fat_bytes]
        assert self.fat == image[fat_start + fat_bytes:fat_start + 2 * fat_bytes]
        assert self.fat[:4] == b'\xf8\xff\xff\xff'
        self.root = fat_start + 2 * fat_bytes
        self.root_bytes = self.u16(boot + 17) * 32
        self.data = self.root + self.root_bytes
        clusters = ((start + sectors) * SECTOR - self.data) // self.cluster_bytes
        assert 4085 <= clusters < 65525
        assert (self.u16(boot + 19) or self.u32(boot + 32)) == sectors
        assert image[boot + 510:boot + 512] == b'\x55\xaa'
        self.used = set()
        self.files = {}
        self.aliases = {}

    def chain(self, cluster):
        output = bytearray()
        while cluster:
            assert 2 <= cluster < 0xfff0 and cluster not in self.used
            self.used.add(cluster)
            at = self.data + (cluster - 2) * self.cluster_bytes
            output += self.image[at:at + self.cluster_bytes]
            cluster = struct.unpack_from('<H', self.fat, cluster * 2)[0]
            if cluster >= 0xfff8:
                break
        return bytes(output)

    def walk(self, data=None, prefix=''):
        if data is None:
            data = self.image[self.root:self.root + self.root_bytes]
        long = []
        for at in range(0, len(data), 32):
            entry = data[at:at + 32]
            if not entry[0]:
                assert not any(data[at:])  # Directory padding is zero.
                break
            if entry[11] == 15:
                long.append(entry)
                continue
            alias = entry[:8].decode().rstrip()
            extension = entry[8:11].decode().rstrip()
            if extension:
                alias += '.' + extension
            if alias in ('.', '..'):
                continue
            checksum = 0
            for byte in entry[:11]:
                checksum = (((checksum >> 1) | (checksum << 7)) + byte) & 255
            assert long and long[0][0] == (len(long) | 64)
            assert [part[0] & 31 for part in long] == list(range(len(long), 0, -1))
            assert all(part[13] == checksum and part[12] == 0 and part[26:28] == b'\0\0' for part in long)
            units = b''.join(part[1:11] + part[14:26] + part[28:32] for part in reversed(long))
            name = units.decode('utf-16le').split('\0', 1)[0].rstrip('\uffff')
            long = []
            path = prefix + name
            self.aliases[path] = alias
            cluster = struct.unpack_from('<H', entry, 26)[0]
            size = struct.unpack_from('<I', entry, 28)[0]
            content = self.chain(cluster)
            if entry[11] & 16:
                assert size == 0
                self.walk(content, path + '/')
            else:
                assert entry[11] & 1
                assert len(content) >= size and not any(content[size:])
                self.files[path] = content[:size]
        return self.files


def snapshot(binary, source, output, *, mutate=None, env=None):
    process = subprocess.Popen([str(binary), str(source), str(output)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        assert select.select([process.stdout], [], [], 30)[0], 'snapshot did not reach gate'
        ready = process.stdout.readline()
        assert ready == b'READY\n', (ready, process.stderr.read().decode())
        if mutate:
            mutate()
        stdout, stderr = process.communicate(b'1', timeout=60)
        assert process.returncode == 0, (stdout, stderr)
        return output.read_bytes()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def rejected(binary, source, output, expected, *, env=None):
    result = subprocess.run([str(binary), str(source), str(output)], input=b'1', capture_output=True,
                            timeout=30, env=env)
    assert result.returncode != 0 and expected in result.stderr, result
    assert not output.exists()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory(prefix='folder-drive-test-') as temporary:
        root = Path(temporary)
        source = root / 'source'
        source.mkdir()
        private = root / 'private'
        private.mkdir()
        env = dict(os.environ, TMPDIR=str(private))
        payloads = {'HELLO.TXT': b'hello\r\n', 'empty': b'',
                    'Long name.txt': bytes(range(256)) * 300,
                    'LONGNA~1.TXT': b'reserved', 'Macedonia 😀.txt': b'unicode',
                    # APFS permits more than 255 UTF-8 bytes. FAT's bound is
                    # 255 UTF-16 units, so this 256-byte name remains valid.
                    'ж' * 128: b'multibyte filename',
                    '1234567890123': b'exact LFN boundary',
                    'nested/child.bin': bytes(range(255)),
                    '.hidden': b'included'}
        for name, payload in payloads.items():
            path = source / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(payload)
        (source / 'empty directory').mkdir()
        # Root selection may resolve through a symlink; descendants may not.
        link = root / 'selected'
        link.symlink_to(source, target_is_directory=True)
        def mutate():
            assert not list(private.iterdir()), 'snapshot temporary file retained a name'
            shutil.rmtree(source)
        image = snapshot(binary, link, root / 'snapshot.raw', mutate=mutate, env=env)
        reader = FatReader(image)
        assert reader.walk() == payloads
        assert reader.aliases['LONGNA~1.TXT'] == 'LONGNA~1.TXT'
        assert reader.aliases['Long name.txt'] != 'LONGNA~1.TXT'
        assert not list(private.iterdir())

        source.mkdir()
        empty = FatReader(snapshot(binary, source, root / 'empty.raw', env=env))
        assert empty.walk() == {}
        output = root / 'rejected.raw'
        for kind in ('symlink', 'dangling', 'fifo', 'illegal', 'oversize', 'rootfull', 'deep'):
            shutil.rmtree(source)
            source.mkdir()
            if kind in ('symlink', 'dangling'):
                (source / 'escape').symlink_to(root if kind == 'symlink' else root / 'missing')
                expected = b'symlinks'
            elif kind == 'fifo':
                os.mkfifo(source / 'pipe')
                expected = b'only regular'
            elif kind == 'illegal':
                (source / 'bad:name').touch()
                expected = b'character'
            elif kind == 'oversize':
                with (source / 'large').open('wb') as file:
                    file.truncate(2 * 1024**3)
                expected = b'capacity'
            elif kind == 'rootfull':
                for index in range(257):
                    (source / str(index)).touch()
                expected = b'root directory'
            else:
                directory = source
                for _ in range(65):
                    directory /= 'd'
                    directory.mkdir()
                expected = b'depth'
            rejected(binary, source, output, expected, env=env)
            assert not list(private.iterdir())
        shutil.rmtree(source)
        source.mkdir()
        (source / 'file').write_bytes(b'data')
        rejected(binary, source, output, b'temporary', env=dict(env, TMPDIR=str(source / 'file')))
        rejected(binary, source / 'file', output, b'could not open folder')
        rejected(binary, root / 'missing', output, b'could not open folder')
        if os.geteuid() != 0:
            (source / 'file').chmod(0)
            try:
                rejected(binary, source, output, b'could not open source')
            finally:
                (source / 'file').chmod(0o600)
        # Ordinary concurrent writes must fail preparation, rather than quietly
        # publishing a mixed source. Continuous metadata changes cover both scan
        # and copy; stop the writer regardless of the result.
        changing = source / 'changing'
        changing.write_bytes(b'x' * (8 * 1024**2))
        stop = threading.Event()
        def writer():
            while not stop.wait(0.0005):
                os.utime(changing, ns=(time.time_ns(), time.time_ns()))
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            rejected(binary, source, output, b'changed', env=env)
        finally:
            stop.set()
            thread.join()
    print('Folder-drive snapshots: independent FAT decode, Unicode/aliases, isolation, read-only/reset, confinement, limits and failures passed')


if __name__ == '__main__':
    main()
