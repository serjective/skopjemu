#!/usr/bin/env python3
"""IPv6 user-network acceptance: SLAAC in a custom prefix, ICMPv6, host access, IPv6 forwarding.

The BusyBox shell kernel builds IPv6 as a module it does not ship, so this
test boots a Debian Arm64 kernel (IPv6 built in) with an initramfs from
scripts/guest-images/build_installer_shell.py --modules virtio_net.
Host services bind ::1 only; no Internet access or host network change.
"""
import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import socket
import tempfile
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT, ROOT
from test_linux_network import DIGEST, PAYLOAD, HttpHandler, Traffic, command

# The installer initramfs keeps its own BusyBox on PATH; the appended full
# BusyBox (with IPv6 ip/ping/nc/wget) is called by path.
BUSYBOX = '/usr/local/bin/busybox'
PREFIX = 'fd00:5:4b'
NET = f'user,ipv6=on,ipv6-net={PREFIX}::/64'
HOST = f'{PREFIX}::2'  # ipv6-host default: the prefix with interface identifier 2
# Modified EUI-64 inverts the MAC U/L bit and inserts ff:fe; Linux uses this without privacy/stable-address mode.
GUEST = f'{PREFIX}:0:53:4bff:fe00:1'
SERVICE = 4444  # guest TCP echo service, as in the IPv4 forwarding tests


class Http6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def global_address(guest):
    # SLAAC needs a Router Advertisement and duplicate address detection.
    deadline = time.monotonic() + 15
    while True:
        report = command(guest, f'{BUSYBOX} ip -6 addr show dev eth0; echo ADDRESSES', b'\r\nADDRESSES\r\n')
        for line in report.splitlines():
            match = re.search(rb'inet6 (' + PREFIX.encode() + rb':[0-9a-f:]+)/64 scope global', line)
            if match and b'tentative' not in line:
                return match.group(1).decode()
        assert time.monotonic() < deadline, report
        time.sleep(0.5)


def echo6(port, payload):
    with socket.create_connection(('::1', port), timeout=5) as connection:
        for start in range(0, len(payload), 8192):
            part = payload[start:start + 8192]
            connection.sendall(part)
            received = bytearray()
            while len(received) < len(part):
                chunk = connection.recv(len(part) - len(received))
                assert chunk, 'forwarded IPv6 connection closed early'
                received.extend(chunk)
            assert bytes(received) == part


def guest_service(guest):
    # -s :: binds the IPv6 wildcard, which also accepts IPv4 in Linux's default.
    command(guest, f'{BUSYBOX} nc -lk -s :: -p {SERVICE} -e /bin/cat >/tmp/tcp.log 2>&1 &', PROMPT)
    for _ in range(50):
        report = command(guest, 'cat /proc/net/tcp6; echo LISTENING', b'\r\nLISTENING\r\n')
        if f':{SERVICE:04X}'.encode() in report:
            return
        time.sleep(0.1)
    raise AssertionError('guest IPv6 TCP service did not start')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True, help='Debian Arm64 kernel with IPv6 built in')
    parser.add_argument('--initrd', type=Path, required=True, help='build_installer_shell.py --modules virtio_net output')
    args = parser.parse_args()
    traffic = Traffic()
    with Http6Server(('::1', 0), HttpHandler) as http, \
            tempfile.TemporaryDirectory(prefix='linux-ipv6-', dir=ROOT / 'build') as temporary:
        http.traffic = traffic
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        directory = Path(temporary) / 'monitor'
        # The netboot initramfs is about 70 MB unpacked; 256 MiB cannot hold it
        # beside the kernel, and an incomplete unpack leaves the installer's /init.
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--ram-mib', '1024', '--net', NET, '--monitor-dir', str(directory),
                       '--timeout-ms', '150000'], tty=True)
        try:
            guest.expect(PROMPT, timeout=60)
            command(guest, f'{BUSYBOX} ip link set eth0 up; echo LINK_UP', b'\r\nLINK_UP\r\n')
            address = global_address(guest)
            assert address == GUEST, address
            # libslirp answers echo for its host address itself (ip6.h in6_equal_host).
            command(guest, f'{BUSYBOX} ping -6 -c 2 -W 2 {HOST}', b'2 packets received')
            # TCP to the host address reaches host ::1.
            command(guest, f'{BUSYBOX} wget -q -O /tmp/packet http://[{HOST}]:{http.server_port}/data && '
                           f'{BUSYBOX} sha256sum /tmp/packet', DIGEST)
            # IPv4 keeps working beside IPv6.
            command(guest, f'{BUSYBOX} ifconfig eth0 10.0.2.15 netmask 255.255.255.0 && '
                           f'{BUSYBOX} ping -c 2 -W 2 10.0.2.2', b'2 packets received')
            guest_service(guest)
            port = available_port(socket.AF_INET6)
            with Client(directory, timeout=10) as client:
                rule = f'tcp:[::1]:{port}-[{address}]:{SERVICE}'
                client.request(command_request(f'net forward add {rule}'))
                status = client.request(command_request('net status'))['network']
                assert {'protocol': 'tcp', 'host_address': '::1', 'host_port': port,
                        'guest_address': address, 'guest_port': SERVICE} in status['forwards'], status
                assert status['user']['ipv6'] == {'prefix': f'{PREFIX}::', 'prefix_length': 64,
                                                  'host': HOST, 'dns': f'{PREFIX}::3'}, status
                echo6(port, PAYLOAD[:256 * 1024])
                # IPv6 rules always name their guest.
                try:
                    client.request(command_request(f'net forward add tcp:[::1]:{port + 1}-:{SERVICE}'))
                except MonitorError as error:
                    assert 'explicit [guest-address]' in str(error), error
                else:
                    raise AssertionError('accepted an IPv6 rule without a guest address')
                client.request(command_request(f'net forward remove tcp:[::1]:{port}'))
            released(port, socket.AF_INET6)
            guest.send(b'poweroff -f\n')
            guest.finish()
        finally:
            guest.close()
            http.shutdown()
            thread.join()
    assert not traffic.errors, traffic.errors
    print('linux user IPv6: SLAAC in ipv6-net, ICMPv6 to the host address, TCP to host ::1, '
          'live IPv6 forwarding through the monitor, IPv4 alongside')


if __name__ == '__main__':
    main()
