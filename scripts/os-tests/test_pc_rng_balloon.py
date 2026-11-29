#!/usr/bin/env python3
"""Release Linux acceptance for PC RNG and ballooning, including JIT reuse."""
import argparse
import json
from pathlib import Path
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, command_request
from test_linux import ROOT
from test_pc_guest_agent import command, rejected, PROMPT, BOOT_SECONDS
from test_balloon import await_status
from test_shared_fs_linux import LoggedGuest, digest

MIB = 1024 * 1024


def entropy(guest):
    assert b'0x1044' in command(guest, 'cat /sys/bus/pci/devices/0000:00:05.0/device')
    report = command(guest, 'cat /sys/class/misc/hw_random/rng_available; '
        '/bin/busybox dd if=/dev/hwrng of=/tmp/random-a bs=256 count=1; '
        '/bin/busybox dd if=/dev/hwrng of=/tmp/random-b bs=256 count=1; '
        '/bin/busybox wc -c /tmp/random-a /tmp/random-b; '
        '! /bin/busybox cmp -s /tmp/random-a /tmp/random-b')
    assert b'virtio_rng' in report and b'512 total' in report, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'fixture', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    binary, fixture, output = args.binary.resolve(), args.fixture.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((fixture / 'manifest.json').read_text())
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    record = {'passed': False, 'binary_sha256': digest(binary), 'fixture': manifest}
    (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='pc-devices-', dir=ROOT / 'build') as temporary:
        monitor = Path(temporary) / 'monitor'
        guest = LoggedGuest([str(binary), '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
            '--append', 'console=ttyS0,115200 nokaslr', '--backend', 'jit', '--ram-mib', '512',
            '--rng', 'host', '--balloon', '--monitor-dir', str(monitor), '--timeout-ms', '1800000'], output, 0)
        try:
            guest.expect(PROMPT, timeout=BOOT_SECONDS)
            with Client(monitor) as client:
                entropy(guest)
                initial = await_status(guest, client, lambda s: s['driver_ready'] and s['stats_samples'] > 0, timeout=90)
                assert initial['configured_bytes'] == 512*MIB and initial['actual_balloon_bytes'] == 0
                assert initial['stats']['free_bytes'] > 0 and initial['stats']['total_bytes'] > 0
                assert b'0x1045' in command(guest, 'cat /sys/bus/pci/devices/0000:00:08.0/device')
                for target in (63, 513):
                    rejected(client, command_request(f'balloon target {target}'))
                cycles = []
                for target in (448, 512, 416, 512):
                    client.request(command_request(f'balloon target {target}'))
                    result = await_status(guest, client, lambda s: s['actual_balloon_bytes'] == (512-target)*MIB, timeout=120)
                    if target < 512:
                        assert result['discarded_bytes_total'] > 0
                    cycles.append(result)
                    assert b'balloon-live' in command(guest, 'echo balloon-live')
                report = command(guest, '/bin/busybox dd if=/dev/zero of=/tmp/reuse bs=1048576 count=32 && '
                    '/bin/busybox wc -c /tmp/reuse && rm /tmp/reuse')
                assert b'33554432' in report
                await_status(guest, client, lambda s: s['stats_samples'] > initial['stats_samples'], timeout=90)
                client.request({'command': 'pause'})
                rejected(client, command_request('balloon target 448'))
                client.request({'command': 'resume'})
                client.request(command_request('balloon target 448'))
                await_status(guest, client, lambda s: s['actual_balloon_bytes'] == 64*MIB, timeout=120)
                start = len(guest.stdout)
                client.request({'command': 'reset'})
                guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
                reset = await_status(guest, client, lambda s: s['driver_ready'] and s['stats_samples'] > 0, timeout=90)
                assert reset['actual_balloon_bytes'] == 0 and reset['discarded_bytes_total'] == 0
                assert reset['target_guest_bytes'] == 512*MIB
                entropy(guest)
                client.request(command_request('balloon target 448'))
                client.request({'command': 'quit'})
                guest.finish()
                assert guest.process.returncode == 0
                record.update(passed=True, initial=initial, cycles=cycles, reset=reset,
                              elapsed_seconds=time.monotonic() - started)
        finally:
            guest.close()
            (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print(manifest['arch'], 'RNG, balloon statistics/reclaim/reuse/reset passed', flush=True)


if __name__ == '__main__':
    main()
