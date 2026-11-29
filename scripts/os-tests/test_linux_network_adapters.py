#!/usr/bin/env python3
"""Several virtio-net adapters on one virt-aarch64-v2 Linux guest.

The guest has a user network at 00:02.0, a datagram link at 00:02.1 to a
virt-aarch64-v1 peer, and a second user network on 10.0.3.0/24 at 00:02.2.
Checks, with expectations written out independently of the Yugo code:
- each adapter is a function of slot 2, with the multi-function Header Type
  bit (0x80, PCI Local Bus 3.0 §6.2.1) on every function;
- each interface, found through its PCI function in sysfs, has the expected
  MAC: 02:53:4b:00:00:(function + 1) for a user network without mac=, and
  02:53:4b plus SHA-256(local path)[:3] for the datagram link;
- DHCP and a download from a loopback host server on both user networks;
- ping across the datagram link in both directions;
- a forwarding rule on each user network (one at launch, one added live);
- net.link with adapter= drops only that interface's carrier;
- with --intx, all functions share slot 2's INTA (INTID 37) instead of MSI-X.
Host services bind loopback; the link uses RFC 5737 TEST-NET-1 addresses.
"""
import argparse
import hashlib
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import re
import tempfile
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, command_request
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT
from test_linux_forwarding import TCP_SERVICE, tcp_echo
from test_linux_network import DIGEST, HttpHandler, Traffic, command

MAC_PREFIX = bytes((0x02, 0x53, 0x4B))
NETMASK = '255.255.255.0'
ROUTER_LINK, PEER_LINK = '192.0.2.1', '192.0.2.2'
# Slot 2 INTA: the board swizzles (slot + pin) % 4 = 2 onto root line 2,
# GIC INTID 35 + 2 (src/machines/virt/pci/pci.yugo).
SLOT_2_INTA_INTID = 37
BOOT_SECONDS = 90


def derived_mac(path):
    octets = MAC_PREFIX + hashlib.sha256(str(path).encode()).digest()[:3]
    return ':'.join(f'{octet:02x}' for octet in octets)


def interface(guest, function):
    report = command(guest, f'for f in /sys/bus/pci/devices/0000:00:02.{function}/virtio*/net/*; do echo IF=${{f##*/}}; done',
                     b'IF=')
    found = re.search(rb'\r\nIF=(eth\d+)\r\n', report)
    assert found, report
    return found.group(1).decode()


def check_function(guest, function, expected_mac):
    name = interface(guest, function)
    report = command(guest, f'/bin/busybox hexdump -s 14 -n 1 -e \'1/1 "HEADER=%02x\\n"\' '
                            f'/sys/bus/pci/devices/0000:00:02.{function}/config; cat /sys/class/net/{name}/address',
                     b'HEADER=')
    assert b'HEADER=80' in report, report
    assert expected_mac.encode() in report, (expected_mac, report)
    return name


def carrier(guest, name):
    report = command(guest, f'cat /sys/class/net/{name}/carrier; echo CARRIER', b'\r\nCARRIER\r\n')
    return b'\r\n1\r\nCARRIER' in report


def lease(guest, name, address):
    command(guest, f'/bin/busybox udhcpc -i {name} -q -n -t 3 -T 1 -s /etc/udhcpc.script && echo DHCP_OK', b'\r\nDHCP_OK\r\n')
    report = command(guest, f'/bin/busybox ifconfig {name}; echo SHOWN', b'\r\nSHOWN\r\n')
    assert f'inet addr:{address}'.encode() in report, report


def ping(guest, address):
    for _ in range(10):
        report = command(guest, f'/bin/busybox ping -c 2 -W 1 {address} >/dev/null 2>&1; echo PING_RC=$?', b'PING_RC=')
        if b'PING_RC=0' in report:
            return
    raise AssertionError(('no reply', address))


def service(guest):
    command(guest, f'/bin/busybox nc -lk -p {TCP_SERVICE} -e /bin/cat >/tmp/tcp.log 2>&1 &', PROMPT)
    for _ in range(50):
        report = command(guest, 'cat /proc/net/tcp; echo LISTENING', b'\r\nLISTENING\r\n')
        if f':{TCP_SERVICE:04X}'.encode() in report:
            return
        time.sleep(0.1)
    raise AssertionError('guest TCP service did not start')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    parser.add_argument('--intx', action='store_true', help='disable guest MSI to exercise shared INTx on slot 2')
    args = parser.parse_args()
    binary, kernel, initrd = (str(path.resolve()) for path in (args.binary, args.kernel, args.initrd))
    traffic = Traffic()
    # sockaddr_un paths are at most 103 bytes, so the link lives under /tmp.
    with ThreadingHTTPServer(('127.0.0.1', 0), HttpHandler) as http, \
            tempfile.TemporaryDirectory(prefix='sk-adapters-', dir='/tmp') as temporary:
        http.traffic = traffic
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        work = Path(temporary)
        os.chmod(work, 0o700)
        router_sock, peer_sock = work / 'router.sock', work / 'peer.sock'
        forwarded, live = available_port(), available_port()
        router_options = [binary, '--machine', 'virt-aarch64-v2', '--kernel', kernel, '--initrd', initrd,
                          '--net', 'user',
                          '--device', f'virtio-net,backend=dgram,local={router_sock},remote={peer_sock},id=lan',
                          '--device', f'virtio-net,net=10.0.3.0/24,hostfwd=tcp::{forwarded}-:{TCP_SERVICE}',
                          '--monitor-dir', str(work / 'control'), '--timeout-ms', '300000']
        if args.intx:
            router_options += ['--append', 'console=ttyAMA0 rdinit=/init pci=nomsi']
        router = Guest(router_options, tty=True)
        peer = Guest([binary, '--kernel', kernel, '--initrd', initrd, '--net', f'dgram,local={peer_sock},remote={router_sock}',
                      '--timeout-ms', '300000'], tty=True)
        try:
            router.expect(PROMPT, timeout=BOOT_SECONDS)
            peer.expect(PROMPT, timeout=BOOT_SECONDS)
            first = check_function(router, 0, '02:53:4b:00:00:01')
            link = check_function(router, 1, derived_mac(router_sock))
            second = check_function(router, 2, '02:53:4b:00:00:03')
            report = command(router, 'cat /proc/interrupts; echo IRQS', b'\r\nIRQS\r\n')
            if args.intx:
                assert re.search(rb'GICv3\s+' + str(SLOT_2_INTA_INTID).encode() + rb'\s+Level\s+virtio', report), report
            else:
                for function in range(3):
                    assert f'ITS-PCI-MSIX-0000:00:02.{function}'.encode() in report, report
            # Both user networks lease and reach host loopback via their host address.
            lease(router, first, '10.0.2.15')
            command(router, f'/bin/busybox wget -q -O /tmp/a http://10.0.2.2:{http.server_port}/data && '
                            '/bin/busybox sha256sum /tmp/a', DIGEST)
            lease(router, second, '10.0.3.15')
            command(router, f'/bin/busybox wget -q -O /tmp/b http://10.0.3.2:{http.server_port}/data && '
                            '/bin/busybox sha256sum /tmp/b', DIGEST)
            # The datagram link to the v1 peer.
            command(router, f'/bin/busybox ifconfig {link} {ROUTER_LINK} netmask {NETMASK} up; echo LINK_UP', b'\r\nLINK_UP\r\n')
            command(peer, f'/bin/busybox ifconfig eth0 {PEER_LINK} netmask {NETMASK} up; echo LINK_UP', b'\r\nLINK_UP\r\n')
            ping(router, PEER_LINK)
            ping(peer, ROUTER_LINK)
            # A launch rule on net1 targets its first lease, 10.0.3.15; a live
            # rule on net0 targets 10.0.2.15. One guest service answers both.
            service(router)
            tcp_echo(forwarded)
            with Client(work / 'control', timeout=10) as client:
                client.request(command_request(f'net forward add tcp::{live}-:{TCP_SERVICE}'))
                tcp_echo(live)
                networks = client.request(command_request('status'))['networks']
                assert [(entry['id'], entry['function'], entry['forward_count']) for entry in networks] == \
                    [('net0', 0, 1), ('lan', 1, 0), ('net1', 2, 1)], networks
                client.request(command_request('net link down lan'))
                deadline = time.monotonic() + 5
                while carrier(router, link):
                    assert time.monotonic() < deadline, 'lan carrier stayed up'
                assert carrier(router, first) and carrier(router, second)
                client.request(command_request('net link up lan'))
                deadline = time.monotonic() + 5
                while not carrier(router, link):
                    assert time.monotonic() < deadline, 'lan carrier stayed down'
            ping(router, PEER_LINK)
            for guest in (router, peer):
                guest.send(b'poweroff -f\n')
                guest.finish()
        finally:
            router.close()
            peer.close()
            http.shutdown()
            thread.join()
        released(forwarded)
        released(live)
    assert not traffic.errors, traffic.errors
    print('linux network adapters: functions of slot 2 with the multi-function bit, per-function MACs, '
          f'two user networks and a datagram link, per-adapter forwarding and cable, {"INTx" if args.intx else "MSI-X"}')


if __name__ == '__main__':
    main()
