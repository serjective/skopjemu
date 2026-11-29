#!/usr/bin/env python3
"""Real i686/x86-64 Linux QGA acceptance through the production PC monitor.

Use a Release binary and build_pc_guest_agent_fixture.py outputs. Logs and input
hashes are retained; disks and host user files are never attached.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_linux import ROOT
from test_shared_fs_linux import LoggedGuest, digest
from test_guest_agent import begin_pending, expect_cancelled

PROMPT = b'pc-agent# '
BOOT_SECONDS = 600
COMMAND_SECONDS = 90


def command(guest, text):
    start = len(guest.stdout)
    marker = f'PC_AGENT_COMMAND_{start}'
    guest.send((text + '; status=$?; echo ' + marker + ':$status\n').encode())
    guest.expect(('\r\n' + marker + ':').encode(), start=start, timeout=COMMAND_SECONDS)
    guest.expect(PROMPT, start=start, timeout=COMMAND_SECONDS)
    report = bytes(guest.stdout[start:])
    assert ('\r\n' + marker + ':0\r\n').encode() in report, report
    return report


def await_status(guest, client, predicate, *, field='guest', timeout=30):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        guest.pump(.02)
        last = client.request({'command': 'status'})[field]
        if predicate(last):
            return last
    raise AssertionError(f'agent status timed out: {last}; stderr={bytes(guest.stderr)!r}')


def start_agent(guest, client):
    command(guest, 'for port in /sys/class/virtio-ports/*; do if [ "$(cat "$port/name")" = org.qemu.guest_agent.0 ]; then ln -sf /dev/${port##*/} /tmp/agent-port; fi; done')
    command(guest, 'mkdir -p /tmp/qga && /usr/bin/qemu-ga -m virtio-serial -p /tmp/agent-port -t /tmp/qga -f /tmp/agent.pid -l /tmp/agent.log -d')
    return await_status(guest, client, lambda s: s['ready'])


def rejected(client, request):
    try:
        client.request(request)
    except MonitorError:
        return
    raise AssertionError(f'unsupported request succeeded: {request}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    binary, fixture, output = args.binary.resolve(), args.fixture.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((fixture / 'manifest.json').read_text())
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    record = {'passed': False, 'binary_sha256': digest(binary), 'fixture': manifest}
    result_file = output / 'result.json'
    result_file.write_text(json.dumps(record, indent=2) + '\n')
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='pc-qga-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        monitor = root / 'monitor'
        guest = LoggedGuest([str(binary), '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
                             '--append', 'console=ttyS0,115200 nokaslr', '--backend', 'jit', '--ram-mib', '512',
                             '--guest-agent', '--net', 'user', '--monitor-dir', str(monitor),
                             '--timeout-ms', '1800000'], output, 0)
        try:
            guest.expect(PROMPT, timeout=BOOT_SECONDS)
            print(manifest['arch'], 'booted', flush=True)
            with Client(monitor) as client:
                initial = await_status(guest, client, lambda s: s['driver_ready'])
                assert not initial['connected'] and not initial['ready']
                assert b'0x1043' in command(guest, 'cat /sys/bus/pci/devices/0000:00:09.0/device')
                rejected(client, command_request('guest ping'))
                start_agent(guest, client)
                assert client.request(command_request('guest ping'))['guest']['ready']
                info = client.request(command_request('guest info'))['guest']['information']
                assert info['version'] == '10.0.0', info
                command(guest, '/bin/busybox ip link set eth0 up && /bin/busybox ip addr add 192.0.2.42/24 dev eth0')
                network = client.request(command_request('guest network'))['guest']
                eth0 = next(item for item in network['interfaces'] if item['name'] == 'eth0')
                assert any(ip['ip-address'] == '192.0.2.42' for ip in eth0['ip-addresses'])
                before = time.time_ns()
                synced = client.request(command_request('guest time sync'))['guest']
                assert before <= synced['synced_time_ns'] <= time.time_ns()
                payload = bytes(range(256)) * 128  # Includes NULs, high bytes and CR/LF.
                source, destination = root / 'upload', root / 'download'
                source.write_bytes(payload)
                client.request(command_request(f'guest put "{source}" /tmp/agent-upload'))
                transfer = await_status(guest, client, lambda s: s['phase'] in ('complete', 'failed'), field='transfer', timeout=90)
                assert transfer['phase'] == 'complete', transfer
                assert hashlib.sha256(payload).hexdigest().encode() in command(guest, 'sha256sum /tmp/agent-upload')
                client.request(command_request(f'guest get /tmp/agent-upload "{destination}"'))
                transfer = await_status(guest, client, lambda s: s['phase'] in ('complete', 'failed'), field='transfer', timeout=90)
                assert transfer['phase'] == 'complete' and destination.read_bytes() == payload, transfer
                # Pause blocks new guest work, but monitor status remains usable.
                client.request({'command': 'pause'})
                rejected(client, command_request('guest ping'))
                client.request({'command': 'resume'})
                # Disconnect/reconnect must discard stale caches and resynchronize.
                command(guest, 'kill $(cat /tmp/agent.pid)')
                closed = await_status(guest, client, lambda s: not s['connected'])
                assert not closed['ready'] and closed['interfaces'] is None
                start_agent(guest, client)
                command(guest, '/bin/busybox kill -STOP $(cat /tmp/agent.pid)')
                rejected(client, command_request('guest ping'))
                command(guest, '/bin/busybox kill -CONT $(cat /tmp/agent.pid)')
                assert client.request(command_request('guest ping'))['guest']['ready']
                print(manifest['arch'], 'queries, time, binary transfers, pause, timeout and reconnect passed', flush=True)
                command(guest, '/bin/busybox kill -STOP $(cat /tmp/agent.pid)')
                pending = begin_pending(client)
                start = len(guest.stdout)
                with Client(monitor) as lifecycle:
                    lifecycle.request({'command': 'reset'})
                expect_cancelled(client, pending)
                guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
                reset = await_status(guest, client, lambda s: s['driver_ready'])
                assert not reset['connected'] and not reset['ready'] and reset['interfaces'] is None
                start_agent(guest, client)
                print(manifest['arch'], 'reset and fresh agent connection passed', flush=True)
                start = len(guest.stdout)
                rebooted = client.request(command_request('guest reboot'))['guest']
                assert rebooted['phase'] == 'complete' and rebooted['power_phase'] == 'rebooted', rebooted
                guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
                assert b'AGENT_OS_SHUTDOWN' in guest.stdout[start:]
                start_agent(guest, client)
                shutdown = client.request(command_request('guest shutdown'))
                assert shutdown['state'] == 'stopped' and shutdown['guest']['power_phase'] == 'shutdown', shutdown
                guest.finish()
                assert guest.process.returncode == 0
                record.update(passed=True, information=info, network=network, synced=synced,
                              reset=reset, rebooted=rebooted, shutdown=shutdown, elapsed_seconds=time.monotonic() - started)
        finally:
            guest.close()
            result_file.write_text(json.dumps(record, indent=2) + '\n')
    print(manifest['arch'], 'QEMU Guest Agent acceptance passed', flush=True)


if __name__ == '__main__':
    main()
