#!/usr/bin/env python3
"""Linux guests on one skopjemu-switch LAN.

Three guests (virt-aarch64-v1, and two virt-aarch64-v2) each use
--net dgram,local=their port,remote=the switch socket. Checks: ping between
every pair, a 1 MiB TCP transfer checked by SHA-256 that the third port does not
receive once addresses are learned, a host reset of one guest after which it
is reachable again, the switch's monitor status, and a pcap capture parsed here.
With --apple-virt, a Virtualization.framework guest joins as a fourth port.

The LAN has no DHCP; guests use static RFC 5737 TEST-NET-1 addresses. Every
socket is in a new private directory under /tmp; no host interface, port or
route is touched.
"""
import argparse
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client
from test_linux import PROMPT
from test_linux_datagram import (AppleGuest, BOOT_SECONDS, COMMAND_SECONDS, derived_mac, link_up, ping, quit_guest,
                                 request, transfer, virt_guest)

ADDRESSES = ('192.0.2.1', '192.0.2.2', '192.0.2.3', '192.0.2.4')
# Frames the third port may still receive while two others exchange a 1 MiB
# stream (about 730 data frames): broadcasts such as ARP, never the stream.
UNRELATED_FRAME_BUDGET = 50
PCAP_HEADER_BYTES = 24
PCAP_RECORD = struct.Struct('<IIII')
PCAP_MAGIC_NANOSECONDS = 0xa1b23c4d


def switch_status(control):
    with Client(control, timeout=10) as client:
        return client.request({'command': 'status'})['switch']


def captured_sources(path):
    data = path.read_bytes()
    assert struct.unpack_from('<I', data)[0] == PCAP_MAGIC_NANOSECONDS
    offset, sources = PCAP_HEADER_BYTES, set()
    while offset < len(data):
        _, _, captured, original = PCAP_RECORD.unpack_from(data, offset)
        offset += PCAP_RECORD.size
        assert captured == original
        sources.add(':'.join(f'{octet:02x}' for octet in data[offset + 6:offset + 12]))
        offset += captured
    return sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--switch', type=Path, required=True, help='skopjemu-switch')
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    parser.add_argument('--apple-virt', type=Path, help='skopjemu-apple-virt, for a Virtualization.framework port')
    args = parser.parse_args()
    # /tmp keeps socket and monitor paths well under sockaddr_un's 103 bytes.
    with tempfile.TemporaryDirectory(prefix='sk-switch-os-', dir='/tmp') as temporary:
        work = Path(temporary)
        os.chmod(work, 0o700)
        switch = work / 'switch.sock'
        names = ['v1', 'v2a', 'v2b'] + (['apple'] if args.apple_virt else [])
        ports = [work / f'{name}.sock' for name in names]
        control = work / 'switch-control'
        capture = work / 'lan.pcap'
        command = [str(args.switch.resolve()), '--socket', str(switch), '--monitor-dir', str(control), '--pcap', str(capture)]
        for port in ports:
            command += ['--port', str(port)]
        bridge = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        guests = []
        try:
            deadline = time.monotonic() + 10
            while not (control / 'control.sock').exists():
                assert time.monotonic() < deadline and bridge.poll() is None, bridge.stderr.read()
                time.sleep(0.02)
            for name, port, machine in zip(names, ports, ('virt-aarch64-v1', 'virt-aarch64-v2', 'virt-aarch64-v2')):
                guests.append(virt_guest(args, work, name, port, switch, machine))
            first, second, third = (guest for guest, _ in guests)
            for (guest, _), address, port in zip(guests, ADDRESSES, ports):
                link_up(guest, address, derived_mac(port))
            # Every pair, each way at least once.
            ping(first, ADDRESSES[1])
            ping(first, ADDRESSES[2])
            ping(second, ADDRESSES[2])
            ping(third, ADDRESSES[0])
            # A unicast stream between the first two is not sent to the third.
            before = switch_status(control)['ports'][2]['sent']
            transfer(first, second, ADDRESSES[1])
            after = switch_status(control)['ports'][2]['sent']
            assert after - before < UNRELATED_FRAME_BUDGET, (before, after)
            status = switch_status(control)
            assert status['ports'][0]['unicast'] > 500 and status['foreign']['count'] == 0, status
            learned = {entry['mac'] for port in status['ports'] for entry in port['addresses']}
            assert {derived_mac(port) for port in ports[:3]} <= learned, learned
            # A host reset reboots the second guest; it is reachable again.
            second_control = guests[1][1]
            start = len(second.stdout)
            request(second_control, 'reset')
            second.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
            link_up(second, ADDRESSES[1], derived_mac(ports[1]))
            ping(first, ADDRESSES[1])
            if args.apple_virt:
                apple = AppleGuest(args, work, ports[3], switch)
                try:
                    apple.expect(PROMPT, timeout=BOOT_SECONDS)
                    link_up(apple, ADDRESSES[3], derived_mac(ports[3]))
                    ping(apple, ADDRESSES[0])
                    ping(third, ADDRESSES[3])
                    apple.send(b'poweroff -f\n')
                    apple.process.wait(timeout=COMMAND_SECONDS)
                    assert apple.process.returncode == 0, apple.process.stderr.read()
                finally:
                    if apple.process.poll() is None:
                        apple.process.kill()
                        apple.process.wait()
                print('apple-virt guest on the switch PASS', flush=True)
            for guest, guest_control in guests:
                quit_guest(guest, guest_control)
            with Client(control, timeout=10) as client:
                assert client.request({'command': 'quit'}).get('accepted')
            assert bridge.wait(timeout=10) == 0, bridge.stderr.read()
            assert not switch.exists() and not control.exists()
            sources = captured_sources(capture)
            assert {derived_mac(port) for port in ports} <= sources, sources
        finally:
            for guest, _ in guests:
                if guest.process.poll() is None:
                    guest.process.kill()
            if bridge.poll() is None:
                bridge.kill()
                bridge.wait()
        for port in ports:
            assert not port.exists()
    print('linux switch: three guests on one LAN, pairwise ping, a learned unicast stream kept off the third port, '
          'a guest reset, monitor status and pcap capture', flush=True)


if __name__ == '__main__':
    main()
