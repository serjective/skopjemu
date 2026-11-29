#!/usr/bin/env python3
"""Real TCP/UDP host-to-guest forwarding and listener lifecycle acceptance."""
import argparse
import hashlib
from pathlib import Path
import socket
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT, ROOT
from test_linux_network import command, configure

# Arbitrary unprivileged guest service ports, separate from host ports selected
# by the OS. The fixture needs only BusyBox nc with TCP/UDP listen and -e support.
TCP_SERVICE = 4444
UDP_SERVICE = 4445
PAYLOAD = hashlib.shake_256(b'Skopjemu inbound forwarding').digest(256 * 1024)


def services(guest):
    configure(guest)
    command(guest, f'/bin/busybox nc -lk -p {TCP_SERVICE} -e /bin/cat >/tmp/tcp.log 2>&1 &', PROMPT)
    command(guest, f'/bin/busybox nc -u -l -p {UDP_SERVICE} -e /bin/cat >/tmp/udp.log 2>&1 &', PROMPT)
    # Confirm actual guest listeners, not merely that the shell launched jobs.
    deadline = time.monotonic() + 5
    while True:
        report = command(guest, 'cat /proc/net/tcp /proc/net/udp; echo SERVICES', b'\r\nSERVICES\r\n')
        # proc/net encodes port numbers as uppercase hexadecimal u16 values.
        if f':{TCP_SERVICE:04X}'.encode() in report and f':{UDP_SERVICE:04X}'.encode() in report:
            return
        assert time.monotonic() < deadline, report


def receive_exact(connection, count):
    result = bytearray()
    while len(result) < count:
        chunk = connection.recv(count - len(result))
        assert chunk, 'forwarded connection closed early'
        result.extend(chunk)
    return bytes(result)


def tcp_echo(port, payload=PAYLOAD):
    with socket.create_connection(('127.0.0.1', port), timeout=5) as connection:
        # Alternate writes/reads to avoid relying on a large host socket buffer.
        for start in range(0, len(payload), 8192):
            part = payload[start:start + 8192]
            connection.sendall(part)
            assert receive_exact(connection, len(part)) == part
        connection.shutdown(socket.SHUT_WR)
        assert connection.recv(1) == b'', 'guest did not observe TCP half-close'


def udp_echo(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(5)
        connection.connect(('127.0.0.1', port))
        for size in (1, 31, 1200): # below IPv4/UDP payload MTU; no fragmentation
            payload = PAYLOAD[:size]
            connection.send(payload)
            assert connection.recv(2048) == payload


def disconnected(connection):
    connection.settimeout(3)
    try:
        assert connection.recv(1) == b'', 'old connection survived reset'
    except ConnectionResetError:
        pass


def pause(guest):
    start = len(guest.stderr)
    guest.send(b'\x01p')
    guest.expect(b'Paused', start=start, diagnostic=True, timeout=3)
    # The terminal acknowledges enqueueing the command. Wait for the worker's
    # checkpoint before asserting that guest traffic has stopped progressing.
    until = time.monotonic() + 0.1
    while time.monotonic() < until:
        guest.pump(0.01)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    port, alias = available_port(), available_port()
    assert port != alias
    guest = Guest([str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()),
        '--initrd', str(args.initrd.resolve()), '--net', 'user',
        '--hostfwd', f'tcp::{port}-:{TCP_SERVICE}',
        '--hostfwd', f'udp::{port}-:{UDP_SERVICE}',
        '--hostfwd', f'tcp:127.0.0.1:{alias}-10.0.2.15:{TCP_SERVICE}',
        '--timeout-ms', '100000'], tty=True)
    try:
        guest.expect(PROMPT)
        services(guest)
        tcp_echo(port)
        tcp_echo(alias, PAYLOAD[:2048])
        udp_echo(port)

        with socket.create_connection(('127.0.0.1', port), timeout=5) as connection:
            connection.sendall(b'before-pause')
            assert receive_exact(connection, 12) == b'before-pause'
            pause(guest)
            connection.sendall(b'after-pause')
            connection.settimeout(0.2)
            try:
                reply = connection.recv(11)
                raise AssertionError(('guest replied while paused', reply))
            except socket.timeout:
                pass
            guest.send(b'\x01p')
            connection.settimeout(5)
            assert receive_exact(connection, 11) == b'after-pause'

        # Linux unbind/bind performs an actual virtio Status=0 device reset,
        # without replacing the machine/host UserNet owner. Rules must replay.
        with socket.create_connection(('127.0.0.1', port), timeout=5) as old:
            old.sendall(b'before-device-reset')
            assert receive_exact(old, 19) == b'before-device-reset'
            command(guest, 'echo virtio0 >/sys/bus/virtio/drivers/virtio_net/unbind && echo UNBOUND', b'\r\nUNBOUND\r\n')
            disconnected(old)
            command(guest, 'echo virtio0 >/sys/bus/virtio/drivers/virtio_net/bind && echo BOUND', b'\r\nBOUND\r\n')
            configure(guest)
            tcp_echo(port, PAYLOAD[:2048])
            tcp_echo(alias, PAYLOAD[:2048])

        for reset in (b'\x01r', b'reboot -f\n'):
            with socket.create_connection(('127.0.0.1', port), timeout=5) as old:
                old.sendall(b'before-reset')
                assert receive_exact(old, 12) == b'before-reset'
                start = len(guest.stdout)
                guest.send(reset)
                guest.expect(b'SKOPJEMU_LINUX_READY', start=start)
                guest.expect(PROMPT, start=start)
                disconnected(old)
            services(guest)
            tcp_echo(port)
            tcp_echo(alias, PAYLOAD[:2048])
            udp_echo(port)
        guest.send(b'poweroff -f\n')
        guest.finish()
        assert b'failed' not in guest.stderr and b'truncated' not in guest.stderr, guest.stderr
    finally:
        (ROOT / 'build' / f'{args.binary.parent.name}-linux-forwarding.log').write_bytes(guest.stdout)
        guest.close()
    released(port)
    released(alias)
    print('Linux forwarding: TCP/UDP echo, concurrent rules, half-close, pause, device/host/guest reset, listener cleanup')


if __name__ == '__main__':
    main()
