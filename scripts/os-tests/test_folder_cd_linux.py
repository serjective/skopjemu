#!/usr/bin/env python3
"""Real PC Linux ISO/Joliet mounts and ISO/folder replacement (Release only)."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

import script_paths  # noqa: F401
from monitor import Client, MonitorError
from test_linux import Guest

BOOT_SECONDS = 600
PROMPT = b'folder-drive# '


def issue(guest, command):
    start = len(guest.stdout)
    guest.send(command.encode() + b'\n')
    guest.expect(PROMPT, start=start, timeout=120)
    return bytes(guest.stdout[start:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    parser.add_argument('--fixture', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--backend', choices=('interp', 'jit'), default='jit')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    record = {'passed': False}
    with tempfile.TemporaryDirectory(prefix='sk-folder-cd-') as temporary:
        root = Path(temporary)
        folder = root / 'folder'
        folder.mkdir()
        payload = bytes(range(256)) * 37
        (folder / 'Macedonia music ♫.bin').write_bytes(payload)
        (folder / 'marker.txt').write_text('ORIGINAL_FOLDER\n')
        iso_source = root / 'iso-source'
        iso_source.mkdir()
        (iso_source / 'marker.txt').write_text('EXTERNAL_ISO\n')
        iso = root / 'external.iso'
        subprocess.run(['hdiutil', 'makehybrid', '-iso', '-joliet', '-o', str(iso), str(iso_source)],
                       check=True, capture_output=True)
        monitor = root / 'control'
        command = [str(args.binary.resolve()), '--kernel', str((args.fixture / 'kernel').resolve()),
                   '--initrd', str((args.fixture / 'init.cpio').resolve()), '--folder-drive', str(folder),
                   '--folder-media', 'cdrom', '--monitor-dir', str(monitor), '--backend', args.backend,
                   '--append', 'console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200n8 nokaslr',
                   '--timeout-ms', str(BOOT_SECONDS * 4000)]
        record['command'] = command
        guest = Guest(command)
        client = None
        try:
            guest.expect(b'FOLDER_DRIVE_READY', timeout=BOOT_SECONDS)
            guest.expect(PROMPT, timeout=30)
            client = Client(monitor)
            report = issue(guest, "sha256sum '/mnt/Macedonia music ♫.bin'; cat /mnt/marker.txt; "
                           "if touch /mnt/rejected; then echo WRITE_BAD; else echo WRITE_REJECTED; fi")
            assert hashlib.sha256(payload).hexdigest().encode() in report, report
            assert b'ORIGINAL_FOLDER\r\n' in report and b'WRITE_REJECTED\r\n' in report
            (folder / 'marker.txt').write_text('REFRESHED_FOLDER\n')
            assert b'ORIGINAL_FOLDER\r\n' in issue(guest, 'cat /mnt/marker.txt')
            issue(guest, 'umount /mnt')
            for path, kind, marker in ((iso, 'image', b'EXTERNAL_ISO'),
                                       (folder, 'folder', b'REFRESHED_FOLDER'),
                                       (iso, 'image', b'EXTERNAL_ISO')):
                client.request({'command': 'cdrom.replace', 'source': kind, 'path': str(path)})
                report = issue(guest, 'mount -t iso9660 -o ro,iocharset=utf8 /dev/sr0 /mnt; cat /mnt/marker.txt')
                assert marker + b'\r\n' in report, report
                issue(guest, 'umount /mnt')
            try:
                client.request({'command': 'cdrom.replace', 'source': 'image', 'path': str(root / 'missing.iso')})
            except MonitorError:
                pass
            else:
                raise AssertionError('missing ISO was accepted')
            assert client.request({'command': 'cdrom.status'})['cdrom']['source']['path'] == str(iso)
            client.request({'command': 'cdrom.eject'})
            assert not client.request({'command': 'cdrom.status'})['cdrom']['loaded']
            client.request({'command': 'cdrom.insert', 'source': 'folder', 'path': str(folder)})
            start = len(guest.stdout)
            guest.send(b'reboot -f\n')
            guest.expect(b'FOLDER_DRIVE_READY', start=start, timeout=BOOT_SECONDS)
            guest.expect(PROMPT, start=start, timeout=30)
            assert b'REFRESHED_FOLDER\r\n' in issue(guest, 'cat /mnt/marker.txt')
            guest.send(b'poweroff -f\n')
            guest.finish()
            record['passed'] = True
        finally:
            if client:
                client.socket.close()
            guest.close()
            (args.output / 'serial.log').write_bytes(guest.stdout)
            (args.output / 'stderr.log').write_bytes(guest.stderr)
            (args.output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print('Linux folder CD: Joliet contents, read-only mount, source isolation, ISO/folder swaps and reboot passed')


if __name__ == '__main__':
    main()
