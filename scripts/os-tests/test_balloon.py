#!/usr/bin/env python3
"""Real Linux balloon/statistics, backed by stopped single/SMP HVF reclamation."""
import argparse
import json
from pathlib import Path
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

MIB = 1024 * 1024


def await_status(guest, client, predicate, timeout=15):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        guest.pump(.02)
        last = client.request({'command': 'balloon.status'})['balloon']
        if predicate(last):
            return last
    raise AssertionError(f'balloon status timed out: {last}; stderr={bytes(guest.stderr)!r}')


def run(args, cpus):
    with tempfile.TemporaryDirectory(prefix='balloon-', dir=ROOT / 'build') as directory:
        monitor = Path(directory) / 'monitor'
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', str(cpus),
                       '--ram-mib', '256', '--kernel', str(args.kernel.resolve()),
                       '--initrd', str(args.initrd.resolve()), '--balloon', '--monitor-dir', str(monitor),
                       '--timeout-ms', '90000'])
        try:
            guest.expect(PROMPT, timeout=45)
            with Client(monitor) as client:
                initial = await_status(guest, client, lambda s: s['driver_ready'] and s['stats_samples'] > 0)
                assert initial['configured_bytes'] == 256 * MIB
                assert initial['actual_balloon_bytes'] == 0
                assert initial['stats']['free_bytes'] > 0 and initial['stats']['total_bytes'] > 0
                assert initial['stats']['available_bytes'] is not None
                assert b'0x1045' in issue(guest, 'cat /sys/bus/pci/devices/0000:00:08.0/device')
                for invalid in (
                        {'command': 'balloon.target'},
                        {'command': 'balloon.target', 'target_mib': 63},
                        {'command': 'balloon.target', 'target_mib': 257},
                        {'command': 'status', 'target_mib': 192},
                        {'command': 'balloon.target', 'target_mib': 192, 'mode': 'rw'}):
                    try:
                        client.request(invalid)
                        raise AssertionError(f'accepted invalid balloon request: {invalid}')
                    except MonitorError:
                        pass
                results = []
                for target in (192, 256, 160, 256):
                    client.request(command_request(f'balloon target {target}'))
                    result = await_status(guest, client, lambda s: s['actual_balloon_bytes'] == (256-target)*MIB)
                    if target < 256:
                        assert result['discarded_bytes_total'] > 0
                    results.append(result)
                    assert b'balloon-live' in issue(guest, 'echo balloon-live')
                # Deflated pages are usable again: allocate/fill/read anonymous
                # tmpfs pages, checking data through the ordinary guest I/O path.
                report = issue(guest, '/bin/busybox dd if=/dev/zero of=/tmp/reuse bs=1048576 count=32; /bin/busybox wc -c /tmp/reuse; rm /tmp/reuse')
                assert b'33554432' in report, report
                newer = await_status(guest, client, lambda s: s['stats_samples'] > initial['stats_samples'])
                assert newer['stats_age_ms'] < 5000
                client.request({'command': 'pause'})
                try:
                    client.request(command_request('balloon target 192'))
                    raise AssertionError('paused balloon accepted a target')
                except MonitorError:
                    pass
                client.request({'command': 'resume'})
                client.request(command_request('balloon target 192'))
                await_status(guest, client, lambda s: s['actual_balloon_bytes'] == 64*MIB)
                start = len(guest.stdout)
                client.request({'command': 'reset'})
                guest.expect(PROMPT, start=start, timeout=45)
                reset = await_status(guest, client, lambda s: s['driver_ready'] and s['stats_samples'] > 0)
                assert reset['actual_balloon_bytes'] == 0 and reset['target_guest_bytes'] == 256*MIB
                assert reset['discarded_bytes_total'] == 0
                # Stop with an accepted target in flight; no pending request may
                # retain the old RAM lease or prevent orderly worker retirement.
                client.request(command_request('balloon target 128'))
                client.request({'command': 'quit'})
                guest.finish()
                assert guest.process.returncode == 0
                return {'cpus': cpus, 'initial': initial, 'cycles': results, 'reset': reset}
        finally:
            guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    results = []
    for cpus in (1, 4):
        results.append(run(args, cpus))
        print(f'balloon {cpus} CPU: inflate/deflate, statistics, reuse, pause, reset, retirement PASS', flush=True)
    (ROOT / 'build' / f'{args.binary.parent.name}-balloon.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
