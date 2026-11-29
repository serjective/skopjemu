#!/usr/bin/env python3
"""CLI and host listener checks; all sockets bind only to host loopback."""
import argparse
from pathlib import Path
import socket
import subprocess
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT


def bound_socket(kind, port=0, family=socket.AF_INET):
    sock = socket.socket(family, kind)
    try:
        # Permit reuse after accepted TCP connections enter TIME_WAIT, while a
        # live listener still prevents another exclusive bind to this endpoint.
        if kind == socket.SOCK_STREAM:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            # Match Skopjemu's IPv6 listeners, which never accept IPv4.
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind(('::1' if family == socket.AF_INET6 else '127.0.0.1', port))
        if kind == socket.SOCK_STREAM:
            sock.listen()
        return sock
    except BaseException:
        sock.close()
        raise


def available_port(family=socket.AF_INET):
    with bound_socket(socket.SOCK_STREAM, family=family) as tcp:
        port = tcp.getsockname()[1]
        # Pick a number available in both independent protocol port spaces.
        with bound_socket(socket.SOCK_DGRAM, port, family):
            return port


def released(port, family=socket.AF_INET):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        with bound_socket(kind, port, family):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    binary = str(parser.parse_args().binary.resolve())
    image = str(ROOT / 'build/guests/spin.elf')
    base = [binary, '--image', image]
    invalid = [(['--hostfwd'], b'option requires a value'),
               (['--hostfwd', 'tcp::2222-:22'], b'requires --net user'),
               (['--net', 'user', '--hostfwd', 'tcp::0-:22'], b'between 1 and 65535'),
               (['--net', 'user', '--hostfwd', 'tcp::2222-:22', '--hostfwd',
                 'tcp:0.0.0.0:2222-:80'], b'overlapping hostfwd'),
               (['--net', 'user', '--hostfwd', 'tcp:[::1]:2222-[fec0::15]:22'], b'require ipv6=on'),
               (['--net', 'user,ipv6=on', '--hostfwd', 'tcp:[::1]:2222-:22'], b'explicit [guest-address]'),
               (['--net', 'user,ipv6=on', '--hostfwd', 'tcp:[::1]:2222-10.0.2.15:22'], b'same IP version'),
               (['--net', 'user,restrict=on', '--hostfwd', 'udp::5353-:53'], b'restrict=on'),
               (['--net', 'user,net=10.0.2.0/28'], b'prefix length must be from 8 to 27'),
               (['--net', 'user,dhcp=off,hostname=guest'], b'need dhcp=on'),
               (['--net', 'user,ipv6-net=fd00::/64'], b'require ipv6=on')]
    for options, expected in invalid:
        result = subprocess.run([*base, *options], capture_output=True, timeout=5)
        assert result.returncode == 2 and expected in result.stderr and not result.stdout, result

    for backend in ('interp', 'jit', 'hvf'):
        # Failure on the second rule must close the first listener, and happen
        # before running the guest. Cover both native TCP and UDP bind failures.
        for protocol, kind in (('tcp', socket.SOCK_STREAM), ('udp', socket.SOCK_DGRAM)):
            with bound_socket(kind) as occupied:
                busy = occupied.getsockname()[1]
                first = available_port()
                assert first != busy
                result = subprocess.run([*base, '--backend', backend, '--net', 'user',
                    '--hostfwd', f'tcp::{first}-:22', '--hostfwd', f'{protocol}::{busy}-:80'],
                    capture_output=True, timeout=5)
                assert result.returncode == 1 and b'already in use' in result.stderr, result
                assert not result.stdout, result.stdout
                released(first)
        # The same for an occupied IPv6 endpoint after an installed IPv4 rule.
        with bound_socket(socket.SOCK_STREAM, family=socket.AF_INET6) as occupied:
            busy = occupied.getsockname()[1]
            first = available_port()
            result = subprocess.run([*base, '--backend', backend, '--net', 'user,ipv6=on',
                '--hostfwd', f'tcp::{first}-:22', '--hostfwd', f'tcp:[::1]:{busy}-[fec0::15]:80'],
                capture_output=True, timeout=5)
            assert result.returncode == 1 and b'already in use' in result.stderr, result
            released(first)

        port = available_port()
        # One port number in both families: IPv6 listeners are IPv6-only.
        port6 = port
        try:
            released(port6, socket.AF_INET6)
        except OSError:
            port6 = available_port(socket.AF_INET6)
        guest = Guest([*base, '--backend', backend, '--net', 'user,ipv6=on,ipv6-net=fd00:5::/64', '--hostfwd',
                       f'tcp::{port}-:22', '--hostfwd', f'udp::{port}-:22',
                       '--hostfwd', f'tcp:[::1]:{port6}-[fd00:5::15]:22',
                       '--timeout-ms', '15000'], tty=True)
        try:
            # The main-thread pause message alone does not prove the worker
            # reached execution. A listener connection also proves installation.
            for address, listening in (('127.0.0.1', port), ('::1', port6)):
                deadline = time.monotonic() + 5
                while True:
                    try:
                        connection = socket.create_connection((address, listening), timeout=0.1)
                        connection.close()
                        break
                    except OSError:
                        guest.pump(0.01)
                        assert time.monotonic() < deadline, guest.stderr
            guest.send(b'\x01x')
            guest.finish()
            assert b'failed' not in guest.stderr, guest.stderr
        finally:
            guest.close()
        released(port)
        released(port6, socket.AF_INET6)
    print('host forwarding: CLI errors, TCP/UDP and IPv6 conflicts, partial-open cleanup, IPv4/IPv6 listeners, '
          'interpreter/HVF startup and shutdown')


if __name__ == '__main__':
    main()
