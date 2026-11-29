#!/usr/bin/env python3
"""Independent FUSE wire and host-file acceptance; uses private temporary exports."""
import argparse
import errno
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
TIMEOUT_SECONDS = 35
FUSE_HEADER = struct.Struct('<IIQQIIII')
FUSE_REPLY = struct.Struct('<IiQ')
MAX_REPLY = 1024 * 1024 + 4096
# Linux asm-generic errno values differ from the macOS test host.
LINUX_ESTALE = 116
LINUX_ELOOP = 40


class Driver:
    def __init__(self, binary, path, writable=True):
        self.process = subprocess.Popen([str(binary), str(path), 'rw' if writable else 'ro'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.unique = 0
        reply = self.request(26, body=struct.pack('<IIII', 7, 40, 0, 0xffffffff))
        assert struct.unpack_from('<II', reply) == (7, 31)
        assert struct.unpack_from('<I', reply, 12)[0] == (1 << 5) | (1 << 22)
        assert len(reply) == 64

    def read(self, count):
        result = bytearray()
        while len(result) < count:
            assert select.select([self.process.stdout], [], [], TIMEOUT_SECONDS)[0], 'worker timeout'
            data = os.read(self.process.stdout.fileno(), count - len(result))
            assert data, f'worker exited: {self.process.poll()} {self.process.stderr.read()!r}'
            result += data
        return bytes(result)

    def request(self, opcode, node=1, body=b'', error=0, capacity=MAX_REPLY):
        self.unique += 1
        message = FUSE_HEADER.pack(FUSE_HEADER.size + len(body), opcode, self.unique, node, 1000, 1000, 1, 0) + body
        self.process.stdin.write(struct.pack('<II', len(message), capacity) + message)
        self.process.stdin.flush()
        length, = struct.unpack('<I', self.read(4))
        if opcode == 2:
            assert length == 0
            return b''
        reply = self.read(length)
        size, failure, unique = FUSE_REPLY.unpack_from(reply)
        assert (size, failure, unique) == (length, -error, self.unique), (opcode, size, failure, unique, error)
        return reply[FUSE_REPLY.size:]

    def lookup(self, name, parent=1, error=0):
        result = self.request(1, parent, os.fsencode(name) + b'\0', error=error)
        return struct.unpack_from('<Q', result)[0] if not error else None

    def open(self, node, flags=os.O_RDWR):
        # Wire flags are Linux values; callers pass only access mode here.
        result = self.request(14, node, struct.pack('<II', flags, 0))
        handle, flags, _ = struct.unpack('<QII', result)
        assert flags == 1  # FOPEN_DIRECT_IO
        return handle

    def create(self, name):
        result = self.request(35, body=struct.pack('<IIII', 2 | 64 | 128, 0o100644, 0, 0) + os.fsencode(name) + b'\0')
        return struct.unpack_from('<Q', result)[0], struct.unpack_from('<Q', result, 128)[0]

    def io(self, opcode, node, handle, *, offset=0, count=0, data=b'', error=0):
        body = struct.pack('<QQIIQII', handle, offset, len(data) if opcode == 16 else count, 0, 0, 0, 0)
        return self.request(opcode, node, body + data, error=error)

    def release(self, node, handle, directory=False):
        self.request(29 if directory else 18, node, struct.pack('<QIIQ', handle, 0, 0, 0))

    def reset(self):
        self.process.stdin.write(struct.pack('<II', 0, 0))
        self.process.stdin.flush()
        assert self.read(4) == bytes(4)
        self.request(26, body=struct.pack('<IIII', 7, 40, 0, 0xffffffff))

    def close(self):
        self.process.stdin.close()
        assert self.process.wait(timeout=TIMEOUT_SECONDS) == 0, self.process.stderr.read()
        assert self.process.stderr.read() == b''


def exercise(binary, root):
    export = root / 'export'
    export.mkdir()
    (export / 'seed').write_bytes(b'host original')
    (root / 'outside').write_bytes(b'outside unchanged')
    (export / 'outside-link').symlink_to('../outside')
    os.mkfifo(export / 'fifo')
    driver = Driver(binary, export)
    seed = driver.lookup('seed')
    handle = driver.open(seed)
    assert driver.io(15, seed, handle, count=100) == b'host original'
    (export / 'seed').write_bytes(b'host replaced bytes')
    assert driver.io(15, seed, handle, count=100) == b'host replaced bytes'
    assert driver.io(15, seed, handle, offset=200, count=100) == b''
    # Rename keeps an open handle and subsequent opens attached to the inode.
    driver.request(12, body=struct.pack('<Q', 1) + b'seed\0renamed\0')
    second = driver.open(seed)
    driver.release(seed, second)
    driver.request(10, body=b'renamed\0')
    driver.request(2, seed, struct.pack('<Q', 1))
    assert driver.io(15, seed, handle, count=100) == b'host replaced bytes'
    driver.release(seed, handle)
    driver.request(3, seed, bytes(16), error=LINUX_ESTALE)
    node, handle = driver.create('written')
    data = bytes(range(256)) * 4096  # Maximum one-MiB payload, independent of implementation.
    assert struct.unpack('<II', driver.io(16, node, handle, data=data)) == (len(data), 0)
    assert driver.io(15, node, handle, count=len(data)) == data
    driver.request(20, node, struct.pack('<QII', handle, 0, 0))
    assert (export / 'written').read_bytes() == data
    driver.release(node, handle)
    # Metadata: size, mode, explicit mtime; all offsets come from fuse_setattr_in.
    change = bytearray(88)
    struct.pack_into('<I', change, 0, 1 | 8 | 32)
    struct.pack_into('<Q', change, 16, 7)
    struct.pack_into('<Q', change, 40, 1234567890)
    struct.pack_into('<I', change, 68, 0o600)
    driver.request(4, node, change)
    assert (export / 'written').read_bytes() == data[:7]
    assert (export / 'written').stat().st_mode & 0o777 == 0o600
    assert int((export / 'written').stat().st_mtime) == 1234567890
    append_node, append_handle = driver.create('append')
    driver.io(16, append_node, append_handle, data=b'first')
    driver.release(append_node, append_handle)
    append_handle = driver.open(append_node, flags=1 | 1024)  # Linux O_WRONLY | O_APPEND.
    driver.io(16, append_node, append_handle, offset=0, data=b'-last')
    # FUSE_RELEASE_FLUSH requests a sync even without a preceding FLUSH call.
    driver.request(18, append_node, struct.pack('<QIIQ', append_handle, 0, 1, 0))
    assert (export / 'append').read_bytes() == b'first-last'
    created = driver.request(9, body=struct.pack('<II', 0o755, 0) + b'directory\0')
    child, = struct.unpack_from('<Q', created)
    opened = driver.request(27, child, struct.pack('<II', 65536, 0))
    child_handle, = struct.unpack_from('<Q', opened)
    entries = driver.io(28, child, child_handle, count=4096)
    cursor, identities = 0, {}
    while cursor < len(entries):
        inode, _, size, _ = struct.unpack_from('<QQII', entries, cursor)
        identities[entries[cursor + 24:cursor + 24 + size]] = inode
        cursor += (24 + size + 7) & ~7
    assert identities[b'.'] == child and identities[b'..'] == 0
    driver.release(child, child_handle, directory=True)
    driver.request(11, body=b'directory\0')
    driver.request(6, body=b'inside-link\0written\0')
    inside = driver.lookup('inside-link')
    assert driver.request(5, inside) == b'written'
    outside = driver.lookup('outside-link')
    assert driver.request(5, outside) == b'../outside'
    driver.request(14, outside, struct.pack('<II', 2, 0), error=LINUX_ELOOP)
    for name in ('..', '.', '../outside', '/outside'):
        driver.lookup(name, error=errno.EINVAL)
    driver.lookup('fifo', error=errno.EACCES)
    # A host replacement after LOOKUP cannot redirect OPEN/TRUNCATE elsewhere.
    (export / 'replace-me').write_bytes(b'original inode')
    replaced = driver.lookup('replace-me')
    (export / 'replace-me').unlink()
    (export / 'replace-me').symlink_to('../outside')
    driver.request(14, replaced, struct.pack('<II', 2 | 512, 0), error=LINUX_ELOOP)
    (export / 'replace-me').unlink()
    (export / 'replace-me').write_bytes(b'different inode')
    driver.request(14, replaced, struct.pack('<II', 2 | 512, 0), error=LINUX_ESTALE)
    assert (export / 'replace-me').read_bytes() == b'different inode'
    # Handle exhaustion is explicit and releasing a slot restores capacity.
    opened = [driver.open(node) for _ in range(256)]
    driver.request(14, node, struct.pack('<II', 2, 0), error=errno.EMFILE)
    driver.release(node, opened.pop())
    opened.append(driver.open(node))
    for handle in opened:
        driver.release(node, handle)
    assert (root / 'outside').read_bytes() == b'outside unchanged'
    # Multiple READDIR buffers and exact continuation cookies, without LOOKUPs.
    for index in range(300):
        (export / f'entry-{index:04}').touch()
    opened = driver.request(27, body=struct.pack('<II', 65536, 0))
    directory, = struct.unpack_from('<Q', opened)
    names, offset = set(), 0
    for _ in range(200):
        response = driver.io(28, 1, directory, offset=offset, count=256)
        if not response:
            break
        cursor = 0
        while cursor < len(response):
            _, offset, size, _ = struct.unpack_from('<QQII', response, cursor)
            names.add(response[cursor + 24:cursor + 24 + size])
            cursor += (24 + size + 7) & ~7
    else:
        raise AssertionError('directory did not reach EOF')
    assert all(f'entry-{index:04}'.encode() in names for index in range(300))
    assert b'fifo' not in names
    driver.release(1, directory, directory=True)
    driver.request(17)
    driver.reset()
    driver.request(3, node, bytes(16), error=LINUX_ESTALE)
    assert driver.lookup('written') > node
    driver.close()
    readonly = Driver(binary, export, writable=False)
    node = readonly.lookup('written')
    handle = readonly.open(node, flags=0)
    readonly.request(14, node, struct.pack('<II', 2, 0), error=errno.EROFS)
    readonly.io(16, node, handle, data=b'bad', error=errno.EROFS)
    readonly.request(4, node, bytes(88), error=errno.EROFS)
    readonly.request(10, body=b'written\0', error=errno.EROFS)
    readonly.request(35, body=struct.pack('<IIII', 66, 0o644, 0, 0) + b'new\0', error=errno.EROFS)
    readonly.release(node, handle)
    readonly.close()
    assert (export / 'written').read_bytes() == data[:7]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='shared-fs-', dir=ROOT / 'build') as temporary:
        exercise(args.binary.resolve(), Path(temporary))
        inode_exhaustion(args.binary.resolve(), Path(temporary))
    print('virtio-fs host and independent FUSE acceptance passed')


def inode_exhaustion(binary, root):
    # The 4096-node cap includes the pinned root. Retain lookups until FORGET
    # and final RELEASE restore a slot.
    export = root / 'inodes'
    export.mkdir()
    for index in range(4096):
        (export / str(index)).write_bytes(b'pinned content')
    driver = Driver(binary, export)
    try:
        nodes = [driver.lookup(str(index)) for index in range(4095)]
        driver.lookup('4095', error=errno.ENFILE)
        handle = driver.open(nodes[0])
        driver.request(2, nodes[0], struct.pack('<Q', 1))
        driver.lookup('4095', error=errno.ENFILE)  # Open handle still owns the inode.
        assert driver.io(15, nodes[0], handle, count=100) == b'pinned content'
        driver.release(nodes[0], handle)
        replacement = driver.lookup('4095')
        assert replacement > nodes[-1]  # Recycled storage never recycles identity.
        driver.request(3, nodes[0], bytes(16), error=LINUX_ESTALE)
        driver.reset()
        assert driver.lookup('0') > replacement
        driver.close()
    finally:
        if driver.process.poll() is None:
            driver.process.kill()
            driver.process.wait()


if __name__ == '__main__':
    main()
