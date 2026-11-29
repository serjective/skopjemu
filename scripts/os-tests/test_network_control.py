#!/usr/bin/env python3
"""Live network edits, cable state, rollback and reset through the host monitor."""
import argparse
from pathlib import Path
import socket
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_forwarding import available_port, bound_socket, released
from test_host_monitor import running, stop, until
from test_linux import Guest, PROMPT, ROOT
from test_linux_network import command
from test_linux_forwarding import (services, tcp_echo, udp_echo, receive_exact,
                                   disconnected, TCP_SERVICE, UDP_SERVICE)


def request(client, text):
    return client.request(command_request(text))


def rejected(client, operation, reason=None):
    try:
        client.request(operation)
    except MonitorError as error:
        if reason:
            assert reason in str(error), error
    else:
        raise AssertionError(('accepted invalid network change', operation))


def net(client):
    return request(client, 'net status')['network']


def unchanged(client, before):
    after = net(client)
    assert after['forwards'] == before['forwards'], after
    assert after['link_up'] == before['link_up'], after
    assert after['available'], after


def no_driver(binary, root):
    # A spin guest never negotiates virtio. Host-only controls must still work
    # on both CPU backends, without granting any guest queue/DMA activity.
    for backend, enabled in (('interp', False), ('interp', True), ('hvf', True)):
        directory = root / f'{backend}-{enabled}'
        port = available_port()
        process = running(binary, directory, backend, ['--net', 'user'] if enabled else [])
        try:
            until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
            assert process.poll() is None, process.stderr.read()
            with Client(directory, timeout=5) as client:
                until(lambda: request(client, 'status')['state'] == 'running')
                status = net(client)
                assert status['enabled'] == enabled and status['available'] == enabled, status
                if not enabled:
                    assert status['backend'] == 'none' and not status['link_up'], status
                    rejected(client, command_request('net link up'), 'not available')
                else:
                    for invalid in (
                        {'command': 'net.link'}, {'command': 'net.link', 'mode': 'toggle'},
                        {'command': 'net.link', 'mode': 'down', 'path': '/unused'},
                        {'command': 'net.forward.add'},
                        {'command': 'net.forward.add', 'rule': 'tcp::0-:22'},
                        {'command': 'net.forward.add', 'rule': 'tcp::22-:22', 'target_mib': 1},
                        {'command': 'net.forward.remove', 'rule': 'tcp::22-:22'},
                        {'command': 'net.status', 'rule': 'tcp::22'},
                        {'command': 'net.status', 'mode': 'up'},
                        {'command': 'status', 'rule': 'tcp::22'}):
                        rejected(client, invalid)
                    added = request(client, f'net forward add tcp::{port}-:22')['network']
                    assert added['phase'] == 'complete' and added['forwards'] == [{
                        'protocol': 'tcp', 'host_address': '127.0.0.1', 'host_port': port,
                        'guest_address': '10.0.2.15', 'guest_port': 22}], added
                    assert not request(client, 'net link down')['network']['link_up']
                    request(client, 'pause')
                    rejected(client, command_request('net link up'), 'unpaused')
                    request(client, 'resume')
                    request(client, 'reset')
                    status = net(client)
                    assert not status['link_up'] and status['forwards'] == added['forwards'], status
                    request(client, f'net forward remove tcp::{port}')
                    released(port)
                request(client, 'quit')
            process.wait(timeout=5)
            assert process.returncode == 0, process.stderr.read()
        finally:
            stop(process)
        released(port)


def carrier(guest, expected):
    report = command(guest, 'cat /sys/class/net/eth0/carrier; echo CARRIER', b'\r\nCARRIER\r\n')
    assert f'\r\n{expected}\r\n'.encode() in report, report


def offline_interface(guest):
    # DHCP needs a live cable; bring the interface up locally to inspect carrier
    # while verifying that a reset preserved the disconnected state.
    command(guest, '/bin/busybox ifconfig eth0 10.0.2.15 netmask 255.255.255.0 up; echo IF_UP', b'\r\nIF_UP\r\n')


def linux(binary, kernel, initrd, root, machine, cpus):
    directory = root / f'{machine}-{cpus}'
    port = available_port()
    guest = Guest([str(binary.resolve()), '--kernel', str(kernel.resolve()),
        '--initrd', str(initrd.resolve()), '--machine', machine, '--cpus', str(cpus),
        '--net', 'user', '--monitor-dir', str(directory), '--timeout-ms', '100000'], tty=True)
    try:
        guest.expect(PROMPT)
        services(guest)
        with Client(directory, timeout=10) as client:
            request(client, f'net forward add tcp::{port}-:{TCP_SERVICE}')
            request(client, f'net forward add udp::{port}-:{UDP_SERVICE}')
            tcp_echo(port)
            udp_echo(port)
            before = net(client)
            with socket.create_connection(('127.0.0.1', port), timeout=5) as connection:
                connection.sendall(b'before-edit')
                assert receive_exact(connection, 11) == b'before-edit'
                # Occupied TCP and UDP edits must preserve all committed rules
                # and an already accepted TCP connection, without backend reset.
                for protocol, kind in (('tcp', socket.SOCK_STREAM), ('udp', socket.SOCK_DGRAM)):
                    with bound_socket(kind) as occupied:
                        busy = occupied.getsockname()[1]
                        rejected(client, command_request(f'net forward add {protocol}::{busy}-:22'), 'already in use')
                        unchanged(client, before)
                rejected(client, command_request(f'net forward add tcp:0.0.0.0:{port}-:80'), 'overlapping')
                rejected(client, command_request(f'net forward remove tcp:0.0.0.0:{port}'), 'does not exist')
                unchanged(client, before)
                connection.sendall(b'after-failed-edit')
                assert receive_exact(connection, 17) == b'after-failed-edit'
                request(client, f'net forward remove tcp::{port}')
                # libslirp removes the listening socket, not accepted sockets.
                connection.sendall(b'after-remove')
                assert receive_exact(connection, 12) == b'after-remove'
                with bound_socket(socket.SOCK_STREAM, port):
                    pass
                request(client, f'net forward add tcp::{port}-:{TCP_SERVICE}')
            tcp_echo(port, b'readded')
            request(client, f'net forward remove udp::{port}')
            with bound_socket(socket.SOCK_DGRAM, port):
                pass
            rejected(client, command_request(f'net forward remove udp::{port}'), 'does not exist')
            request(client, f'net forward add udp::{port}-:{UDP_SERVICE}')

            with socket.create_connection(('127.0.0.1', port), timeout=5) as connection:
                connection.sendall(b'before-link-down')
                assert receive_exact(connection, 16) == b'before-link-down'
                down = request(client, 'net link down')['network']
                assert down['available'] and not down['link_enabled'] and not down['link_up'], down
                carrier(guest, 0)
                connection.sendall(b'during-link-down')
                connection.settimeout(0.3)
                try:
                    result = connection.recv(16)
                    raise AssertionError(('traffic passed disconnected cable', result))
                except socket.timeout:
                    pass
                assert request(client, 'net link up')['network']['link_up']
                carrier(guest, 1)
                connection.settimeout(5)
                assert receive_exact(connection, 16) == b'during-link-down'
            request(client, 'pause')
            rejected(client, command_request(f'net forward remove tcp::{port}'), 'unpaused')
            request(client, 'resume')
            tcp_echo(port, b'after-pause')

            # A device reset destroys sockets but replays only committed edits.
            request(client, 'net link down')
            command(guest, 'NETDEV=$(basename $(readlink /sys/class/net/eth0/device)); '
                    'echo "$NETDEV" >/sys/bus/virtio/drivers/virtio_net/unbind; '
                    'echo "$NETDEV" >/sys/bus/virtio/drivers/virtio_net/bind; echo REBOUND', b'\r\nREBOUND\r\n')
            offline_interface(guest)
            carrier(guest, 0)
            unchanged(client, dict(before, link_up=False))
            request(client, 'net link up')
            tcp_echo(port, b'after-device-reset')
            for reset in ('host', 'guest'):
                with socket.create_connection(('127.0.0.1', port), timeout=5) as old:
                    old.sendall(b'before-reset')
                    assert receive_exact(old, 12) == b'before-reset'
                    request(client, 'net link down')
                    start = len(guest.stdout)
                    if reset == 'host':
                        request(client, 'reset')
                    else:
                        guest.send(b'reboot -f\n')
                    guest.expect(b'SKOPJEMU_LINUX_READY', start=start)
                    guest.expect(PROMPT, start=start)
                    disconnected(old)
                offline_interface(guest)
                carrier(guest, 0)
                status = net(client)
                assert not status['link_up'] and status['forwards'] == before['forwards'], status
                request(client, 'net link up')
                services(guest)
                tcp_echo(port)
                udp_echo(port)
        guest.send(b'poweroff -f\n')
        guest.finish()
        assert b'failed' not in guest.stderr, guest.stderr
    finally:
        (ROOT / 'build' / f'{binary.parent.name}-network-control-{cpus}.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()
    released(port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='netmon-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        no_driver(args.binary, root)
        for machine, cpus in (('virt-aarch64-v1', 1), ('virt-aarch64-v2', 4)):
            linux(args.binary, args.kernel, args.initrd, root, machine, cpus)
    print('Network monitor: driver-unready controls, TCP/UDP edits, bind rollback, live connections, link state, pause, device/host/guest reset; MMIO and 4-CPU PCI')


if __name__ == '__main__':
    main()
