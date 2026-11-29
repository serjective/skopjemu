#!/usr/bin/env python3
"""Release SeaBIOS/DOS and optional Windows 3.1 folder-drive acceptance.

Only a new private copy of the supplied FAT16 system disk is edited. Existing
AUTOEXEC.BAT storage is reused; guest firmware is always the committed image.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import time

import script_paths  # noqa: F401
from monitor import Client
from test_linux import Guest, ROOT

BOOT_SECONDS = 180
PAYLOAD = b'Skopjemu folder drive: DOS and Windows read this host file.\r\n'


class SystemDisk:
    def __init__(self, data):
        self.data = bytearray(data)
        self.boot = struct.unpack_from('<I', data, 454)[0] * 512
        assert struct.unpack_from('<H', data, self.boot + 11)[0] == 512
        self.cluster_bytes = data[self.boot + 13] * 512
        self.fat = self.boot + struct.unpack_from('<H', data, self.boot + 14)[0] * 512
        self.root = self.fat + data[self.boot + 16] * struct.unpack_from('<H', data, self.boot + 22)[0] * 512
        self.root_bytes = struct.unpack_from('<H', data, self.boot + 17)[0] * 32
        self.start = self.root + self.root_bytes

    def find(self, alias):
        for offset in range(self.root, self.root + self.root_bytes, 32):
            if self.data[offset:offset + 11] == alias:
                return offset
        raise ValueError(f'fixture missing root file {alias!r}')

    def chain(self, entry):
        cluster = struct.unpack_from('<H', self.data, entry + 26)[0]
        seen = set()
        while cluster < 0xfff8:
            assert cluster >= 2 and cluster not in seen
            seen.add(cluster)
            yield self.start + (cluster - 2) * self.cluster_bytes
            cluster = struct.unpack_from('<H', self.data, self.fat + cluster * 2)[0]

    def replace(self, alias, payload):
        entry = self.find(alias)
        chunks = list(self.chain(entry))
        assert len(payload) <= len(chunks) * self.cluster_bytes, 'startup file allocation is too small'
        padded = payload.ljust(len(chunks) * self.cluster_bytes, b'\0')
        for index, offset in enumerate(chunks):
            self.data[offset:offset + self.cluster_bytes] = padded[index * self.cluster_bytes:(index + 1) * self.cluster_bytes]
        struct.pack_into('<I', self.data, entry + 28, len(payload))

    def read(self, alias):
        entry = self.find(alias)
        size = struct.unpack_from('<I', self.data, entry + 28)[0]
        return b''.join(self.data[offset:offset + self.cluster_bytes] for offset in self.chain(entry))[:size]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--disk', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--windows', action='store_true')
    parser.add_argument('--cdrom', action='store_true', help='requires CONFIG.SYS CD driver /D:SKCD and C:\\DOS\\MSCDEX.EXE')
    parser.add_argument('--large', action='store_true', help='place the test file beyond the legacy 504-MiB CHS boundary')
    args = parser.parse_args()
    base = args.output.resolve()
    base.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix='run-', dir=base))
    folder = output / 'host'
    folder.mkdir()
    (folder / 'HELLO.TXT').write_bytes(PAYLOAD)
    if args.large:
        # Bytewise inventory order allocates this before HELLO.TXT. Reading and
        # copying HELLO then exercises translated BIOS CHS beyond 504 MiB.
        with (folder / 'AAAA.BIN').open('wb') as padding:
            padding.truncate(600 * 1024 * 1024)
    disk = SystemDisk(args.disk.read_bytes())
    startup = (b'@echo off\r\npath C:\\DOS;C:\\WINDOWS\r\n'
               b'C:\\DOS\\MODE.COM COM1:9600,N,8,1\r\n'
               b'ver > COM1\r\ndir D:\\ > COM1\r\n'
               b'type D:\\HELLO.TXT > COM1\r\n'
               b'copy D:\\HELLO.TXT C:\\FOLDER.TXT > COM1\r\n'
               b'type C:\\FOLDER.TXT > COM1\r\necho FOLDER_DOS_DONE > COM1\r\n')
    if args.cdrom:
        assert not args.windows and not args.large
        startup = startup.replace(b'ver > COM1', b'C:\\DOS\\MSCDEX.EXE /D:SKCD /L:D > COM1\r\nver > COM1')
    if args.windows:
        startup += b'C:\\WINDOWS\\WIN.COM -s C:\\WINDOWS\\NOTEPAD.EXE D:\\HELLO.TXT\r\n'
    disk.replace(b'AUTOEXECBAT', startup)
    system = output / 'system.img'
    system.write_bytes(disk.data)
    runtime = tempfile.TemporaryDirectory(prefix='sk-folder-', dir='/tmp')
    monitor = Path(runtime.name) / 'monitor'
    command = [str(args.binary.resolve()), '--bios', str(ROOT / 'firmware/seabios/bios-256k.bin'),
               '--vga-bios', str(ROOT / 'firmware/seabios/vgabios-stdvga.bin'),
               '--disk', str(system), '--disk-writable', '--folder-drive', str(folder),
               '--backend', 'jit', '--display', 'headless', '--monitor-dir', str(monitor),
               '--rtc-base', 'localtime', '--timeout-ms', str(BOOT_SECONDS * 2000)]
    if args.cdrom:
        command += ['--folder-media', 'cdrom']
    # Firmware paths come from the committed inventory, never local installations.
    record = {'passed': False, 'command': command,
              'input_sha256': hashlib.sha256(args.disk.read_bytes()).hexdigest()}
    guest = Guest(command)
    client = None
    try:
        guest.expect(b'FOLDER_DOS_DONE', timeout=BOOT_SECONDS)
        assert guest.stdout.count(PAYLOAD.rstrip()) >= 2, guest.stdout
        client = Client(monitor)
        if args.windows:
            # No SMARTDRV in the replacement startup: Save As reaches the disk
            # backend immediately, and orderly host stop drains accepted writes.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                guest.pump(0.1)
            client.request({'command': 'screen.capture', 'path': str(output / 'opened.ppm'), 'cursor': False})
            client.request({'command': 'input.key', 'keys': ['alt', 'f']})
            client.request({'command': 'input.type', 'text': 'a'})
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                guest.pump(0.1)
            client.request({'command': 'screen.capture', 'path': str(output / 'save-dialog.ppm'), 'cursor': False})
            client.request({'command': 'input.type', 'text': 'C:\\WINCOPY.TXT'})
            client.request({'command': 'input.key', 'keys': ['enter']})
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                guest.pump(0.1)
            client.request({'command': 'screen.capture', 'path': str(output / 'saved.ppm'), 'cursor': False})
        client.request({'command': 'quit'})
        guest.finish()
        saved = SystemDisk(system.read_bytes())
        assert saved.read(b'FOLDER  TXT') == PAYLOAD
        if args.windows:
            assert saved.read(b'WINCOPY TXT') == PAYLOAD
        assert (folder / 'HELLO.TXT').read_bytes() == PAYLOAD
        record['passed'] = True
    finally:
        if client:
            client.socket.close()
        guest.close()
        runtime.cleanup()
        (output / 'serial.log').write_bytes(guest.stdout)
        (output / 'stderr.log').write_bytes(guest.stderr)
        (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print('DOS folder read/copy' + (' and Windows 3.1 Notepad open/Save As' if args.windows else '') + ' passed')


if __name__ == '__main__':
    main()
