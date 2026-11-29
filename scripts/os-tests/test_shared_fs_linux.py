#!/usr/bin/env python3
"""Mount virtio-fs with the real Linux driver on Arm HVF or PC Release engines.

Uses build_shared_fs_fixture.py outputs and private host directories. Records
serial/stderr and all artifact hashes. No user filesystem is exported.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT
from monitor import Client, MonitorError
from diagnostic_capture import Capture

PROMPT = b'shared-fs# '
BOOT_SECONDS = 600
COMMAND_SECONDS = 90


class LoggedGuest(Guest):
    def __init__(self, argv, output, boot):
        self.output, self.boot = output, boot
        self.positions = [0, 0]
        for name in ('serial', 'stderr'):
            (output / f'{name}-{boot}.log').write_bytes(b'')
        super().__init__(argv)

    def pump(self, timeout=0.1):
        super().pump(timeout)
        for index, (name, data) in enumerate((('serial', self.stdout), ('stderr', self.stderr))):
            with (self.output / f'{name}-{self.boot}.log').open('ab') as stream:
                stream.write(data[self.positions[index]:])
            self.positions[index] = len(data)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(guest, text, *, timeout=COMMAND_SECONDS):
    start = len(guest.stdout)
    marker = f'SHARED_COMMAND_{start}'
    guest.send((text + '; status=$?; echo ' + marker + ':$status\n').encode())
    guest.expect(('\r\n' + marker + ':').encode(), start=start, timeout=timeout)
    guest.expect(PROMPT, start=start, timeout=timeout)
    report = bytes(guest.stdout[start:])
    assert ('\r\n' + marker + ':0\r\n').encode() in report, report
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--backend', choices=('hvf', 'jit', 'interp'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    binary, fixture = args.binary.resolve(), args.fixture.resolve()
    manifest = json.loads((fixture / 'manifest.json').read_text())
    arm = manifest['arch'] == 'arm64'
    assert arm == (args.backend == 'hvf')
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    base = [str(binary), '--backend', args.backend, '--ram-mib', '512',
            '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
            '--append', 'console=' + ('ttyAMA0' if arm else 'ttyS0,115200') + ' nokaslr',
            '--timeout-ms', '900000']
    if arm:
        base += ['--machine', 'virt-aarch64-v2']
    record = {'binary_sha256': digest(binary), 'fixture': manifest, 'backend': args.backend}
    (args.output / 'result.json').write_text(json.dumps(dict(record, passed=False), indent=2) + '\n')
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='shared-fs-linux-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        export, readonly = root / 'rw', root / 'ro'
        export.mkdir()
        readonly.mkdir()
        payload = bytes(range(256)) * 256
        (export / 'host').write_bytes(payload)
        (readonly / 'original').write_bytes(b'read only\n')
        (root / 'outside').write_bytes(b'outside private')
        (export / 'escape').symlink_to('../outside')
        for boot in range(2):
            monitor = root / f'monitor-{boot}'
            monitor_flags = ['--monitor-dir', str(monitor)] if arm else []
            guest = LoggedGuest([*base, *monitor_flags, '--share-rw', f'files={export}', '--share', f'readonly={readonly}',
                           '--share', f'third={readonly}', '--share', f'fourth={readonly}'], args.output, boot)
            try:
                guest.expect(b'SHARED_FS_READY\r\n', timeout=BOOT_SECONDS)
                guest.expect(PROMPT, timeout=BOOT_SECONDS)
                command(guest, 'mkdir /tmp/files /tmp/ro /tmp/third /tmp/fourth && '
                        'mount -t virtiofs files /tmp/files && mount -t virtiofs readonly /tmp/ro && '
                        'mount -t virtiofs third /tmp/third && mount -t virtiofs fourth /tmp/fourth')
                output = command(guest, 'sha256sum /tmp/files/host')
                assert hashlib.sha256(payload).hexdigest().encode() in output
                if boot == 0:
                    command(guest, 'cp /tmp/files/host /tmp/files/copied && mkdir /tmp/files/sub && '
                            'mv /tmp/files/copied /tmp/files/sub/moved && chmod 600 /tmp/files/sub/moved && '
                            'ln -s sub/moved /tmp/files/link && cat /tmp/files/link >/dev/null && '
                            'touch /tmp/files/timestamp && sync')
                    assert (export / 'sub/moved').read_bytes() == payload
                    (export / 'edited').write_text('host-update\n')
                    assert b'host-update\r\n' in command(guest, 'cat /tmp/files/edited')
                    (export / 'edited').write_text('second-update\n')
                    assert b'second-update\r\n' in command(guest, 'cat /tmp/files/edited')
                    command(guest, 'if echo forbidden >/tmp/ro/new; then false; else true; fi')
                    command(guest, 'if cat /tmp/files/escape; then false; else true; fi')
                    command(guest, 'rm /tmp/files/sub/moved /tmp/files/link && rmdir /tmp/files/sub && '
                            'echo persisted >/tmp/files/proof && sync')
                else:
                    assert b'persisted\r\n' in command(guest, 'cat /tmp/files/proof')
                if arm and boot == 0:
                    with Client(monitor, timeout=120) as client:
                        try:
                            client.request({'command': 'suspend', 'path': str(root / 'unsupported')})
                        except MonitorError as error:
                            assert 'shared folders' in str(error)
                        else:
                            raise AssertionError('shared-folder suspend unexpectedly succeeded')
                        assert client.request({'command': 'status'})['state'] == 'running'
                        prefix = root / 'capture'
                        assert client.request({'command': 'capture', 'path': str(prefix)})['completed']
                        capture = Capture(prefix)
                        assert len(capture.instances('virtio')) == 4
                        assert capture.get('virtio', 10 << 3, 'device_id') == 26
                        assert capture.get('virtio', 10 << 3, 'fs_completed') > 0
                        assert client.request({'command': 'resume'})['completed']
                        # Diagnostics are verified above; avoid retaining 512 MiB of RAM.
                        capture.ram_path.unlink()
                command(guest, 'ls -la /tmp/files && stat /tmp/files && '
                        'umount /tmp/files && umount /tmp/ro && umount /tmp/third && umount /tmp/fourth')
                if arm and boot == 0:
                    start = len(guest.stdout)
                    with Client(monitor, timeout=30) as client:
                        assert client.request({'command': 'reset'})['completed']
                    guest.expect(b'SHARED_FS_READY\r\n', start=start, timeout=30)
                    guest.expect(PROMPT, start=start, timeout=30)
                    assert b'persisted\r\n' in command(guest, 'mkdir /tmp/files && '
                        'mount -t virtiofs files /tmp/files && cat /tmp/files/proof && umount /tmp/files')
                guest.send(b'poweroff -f\n')
                guest.finish()
                assert not guest.stderr, guest.stderr
                assert not (readonly / 'new').exists()
                assert (root / 'outside').read_bytes() == b'outside private'
            finally:
                (args.output / f'serial-{boot}.log').write_bytes(guest.stdout)
                (args.output / f'stderr-{boot}.log').write_bytes(guest.stderr)
                guest.close()
        assert (export / 'proof').read_text() == 'persisted\n'
    record.update(passed=True, elapsed_seconds=time.monotonic() - started)
    (args.output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print(f'virtio-fs Linux {manifest["arch"]}/{args.backend} acceptance passed: {args.output}')


if __name__ == '__main__':
    main()
