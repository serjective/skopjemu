#!/usr/bin/env python3
"""Host monitor USB completion against disposable media and Linux's USB stack."""
import argparse
import fcntl
import json
from pathlib import Path
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError
from test_host_monitor import until
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue
from test_usb_disk import BUSYBOX, expect_line
from test_usb_hotplug import IMAGE_BYTES, digest, wait_disk


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mon-usb-', dir=ROOT / 'build') as tmp:
        directory = Path(tmp)
        endpoint = directory / 'control'
        image = directory / 'USB music ♫.raw'
        original = bytes([0x53]) * IMAGE_BYTES
        image.write_bytes(original)
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--usb', '--monitor-dir', str(endpoint), '--ram-mib', '1024',
                       '--timeout-ms', '150000'])
        try:
            guest.expect(PROMPT, timeout=60)
            issue(guest, 'modprobe sd_mod')
            with Client(endpoint) as control:
                assert not control.request({'command': 'usb.list'})['usb']['present']
                try:
                    control.request({'command': 'usb.attach', 'mode': 'rw', 'path': str(directory / 'missing')})
                except MonitorError as error:
                    assert 'could not inspect' in str(error)
                else:
                    raise AssertionError('missing media reported successful attachment')
                # A separate lifecycle lane permits pause/resume while opening
                # media. Disconnecting the initiating client cannot cancel it.
                with Client(endpoint) as initiator:
                    requests = [{'id': 1, 'command': 'usb.attach', 'mode': 'rw', 'path': str(image)},
                                {'id': 2, 'command': 'pause'}]
                    initiator.socket.sendall(b''.join(json.dumps(r).encode() + b'\n' for r in requests))
                    deadline = time.monotonic() + 5
                    while True:
                        reply = initiator.receive(deadline)
                        assert 'error' not in reply, reply
                        if reply.get('event') == 'completed' and reply.get('id') == 2:
                            assert reply['success'], reply
                            break
                assert control.request({'command': 'status'})['state'] == 'paused'
                control.request({'command': 'resume'})
                until(lambda: control.request({'command': 'usb.list'})['usb']['phase'] == 'idle')
                media = control.request({'command': 'usb.list'})['usb']
                assert media['present'] and media['path'] == str(image) and media['mode'] == 'rw', media
                wait_disk(guest, True)
                digest(guest, original)
                report = issue(guest, f'{BUSYBOX} dd if=/dev/zero of=/dev/sda bs=512 count=1 conv=fsync && echo WRITE_OK')
                expect_line(report, 'WRITE_OK')
                assert control.request({'command': 'usb.eject'})['completed']
                # Completion includes flush and lock release, not just detach.
                with image.open('r+b') as file:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                changed = bytes(512) + original[512:]
                assert image.read_bytes() == changed
                wait_disk(guest, False)
                media = control.request({'command': 'usb.list'})['usb']
                assert not media['present'] and 'path' not in media and 'mode' not in media
                control.request({'command': 'usb.attach', 'mode': 'temp', 'path': str(image)})
                wait_disk(guest, True)
                issue(guest, f'{BUSYBOX} dd if=/dev/zero of=/dev/sda bs=512 count=1 seek=1 conv=fsync')
                start = len(guest.stdout)
                control.request({'command': 'reset'})
                guest.expect(PROMPT, start=start, timeout=60)
                issue(guest, 'modprobe sd_mod')
                wait_disk(guest, True)
                digest(guest, bytes(1024) + original[1024:])
                control.request({'command': 'usb.eject'})
                assert image.read_bytes() == changed, 'temporary overlay leaked into the base image'
                control.request({'command': 'quit'})
                guest.finish()
            assert not endpoint.exists()
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-host-monitor-usb.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
    print('Host monitor USB: async failure, concurrent lifecycle, disconnect, Unicode paths, writes, flush/lock release, temporary overlay and reset')


if __name__ == '__main__':
    main()
