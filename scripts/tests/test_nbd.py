#!/usr/bin/env python3
"""Black-box tests of Skopjemu's NBD server (src/services/nbd).

The client below is written from NetworkBlockDevice doc/proto.md, separately
from the server's codec, and drives the nbd-server-driver test program, which
serves an image through the production storage worker. skopjemu-img creates
the QCOW2 and VHDX images and converts results back to raw for comparison.
"""
import argparse
import os
import socket
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

NBDMAGIC = 0x4E42444D41474943
IHAVEOPT = 0x49484156454F5054
OPTION_REPLY_MAGIC = 0x3E889045565A9
CLIENT_FIXED_NEWSTYLE = 1
CLIENT_NO_ZEROES = 2
OPT_EXPORT_NAME, OPT_ABORT, OPT_LIST, OPT_INFO, OPT_GO, OPT_STRUCTURED_REPLY = 1, 2, 3, 6, 7, 8
REP_ACK, REP_SERVER, REP_INFO = 1, 2, 3
REP_ERR_UNSUP = (1 << 31) + 1
REP_ERR_UNKNOWN = (1 << 31) + 6
INFO_EXPORT, INFO_BLOCK_SIZE = 0, 3
REQUEST_MAGIC = 0x25609513
SIMPLE_REPLY_MAGIC = 0x67446698
CMD_READ, CMD_WRITE, CMD_DISC, CMD_FLUSH, CMD_TRIM = 0, 1, 2, 3, 4
CMD_FLAG_FUA = 1
FLAG_READ_ONLY = 1 << 1
EPERM, EIO, EINVAL, ENOSPC, ENOTSUP = 1, 5, 22, 28, 95
MIB = 1024 * 1024

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--driver", type=Path, required=True)
parser.add_argument("--image-tool", type=Path, required=True)
args = parser.parse_args()


def passed(name):
    print(f"{name} PASS", flush=True)


class Client:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(20)
        self.socket.connect(str(path))
        magic, option, flags = struct.unpack(">QQH", self.receive(18))
        assert magic == NBDMAGIC and option == IHAVEOPT and flags & 1, (hex(magic), hex(option), flags)
        self.socket.sendall(struct.pack(">I", CLIENT_FIXED_NEWSTYLE | CLIENT_NO_ZEROES))
        self.cookie = 0

    def receive(self, count):
        data = bytearray()
        while len(data) < count:
            chunk = self.socket.recv(count - len(data))
            if not chunk:
                raise EOFError("server closed the connection")
            data += chunk
        return bytes(data)

    def option(self, option, data=b""):
        self.socket.sendall(struct.pack(">QII", IHAVEOPT, option, len(data)) + data)

    def option_reply(self):
        magic, option, kind, length = struct.unpack(">QIII", self.receive(20))
        assert magic == OPTION_REPLY_MAGIC, hex(magic)
        return option, kind, self.receive(length)

    def go(self, name, option=OPT_GO, block_size=True):
        requests = [INFO_BLOCK_SIZE] if block_size else []
        data = struct.pack(">I", len(name)) + name + struct.pack(">H", len(requests))
        data += b"".join(struct.pack(">H", request) for request in requests)
        self.option(option, data)
        info = {}
        while True:
            _, kind, payload = self.option_reply()
            if kind == REP_ACK:
                return info
            if kind != REP_INFO:
                return kind
            info_type = struct.unpack(">H", payload[:2])[0]
            if info_type == INFO_EXPORT:
                info["size"], info["flags"] = struct.unpack(">QH", payload[2:12])
            elif info_type == INFO_BLOCK_SIZE:
                info["block"] = struct.unpack(">III", payload[2:14])

    def request(self, command, offset=0, length=0, data=b"", flags=0):
        self.cookie += 1
        header = struct.pack(">IHHQQI", REQUEST_MAGIC, flags, command, self.cookie, offset, length)
        self.socket.sendall(header + data)
        if command == CMD_DISC:
            return 0, b""
        magic, error, cookie = struct.unpack(">IIQ", self.receive(16))
        assert magic == SIMPLE_REPLY_MAGIC and cookie == self.cookie, (hex(magic), cookie, self.cookie)
        payload = self.receive(length) if command == CMD_READ and error == 0 else b""
        return error, payload

    def read(self, offset, length):
        error, data = self.request(CMD_READ, offset, length)
        assert error == 0, error
        return data

    def write(self, offset, data, fua=False):
        error, _ = self.request(CMD_WRITE, offset, len(data), data, CMD_FLAG_FUA if fua else 0)
        return error

    def close(self):
        self.socket.close()


class Server:
    def __init__(self, directory, image, mode, image_format="auto", export=b"disk0"):
        self.path = Path(directory) / "nbd.sock"
        self.process = subprocess.Popen([str(args.driver), str(self.path), str(image), mode, image_format, export.decode()],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = self.process.stdout.readline()
        assert line == b"READY\n", (line, self.process.stderr.read())
        self.export = export

    def connect(self):
        return Client(self.path)

    def stop(self):
        self.process.stdin.close()
        out, err = self.process.communicate(timeout=30)
        assert self.process.returncode == 0, (out, err)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        return out


def pattern(size, seed):
    return bytes((index * 31 + seed) & 0xFF for index in range(size))


def negotiation(directory):
    image = Path(directory) / "base.raw"
    image.write_bytes(pattern(4 * MIB, 7))
    server = Server(directory, image, "ro")
    try:
        client = server.connect()
        # Structured replies are declined; simple replies continue.
        client.option(OPT_STRUCTURED_REPLY)
        assert client.option_reply()[1] == REP_ERR_UNSUP
        client.option(OPT_LIST)
        option, kind, payload = client.option_reply()
        assert kind == REP_SERVER and payload == struct.pack(">I", 5) + b"disk0", payload
        assert client.option_reply()[1] == REP_ACK
        assert client.go(b"other", OPT_INFO) == REP_ERR_UNKNOWN
        info = client.go(b"disk0", OPT_INFO)
        assert info["size"] == 4 * MIB and info["flags"] & FLAG_READ_ONLY, info
        assert info["block"] == (512, 512, 32 * MIB), info
        client.go(b"disk0")
        assert client.read(0, 4096) == pattern(4 * MIB, 7)[:4096]
        assert client.write(0, b"x" * 512) == EPERM
        assert client.read(4 * MIB - 512, 512) == pattern(4 * MIB, 7)[-512:]
        error, _ = client.request(CMD_READ, 4 * MIB - 512, 1024)
        assert error == EINVAL, error
        error, _ = client.request(CMD_TRIM, 0, 512)
        assert error == ENOTSUP, error
        error, _ = client.request(CMD_READ, 0, 64 * MIB)
        assert error == EINVAL, error
        client.request(CMD_DISC)
        client.close()
        # A later connection is served after the first one ends (VZ reconnects).
        second = server.connect()
        second.option(OPT_EXPORT_NAME, b"disk0")
        size, flags = struct.unpack(">QH", second.receive(10))
        assert size == 4 * MIB and flags & FLAG_READ_ONLY
        assert second.read(MIB, 512) == pattern(4 * MIB, 7)[MIB:MIB + 512]
        second.close()
        # Unknown export via EXPORT_NAME: the server closes the connection.
        third = server.connect()
        third.option(OPT_EXPORT_NAME, b"nope")
        try:
            third.receive(10)
            raise AssertionError("unknown export name must close the connection")
        except (EOFError, ConnectionResetError):
            pass
        third.close()
    finally:
        assert server.stop() == b"SERVED\n"
    passed("negotiation, read-only export, errors and reconnect")


def writable_raw(directory):
    image = Path(directory) / "rw.raw"
    original = pattern(8 * MIB, 3)
    image.write_bytes(original)
    server = Server(directory, image, "rw")
    expected = bytearray(original)
    try:
        client = server.connect()
        info = client.go(b"disk0")
        assert not info["flags"] & FLAG_READ_ONLY
        # Spans several 1 MiB storage requests.
        large = pattern(3 * MIB + 4096, 99)
        assert client.write(MIB - 4096, large, fua=True) == 0
        expected[MIB - 4096:MIB - 4096 + len(large)] = large
        assert client.write(0, b"\xa5" * 512) == 0
        expected[0:512] = b"\xa5" * 512
        assert client.request(CMD_FLUSH)[0] == 0
        assert client.read(MIB - 8192, 3 * MIB + 8192) == bytes(expected[MIB - 8192:4 * MIB])
        assert client.write(8 * MIB, b"z" * 512) == ENOSPC
        client.request(CMD_DISC)
        client.close()
    finally:
        server.stop()
    assert image.read_bytes() == bytes(expected)
    # A persistent export holds the image's exclusive lock.
    holder = Server(directory, image, "rw")
    try:
        competing = subprocess.run([str(args.driver), str(Path(directory) / "other.sock"), str(image), "rw", "auto", "disk0"],
                                   input=b"", capture_output=True, timeout=30)
        assert competing.returncode == 1 and b"in use" in competing.stdout, competing
    finally:
        holder.stop()
    passed("writable raw export, FUA, flush, ENOSPC and image lock")


def container_formats(directory):
    for image_format in ("qcow2", "vhdx"):
        image = Path(directory) / f"disk.{image_format}"
        created = subprocess.run([str(args.image_tool), "create", "-f", image_format, str(image), "16M"],
                                 capture_output=True, timeout=60)
        assert created.returncode == 0, created.stderr
        server = Server(directory, image, "rw", image_format)
        data = pattern(2 * MIB, 11)
        try:
            client = server.connect()
            info = client.go(b"disk0")
            assert info["size"] == 16 * MIB, info
            assert client.write(5 * MIB, data, fua=True) == 0
            assert client.read(5 * MIB, len(data)) == data
            assert client.read(0, 4096) == bytes(4096)
            client.request(CMD_DISC)
            client.close()
        finally:
            server.stop()
        raw = Path(directory) / f"{image_format}.raw"
        converted = subprocess.run([str(args.image_tool), "convert", "-O", "raw", str(image), str(raw)],
                                   capture_output=True, timeout=60)
        assert converted.returncode == 0, converted.stderr
        contents = raw.read_bytes()
        assert contents[5 * MIB:7 * MIB] == data and contents[:5 * MIB] == bytes(5 * MIB)
    passed("QCOW2 and VHDX exports through the storage stack")


def ephemeral(directory):
    image = Path(directory) / "base.raw"
    original = pattern(2 * MIB, 5)
    image.write_bytes(original)
    server = Server(directory, image, "temp")
    try:
        client = server.connect()
        info = client.go(b"disk0")
        assert not info["flags"] & FLAG_READ_ONLY
        assert client.write(4096, b"E" * 4096) == 0
        client.close()
        # The overlay outlives a client reconnect, as VZ reconnects mid-run.
        again = server.connect()
        again.go(b"disk0")
        assert again.read(4096, 4096) == b"E" * 4096
        again.close()
    finally:
        server.stop()
    assert image.read_bytes() == original, "an ephemeral export must leave its base unchanged"
    passed("ephemeral overlay survives reconnects and leaves the base unchanged")


def main():
    with tempfile.TemporaryDirectory(prefix="nbd-") as directory:
        negotiation(directory)
    with tempfile.TemporaryDirectory(prefix="nbd-") as directory:
        writable_raw(directory)
    with tempfile.TemporaryDirectory(prefix="nbd-") as directory:
        container_formats(directory)
    with tempfile.TemporaryDirectory(prefix="nbd-") as directory:
        ephemeral(directory)
    return 0


if __name__ == "__main__":
    sys.exit(main())
