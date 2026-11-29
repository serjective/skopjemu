#!/usr/bin/env python3
"""Release-only real Linux FAT/IDE acceptance of the production folder-drive flag."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import tempfile

from test_linux import Guest

BOOT_SECONDS = 600  # Release JIT Linux boot deadline; no Debug OS repetition.
PROMPT = b'folder-drive# '


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    record = {'passed': False}
    with tempfile.TemporaryDirectory(prefix='folder-drive-linux-') as temporary:
        folder = Path(temporary)
        payload = bytes(range(256)) * 4096
        checksum = hashlib.sha256(payload).hexdigest().encode()
        (folder / 'Long filename.bin').write_bytes(payload)
        (folder / 'Macedonia.txt').write_text('folder-drive\n')
        command = [str(args.binary.resolve()), '--kernel', str((args.fixture / 'kernel').resolve()),
                   '--initrd', str((args.fixture / 'init.cpio').resolve()), '--folder-drive', str(folder),
                   '--append', 'console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200n8 nokaslr',
                   '--backend', 'jit', '--timeout-ms', str(BOOT_SECONDS * 3000)]
        record['command'] = command
        record['binary_sha256'] = hashlib.sha256(args.binary.read_bytes()).hexdigest()
        record['fixture'] = json.loads((args.fixture / 'manifest.json').read_text())
        guest = Guest(command)
        try:
            for epoch in range(2):
                start = 0 if epoch == 0 else len(guest.stdout)
                if epoch:
                    guest.send(b'reboot -f\n')
                guest.expect(b'FOLDER_DRIVE_READY', start=start, timeout=BOOT_SECONDS)
                guest.expect(PROMPT, start=start, timeout=30)
                if epoch == 0:
                    (folder / 'Long filename.bin').unlink()
                    (folder / 'Macedonia.txt').write_text('host changed\n')
                start = len(guest.stdout)
                name = shlex.quote('/mnt/Long filename.bin')
                guest.send((f'sha256sum {name}; cp {name} /tmp/copied; sha256sum /tmp/copied; '
                            'cat /mnt/Macedonia.txt; '
                            'if touch /mnt/rejected; then echo WRITE_BAD; else echo WRITE_REJECTED; fi\n').encode())
                guest.expect(b'WRITE_REJECTED\r\n', start=start, timeout=120)
                guest.expect(PROMPT, start=start, timeout=30)
                report = bytes(guest.stdout[start:])
                assert report.count(checksum) == 2 and b'folder-drive\r\n' in report, report
                assert b'WRITE_BAD\r\n' not in report and not (folder / 'rejected').exists()
            guest.send(b'poweroff -f\n')
            guest.finish()
            record['passed'] = True
        finally:
            guest.close()
            (args.output / 'serial.log').write_bytes(guest.stdout)
            (args.output / 'stderr.log').write_bytes(guest.stderr)
            (args.output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print('Linux folder drive: FAT mount, long names, hashes/copy, write rejection, host isolation and reboot passed')


if __name__ == '__main__':
    main()
