#!/usr/bin/env python3
"""Linux overlay writes survive resets, isolate sessions, and never change base."""
import argparse
import hashlib
import os
from pathlib import Path
import tempfile

from test_linux import Guest, PROMPT, ROOT
from test_linux_storage import command, shutdown

# Allow Debug boots, filesystem sync and two resets, while bounding a stuck VM.
SESSION_TIMEOUT_MS = 90000
PAUSE_TIMEOUT_SECONDS = 3
KILL_WAIT_SECONDS = 5


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    logs = bytearray()
    with tempfile.TemporaryDirectory(prefix='linux-ephemeral-', dir=ROOT / 'build') as temporary:
        folder = Path(temporary)
        image, scratch = folder / 'base.raw', folder / 'scratch'
        scratch.mkdir(mode=0o700)
        environment = {**os.environ, 'TMPDIR': str(scratch)}
        # A sparse 16 MiB base fits BusyBox FAT; formatting happens ONLY in overlay.
        with image.open('wb') as file:
            file.truncate(16 * 1024 * 1024)
        image.chmod(0o444)
        digest = hashlib.sha256(image.read_bytes()).hexdigest().encode()
        launch = [str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()),
                  '--initrd', str(args.initrd.resolve()), '--disk', str(image),
                  '--disk-ephemeral', '--timeout-ms', str(SESSION_TIMEOUT_MS)]

        def unchanged():
            assert hashlib.sha256(image.read_bytes()).hexdigest().encode() == digest
            assert not list(scratch.iterdir()), 'named scratch file survived startup'

        def proof(guest):
            command(guest, '/bin/busybox mkdir -p /tmp/disk && mount -t vfat /dev/vda /tmp/disk && '
                    'cat /tmp/disk/proof && /bin/busybox umount /tmp/disk', b'\r\nEPHEMERAL_OK\r\n')

        first = Guest(launch, tty=True, environment=environment)
        try:
            first.expect(PROMPT)
            command(first, 'cat /sys/block/vda/ro', b'\r\n0\r\n')
            command(first, '/bin/busybox mkfs.vfat /dev/vda && /bin/busybox mkdir /tmp/disk && '
                    'mount -t vfat /dev/vda /tmp/disk && echo EPHEMERAL_OK >/tmp/disk/proof && '
                    '/bin/busybox sync && /bin/busybox umount /tmp/disk && echo WRITTEN', b'\r\nWRITTEN\r\n')
            unchanged()
            second = Guest(launch, environment=environment)
            try:
                second.expect(PROMPT)
                command(second, '/bin/busybox sha256sum /dev/vda', digest)
                # Corrupting this session's first sector must not damage the first
                # session's FAT volume. Both guests hold only shared base locks.
                command(second, 'echo SECOND_SESSION | /bin/busybox dd of=/dev/vda && '
                        '/bin/busybox sync && echo ISOLATED', b'\r\nISOLATED\r\n')
                proof(first)
                unchanged()
                shutdown(second)
                assert not second.stderr, second.stderr
            finally:
                logs.extend(second.stdout)
                second.close()
            for reset in (b'reboot -f\n', b'\x01r'):
                start = len(first.stdout)
                if reset == b'\x01r':
                    diagnostic = len(first.stderr)
                    first.send(b'\x01p')
                    first.expect(b'Paused', start=diagnostic, diagnostic=True, timeout=PAUSE_TIMEOUT_SECONDS)
                first.send(reset)
                first.expect(b'SKOPJEMU_LINUX_READY', start=start)
                first.expect(PROMPT, start=start)
                proof(first)
                unchanged()
            shutdown(first)
            assert b'failed' not in first.stderr, first.stderr
        finally:
            logs.extend(first.stdout)
            first.close()
        unchanged()
        fresh = Guest(launch, environment=environment)
        try:
            fresh.expect(PROMPT)
            command(fresh, '/bin/busybox sha256sum /dev/vda', digest)
            command(fresh, 'echo CRASH_TEST | /bin/busybox dd of=/dev/vda && '
                    '/bin/busybox sync && echo CRASH_READY', b'\r\nCRASH_READY\r\n')
            unchanged()
            fresh.process.kill()
            fresh.process.wait(timeout=KILL_WAIT_SECONDS)
        finally:
            logs.extend(fresh.stdout)
            fresh.close()
        unchanged()
    (ROOT / 'build' / f'{args.binary.parent.name}-linux-ephemeral.log').write_bytes(logs)
    print('Linux ephemeral disk: FAT write/sync, concurrent session isolation, guest reboot, '
          'pause/host reset, clean exit, fresh session and kill preserve base PASS')


if __name__ == '__main__':
    main()
