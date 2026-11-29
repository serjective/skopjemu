#!/usr/bin/env python3
"""Linux virtio-console and upstream QEMU Guest Agent acceptance.

--agent-initrd supplies the pinned /usr/bin/qemu-ga and dependency overlay built
by build_guest_agent_fixture.py; no protocol substitute is used in this test.
"""
import argparse
import json
from pathlib import Path
import shutil
import stat
import re
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue
from build_linux_initramfs import entry, INIT


def control_fixture():
    """Map QGA shutdown/hwclock entry points to BusyBox commands without substituting agent replies."""
    init = INIT[:INIT.index(b'exec setsid')] + b'exec /bin/busybox init\n'
    files = [
        ('sbin', stat.S_IFDIR | 0o755, b''),
        ('init', stat.S_IFREG | 0o755, init),
        ('etc/inittab', stat.S_IFREG | 0o644,
         b'ttyAMA0::respawn:/bin/sh -i\n::shutdown:/bin/sh /etc/agent-shutdown\n'),
        ('etc/agent-shutdown', stat.S_IFREG | 0o755,
         b'#!/bin/sh\necho AGENT_OS_SHUTDOWN\n/bin/busybox sync\n'),
        ('sbin/hwclock', stat.S_IFLNK | 0o777, b'/bin/busybox'),
        ('sbin/shutdown', stat.S_IFREG | 0o755,
         b'#!/bin/sh\n[ "$1" = -h ] || exit 1\ncase "$2" in\n'
         b' -P) exec /bin/busybox poweroff;;\n -r) exec /bin/busybox reboot;;\n *) exit 1;;\nesac\n'),
    ]
    # Independent cpio inode namespace; no hard links or persistent guest disks.
    return b''.join(entry(name, mode, data, inode=3000 + index)
                    for index, (name, mode, data) in enumerate(files + [('TRAILER!!!', 0, b'')]))


def guest_seconds(guest):
    output = issue(guest, 'echo CLOCK=$(/bin/busybox date +%s)')
    return int(re.search(rb'CLOCK=(\d+)', output).group(1))


def await_status(guest, client, predicate, timeout=15):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        guest.pump(.02)
        last = client.request(command_request('guest status'))['guest']
        if predicate(last):
            return last
    diagnostic = issue(guest, 'cat /tmp/agent.log; /bin/busybox ps')
    raise AssertionError(f'guest-agent status timed out: {last}; guest={diagnostic!r}; stderr={bytes(guest.stderr)!r}')


def start_agent(guest, blocked=None):
    # A virtio device number depends on enumeration order. Match the advertised
    # port name as udev does, never assume /dev/vport0p0 in this minimal initrd.
    issue(guest, 'for port in /sys/class/virtio-ports/*; do if [ "$(cat "$port/name")" = org.qemu.guest_agent.0 ]; then /bin/busybox ln -sf /dev/${port##*/} /tmp/agent-port; fi; done')
    option = f' --block-rpcs={blocked}' if blocked else ''
    issue(guest, '/bin/busybox mkdir -p /tmp/qga; /usr/bin/qemu-ga -m virtio-serial -p /tmp/agent-port -t /tmp/qga -f /tmp/agent.pid -l /tmp/agent.log -d' + option)


def begin_pending(client, command='guest.network'):
    identifier = client.next_id
    client.next_id += 1
    client.socket.sendall(json.dumps({'id': identifier, 'command': command}).encode() + b'\n')
    deadline = time.monotonic() + 5
    while True:
        reply = client.receive(deadline)
        if reply.get('id') == identifier:
            assert reply.get('accepted'), reply
            return identifier


def expect_cancelled(client, identifier):
    deadline = time.monotonic() + 5
    while True:
        reply = client.receive(deadline)
        if reply.get('id') == identifier:
            assert reply.get('event') == 'completed' and not reply['success'], reply
            return


def run(args, cpus, stop_only=False):
    with tempfile.TemporaryDirectory(prefix='guest-agent-', dir=ROOT / 'build') as directory:
        directory = Path(directory)
        initrd = directory / 'agent.cpio'
        initrd.write_bytes(args.initrd.read_bytes() + args.agent_initrd.read_bytes() + control_fixture())
        monitor = directory / 'monitor'
        firmware = []
        if args.firmware:
            variables = directory / 'vars.fd'
            shutil.copyfile(args.variables_template, variables)
            firmware = ['--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables)]
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', str(cpus),
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(initrd),
                       '--guest-agent', '--net', 'user', '--monitor-dir', str(monitor),
                       '--timeout-ms', '180000', *firmware])
        try:
            guest.expect(PROMPT, timeout=45)
            with Client(monitor) as client:
                initial = await_status(guest, client, lambda s: s['driver_ready'])
                assert not initial['connected'] and not initial['ready']
                assert b'0x1043' in issue(guest, 'cat /sys/bus/pci/devices/0000:00:09.0/device')
                name = issue(guest, 'cat /sys/class/virtio-ports/*/name')
                assert b'org.qemu.guest_agent.0' in name, (name, issue(guest, 'ls /dev/vport*; ls /sys/class/virtio-ports; /bin/busybox dmesg | /bin/busybox tail -n 12'))
                issue(guest, '/bin/busybox ip link set eth0 up; /bin/busybox ip addr add 10.0.2.15/24 dev eth0')
                try:
                    client.request(command_request('guest ping'))
                    raise AssertionError('query accepted with no agent connected')
                except MonitorError:
                    pass
                start_agent(guest)
                ready = await_status(guest, client, lambda s: s['ready'])
                if stop_only:
                    # An OS may accept a power request without actually exiting.
                    # The real QGA still sends no success response. A host quit
                    # must cancel this request instead of treating EOF as proof.
                    issue(guest, "printf '#!/bin/sh\\nexit 0\\n' > /sbin/shutdown")
                    pending = begin_pending(client, 'guest.shutdown')
                    await_status(guest, client, lambda s: s['power_phase'] == 'delivered')
                    with Client(monitor) as lifecycle:
                        lifecycle.request({'command': 'quit'})
                    expect_cancelled(client, pending)
                    guest.finish()
                    assert guest.process.returncode == 0
                    return {'cpus': cpus, 'host_stop_cancelled_delivered_power': True}
                ping = client.request(command_request('guest ping'))['guest']
                assert ping['phase'] == 'complete' and ping['ready']
                information = client.request(command_request('guest info'))['guest']
                assert information['information']['version'] == '10.0.0'
                capabilities = {item['name']: item for item in information['information']['supported_commands']}
                assert capabilities['guest-shutdown']['enabled'] and not capabilities['guest-shutdown']['success-response']
                assert capabilities['guest-set-time']['enabled'] and capabilities['guest-set-time']['success-response']
                changed_clock = issue(guest, '/bin/busybox date -s "2024-01-01 00:00:00"')
                assert guest_seconds(guest) < time.time() - 86400, changed_clock
                before = time.time_ns()
                synced = client.request(command_request('guest time sync'))['guest']
                assert before <= synced['synced_time_ns'] <= time.time_ns()
                assert abs(guest_seconds(guest) - time.time()) < 5
                rtc = issue(guest, 'echo RTC=$(cat /sys/class/rtc/rtc0/since_epoch)')
                assert abs(int(re.search(rb'RTC=(\d+)', rtc).group(1)) - time.time()) < 5
                # A failed RTC helper can follow a successful system-clock
                # change. Report the error without claiming or retrying success.
                issue(guest, '/bin/busybox mv /sbin/hwclock /sbin/hwclock.saved')
                try:
                    client.request(command_request('guest time sync'))
                    raise AssertionError('missing hwclock helper reported success')
                except MonitorError:
                    failed_time = client.request(command_request('guest status'))['guest']
                    assert failed_time['phase'] == 'failed' and failed_time['error']
                issue(guest, '/bin/busybox mv /sbin/hwclock.saved /sbin/hwclock')
                network = client.request(command_request('guest network'))['guest']
                eth0 = next(item for item in network['interfaces'] if item['name'] == 'eth0')
                assert any(ip['ip-address'] == '10.0.2.15' and ip['prefix'] == 24 for ip in eth0['ip-addresses'])
                assert network['network_age_ms'] < 5000
                # Live changes must be queried, never inferred from --net settings.
                issue(guest, '/bin/busybox ip addr del 10.0.2.15/24 dev eth0; /bin/busybox ip addr add 192.0.2.42/24 dev eth0')
                newer = client.request(command_request('guest network'))['guest']
                eth0 = next(item for item in newer['interfaces'] if item['name'] == 'eth0')
                assert any(ip['ip-address'] == '192.0.2.42' for ip in eth0['ip-addresses'])
                # A hung service must fail promptly; resynchronization after it
                # resumes must discard stale replies before returning fresh data.
                issue(guest, '/bin/busybox kill -STOP $(cat /tmp/agent.pid)')
                began = time.monotonic()
                try:
                    client.request(command_request('guest ping'))
                    raise AssertionError('hung agent answered a ping')
                except MonitorError:
                    assert time.monotonic() - began < 15
                issue(guest, '/bin/busybox kill -CONT $(cat /tmp/agent.pid)')
                assert client.request(command_request('guest ping'))['guest']['ready']
                client.request({'command': 'pause'})
                try:
                    client.request(command_request('guest network'))
                    raise AssertionError('paused VM accepted guest query')
                except MonitorError:
                    pass
                client.request({'command': 'resume'})
                issue(guest, '/bin/busybox kill $(cat /tmp/agent.pid)')
                closed = await_status(guest, client, lambda s: not s['connected'])
                assert not closed['ready'] and closed['interfaces'] is None
                start_agent(guest, blocked='guest-shutdown,guest-set-time')
                await_status(guest, client, lambda s: s['ready'])
                for command in ('guest shutdown', 'guest reboot', 'guest time sync'):
                    try:
                        client.request(command_request(command))
                        raise AssertionError(f'disabled operation succeeded: {command}')
                    except MonitorError:
                        failed = client.request(command_request('guest status'))['guest']
                        assert failed['phase'] == 'failed' and failed['information']
                issue(guest, '/bin/busybox kill $(cat /tmp/agent.pid)')
                await_status(guest, client, lambda s: not s['connected'])
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                issue(guest, '/bin/busybox kill -STOP $(cat /tmp/agent.pid)')
                pending = begin_pending(client)
                start = len(guest.stdout)
                with Client(monitor) as lifecycle:
                    lifecycle.request({'command': 'reset'})
                expect_cancelled(client, pending)
                guest.expect(PROMPT, start=start, timeout=45)
                reset = await_status(guest, client, lambda s: s['driver_ready'])
                assert not reset['connected'] and not reset['ready'] and reset['interfaces'] is None
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                issue(guest, "printf '#!/bin/sh\\nexit 0\\n' > /sbin/shutdown")
                pending = begin_pending(client, 'guest.reboot')
                await_status(guest, client, lambda s: s['power_phase'] == 'delivered')
                start = len(guest.stdout)
                with Client(monitor) as lifecycle:
                    lifecycle.request({'command': 'reset'})
                expect_cancelled(client, pending)
                guest.expect(PROMPT, start=start, timeout=45)
                cancelled = client.request(command_request('guest status'))['guest']
                assert cancelled['power_phase'] == 'cancelled'
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                # A genuine OS reboot must produce a guest-originated reset,
                # retain the accepted completion across device teardown, and
                # require a fresh agent connection in the next boot.
                start = len(guest.stdout)
                rebooted = client.request(command_request('guest reboot'))['guest']
                assert rebooted['power_phase'] == 'rebooted' and rebooted['phase'] == 'complete'
                guest.expect(PROMPT, start=start, timeout=45)
                assert b'AGENT_OS_SHUTDOWN' in guest.stdout[start:]
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                shutdown = client.request(command_request('guest shutdown'))
                assert shutdown['guest']['power_phase'] == 'shutdown'
                assert shutdown['guest']['phase'] == 'complete' and shutdown['state'] == 'stopped'
                guest.finish()
                assert guest.process.returncode == 0
                return {'cpus': cpus, 'peer': 'qemu-ga',
                        'initial': initial, 'ready': ready, 'network': network, 'changed': newer, 'reset': reset,
                        'information': information, 'synced': synced, 'rebooted': rebooted, 'shutdown': shutdown}
        finally:
            guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--agent-initrd', required=True, type=Path)
    parser.add_argument('--firmware', type=Path)
    parser.add_argument('--variables-template', type=Path)
    args = parser.parse_args()
    if bool(args.firmware) != bool(args.variables_template):
        parser.error('firmware and variables-template must be supplied together')
    results = []
    for cpus in (1, 4):
        results.append(run(args, cpus))
        print(f'guest agent {cpus} CPU: queries, capabilities, clock/RTC, errors, disabled controls, timeout, reconnect, reset, OS reboot/shutdown PASS', flush=True)
    results.append(run(args, 4, stop_only=True))
    print('guest agent: host quit cancels a delivered OS shutdown request PASS', flush=True)
    boot = 'uefi' if args.firmware else 'direct'
    (ROOT / 'build' / f'{args.binary.parent.name}-guest-agent-{boot}.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
