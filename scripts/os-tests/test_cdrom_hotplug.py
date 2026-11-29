#!/usr/bin/env python3
"""Swap disposable ISO images through the monitor and Linux's real DVD driver."""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError
from test_host_monitor import until
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue
from test_usb_disk import BUSYBOX, expect_line

BOOT_SECONDS = 60
SESSION_TIMEOUT_MS = 210000


def make_iso(directory, label, content, payload_bytes=0):
    source = directory / label
    source.mkdir()
    (source / 'marker.txt').write_text(content + '\n')
    if payload_bytes:
        (source / 'payload.bin').write_bytes(bytes(payload_bytes))
    image = directory / (label + ' music ♫.iso')
    subprocess.run(['hdiutil', 'makehybrid', '-iso', '-joliet',
                    '-default-volume-name', label, '-o', str(image), str(source)],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return image


def status(control):
    return control.request({'command': 'cdrom.status'})['cdrom']


def rejected(control, request, message):
    try:
        control.request(request)
    except MonitorError as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError(('unexpected monitor success', request))


def ready(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
    report = issue(guest, 'modprobe isofs; mkdir -p /mnt/disc; '
                   'for attempt in 1 2 3 4 5; do test -e /sys/block/sr0/size && break; sleep 1; done; '
                   'test -e /sys/block/sr0/size && echo DRIVE_PRESENT')
    expect_line(report, 'DRIVE_PRESENT')


def mounted_contents(guest, content):
    report = issue(guest, 'mount -t iso9660 -o ro /dev/sr0 /mnt/disc && cat /mnt/disc/marker.txt')
    expect_line(report, content)


def empty_drive(guest):
    report = issue(guest, f'test -e /sys/block/sr0 && echo DRIVE_PRESENT; '
                   f'if {BUSYBOX} dd if=/dev/sr0 of=/dev/null bs=2048 count=1 2>/dev/null; '
                   'then echo UNEXPECTED_MEDIA; else echo NO_MEDIA; fi')
    expect_line(report, 'DRIVE_PRESENT')
    expect_line(report, 'NO_MEDIA')


def released(image):
    # Monitor completion includes retiring the old disk worker and its shared
    # read lock. A surviving Port must not keep the host image locked.
    with image.open('r+b') as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='cdrom-', dir=ROOT / 'build') as tmp:
        directory = Path(tmp)
        first = make_iso(directory, 'FIRST', 'FIRST_DISC')
        second = make_iso(directory, 'SECOND', 'SECOND_DISC', payload_bytes=2 * 1024 * 1024)
        assert first.stat().st_size != second.stat().st_size
        invalid = directory / 'incomplete-block.iso'
        invalid.write_bytes(bytes(512))  # valid storage sector, incomplete DVD block
        before = {image: hashlib.sha256(image.read_bytes()).digest() for image in (first, second)}
        endpoint = directory / 'control'
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--cdrom-empty', '--monitor-dir', str(endpoint), '--ram-mib', '1024',
                       '--timeout-ms', str(SESSION_TIMEOUT_MS)])
        try:
            ready(guest)
            with Client(endpoint) as control:
                media = status(control)
                assert media['enabled'] and not media['loaded'] and not media['present'], media
                empty_drive(guest)
                issue(guest, 'readlink /sys/block/sr0/device > /tmp/original-drive')
                for bad, message in ((directory / 'missing.iso', 'could not inspect'),
                                     (invalid, '2048-byte')):
                    rejected(control, {'command': 'cdrom.insert', 'path': str(bad)}, message)
                    assert not status(control)['loaded']
                    released(invalid)

                # A separate lifecycle lane remains responsive while an image
                # opens. Disconnecting its initiating client does not cancel it.
                with Client(endpoint) as initiator:
                    requests = [{'id': 1, 'command': 'cdrom.insert', 'path': str(first)},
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
                until(lambda: status(control)['phase'] == 'idle')
                mounted_contents(guest, 'FIRST_DISC')
                issue(guest, 'umount /mnt/disc')
                until(lambda: not status(control)['locked'])
                control.request({'command': 'cdrom.eject'})

                # Repeated swaps must invalidate the kernel's old media cache,
                # without reconnecting USB or changing the sr0 device identity.
                for image, content in ((first, 'FIRST_DISC'), (second, 'SECOND_DISC'), (first, 'FIRST_DISC')):
                    control.request({'command': 'cdrom.insert', 'path': str(image)})
                    media = status(control)
                    assert media['loaded'] and media['present'] and not media['tray_open'], media
                    assert media['path'] == str(image), media
                    mounted_contents(guest, content)
                    # Linux reports capacity in 512-byte sectors, including for
                    # this drive's 2048-byte DVD logical blocks.
                    expect_line(issue(guest, 'cat /sys/block/sr0/size'), str(image.stat().st_size // 512))
                    until(lambda: status(control)['locked'])
                    rejected(control, {'command': 'cdrom.eject'}, 'guest prevents removal')
                    rejected(control, {'command': 'cdrom.insert', 'path': str(second)}, 'unavailable')
                    expect_line(issue(guest, 'cat /mnt/disc/marker.txt'), content)
                    issue(guest, 'umount /mnt/disc')
                    until(lambda: not status(control)['locked'])
                    control.request({'command': 'cdrom.eject'})
                    media = status(control)
                    assert not media['loaded'] and not media['present'] and media['tray_open'], media
                    assert 'path' not in media, media
                    released(image)
                    empty_drive(guest)
                    expect_line(issue(guest, 'readlink /sys/block/sr0/device > /tmp/current-drive; '
                                      'cmp /tmp/original-drive /tmp/current-drive && echo SAME_DRIVE'), 'SAME_DRIVE')
                report = issue(guest, 'dmesg | /usr/local/bin/busybox grep -c "New USB device found.*idProduct=0004"')
                expect_line(report, '1')

                # Guest ejection only opens the tray. A failed host replacement
                # must retain the selected ISO so closing the tray restores it.
                control.request({'command': 'cdrom.insert', 'path': str(first)})
                mounted_contents(guest, 'FIRST_DISC')
                issue(guest, 'umount /mnt/disc')
                expect_line(issue(guest, f'{BUSYBOX} eject /dev/sr0 && echo TRAY_OPEN'), 'TRAY_OPEN')
                until(lambda: status(control)['tray_open'])
                assert status(control)['loaded'] and not status(control)['present']
                rejected(control, {'command': 'cdrom.insert', 'path': str(invalid)}, '2048-byte')
                assert status(control)['path'] == str(first) and status(control)['tray_open']
                expect_line(issue(guest, f'{BUSYBOX} eject -t /dev/sr0 && echo TRAY_CLOSED'), 'TRAY_CLOSED')
                mounted_contents(guest, 'FIRST_DISC')
                issue(guest, 'umount /mnt/disc')
                issue(guest, f'{BUSYBOX} eject /dev/sr0')
                until(lambda: status(control)['tray_open'])
                control.request({'command': 'cdrom.insert', 'path': str(second)})
                released(first)
                mounted_contents(guest, 'SECOND_DISC')

                # Fresh boards retain the selected image, but guest removal
                # locks belong to the old guest and must not survive reset.
                start = len(guest.stdout)
                control.request({'command': 'reset'})
                ready(guest, start)
                assert status(control)['path'] == str(second) and not status(control)['locked']
                mounted_contents(guest, 'SECOND_DISC')
                issue(guest, 'umount /mnt/disc')
                until(lambda: not status(control)['locked'])
                control.request({'command': 'cdrom.eject'})
                released(second)
                start = len(guest.stdout)
                control.request({'command': 'reset'})
                ready(guest, start)
                assert not status(control)['loaded'] and status(control)['tray_open']
                empty_drive(guest)
                # Pending insertion survives board replacement, even if the
                # file worker finishes before or after reset is acknowledged.
                start = len(guest.stdout)
                with Client(endpoint) as initiator:
                    requests = [{'id': 1, 'command': 'cdrom.insert', 'path': str(first)},
                                {'id': 2, 'command': 'reset'}]
                    initiator.socket.sendall(b''.join(json.dumps(r).encode() + b'\n' for r in requests))
                    deadline = time.monotonic() + 10
                    while True:
                        reply = initiator.receive(deadline)
                        assert 'error' not in reply, reply
                        if reply.get('event') == 'completed' and reply.get('id') == 2:
                            assert reply['success'], reply
                            break
                ready(guest, start)
                until(lambda: status(control)['phase'] == 'idle')
                mounted_contents(guest, 'FIRST_DISC')
                issue(guest, 'umount /mnt/disc')
                until(lambda: not status(control)['locked'])
                control.request({'command': 'cdrom.eject'})
                released(first)
                control.request({'command': 'quit'})
                guest.finish()
            assert not endpoint.exists()
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-cdrom-hotplug.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
        for image, checksum in before.items():
            assert hashlib.sha256(image.read_bytes()).digest() == checksum, 'read-only ISO changed'
    print('CD-ROM: empty drive, repeated swaps, guest locks/tray, failed inserts, stable USB identity, image lock release, pause/reset/disconnect and unchanged ISOs')


if __name__ == '__main__':
    main()
