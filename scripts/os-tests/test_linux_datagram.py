#!/usr/bin/env python3
"""Two Linux guests linked by --net dgram.

A virt-aarch64-v1 guest (virtio-net on MMIO) and a virt-aarch64-v2 guest
(virtio-net on PCI) share one point-to-point Ethernet link through Unix datagram
sockets in a new private directory. With --apple-virt, a Virtualization.framework
guest is then linked to a virt guest the same way. Checks: derived MAC
addresses, ping in both directions, 1 MiB TCP transfers checked by SHA-256,
link down/up through the monitor, a host reset that keeps the socket bound,
counters, and socket removal at exit.

The link has no DHCP; guests use static addresses on RFC 5737 TEST-NET-1
(192.0.2.0/24, reserved for documentation and never routed). No host network
interface, port or route is touched.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_initramfs import entry, init_script
from monitor import Client, command_request
from test_linux import Guest, PROMPT

NETMASK = '255.255.255.0'
FIRST, SECOND = '192.0.2.1', '192.0.2.2'
TRANSFER_PORT = 5555
TRANSFER_KIB = 1024  # 1 MiB of guest-generated random data
MAC_PREFIX = bytes((0x02, 0x53, 0x4B))  # Skopjemu's locally administered prefix
BOOT_SECONDS = 90
COMMAND_SECONDS = 60


def derived_mac(path):
    # Independent of network_select.derived_mac: prefix + SHA-256(path)[:3].
    octets = MAC_PREFIX + hashlib.sha256(str(path).encode()).digest()[:3]
    return ':'.join(f'{octet:02x}' for octet in octets)


def request(control, text):
    with Client(control, timeout=10) as client:
        return client.request(command_request(text))


def net(control):
    return request(control, 'net status')['network']


def run(guest, text, marker, timeout=COMMAND_SECONDS):
    start = len(guest.stdout)
    guest.send(text.encode() + b'\n')
    guest.expect(marker.encode(), start=start, timeout=timeout)
    guest.expect(PROMPT, start=start, timeout=timeout)
    return bytes(guest.stdout[start:])


def link_up(guest, address, mac):
    report = run(guest, f'/bin/busybox ifconfig eth0 {address} netmask {NETMASK} up; '
                        '/bin/busybox ifconfig eth0; echo IF_READY', 'IF_READY')
    # BusyBox prints the hardware address in uppercase.
    assert f'HWaddr {mac.upper()}'.encode() in report, report


def ping(guest, address, expect_success=True, attempts=10):
    # The first frames may wait for ARP and for carrier after link changes.
    for _ in range(attempts):
        report = run(guest, f'/bin/busybox ping -c 2 -W 1 {address} >/dev/null 2>&1; echo PING_RC=$?', 'PING_RC=')
        succeeded = b'PING_RC=0' in report
        if succeeded == expect_success:
            return
        if not expect_success:
            break
    raise AssertionError((address, expect_success, report))


def transfer(sender, receiver, receiver_address):
    # BusyBox nc: the listener writes until the sender closes; -w bounds the
    # sender's wait for the peer after its input ends.
    run(receiver, f'/bin/busybox nc -l -p {TRANSFER_PORT} >/tmp/received & echo LISTENING', 'LISTENING')
    time.sleep(0.5)
    sent = run(sender, f'/bin/busybox dd if=/dev/urandom of=/tmp/data bs=1024 count={TRANSFER_KIB} 2>/dev/null; '
                       '/bin/busybox sha256sum /tmp/data; echo HASHED', 'HASHED')
    # The terminal echoes the command line too; the digest line is the
    # 64-hex-digit hash followed by two spaces and the file name.
    found = re.search(rb'\b([0-9a-f]{64})  /tmp/data\b', sent)
    assert found, sent
    expected = found.group(1)
    run(sender, f'/bin/busybox nc -w 3 {receiver_address} {TRANSFER_PORT} </tmp/data; echo SENT_RC=$?', 'SENT_RC=0')
    received = run(receiver, 'wait; /bin/busybox sha256sum /tmp/received; echo CHECKED', 'CHECKED')
    assert expected in received, (expected, received)


def owner_only_socket(path):
    info = os.lstat(path)
    assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600, oct(info.st_mode)
    return info.st_ino


def virt_guest(args, work, name, local, remote, machine):
    control = work / f'{name}-control'
    guest = Guest([str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                   '--machine', machine, '--net', f'dgram,local={local},remote={remote}',
                   '--monitor-dir', str(control), '--timeout-ms', '300000'], tty=True)
    guest.expect(PROMPT, timeout=BOOT_SECONDS)
    return guest, control


def quit_guest(guest, control):
    request(control, 'quit')
    guest.finish()


def virt_pair(args, work):
    first_sock, second_sock = work / 'v1.sock', work / 'v2.sock'
    first, first_control = virt_guest(args, work, 'v1', first_sock, second_sock, 'virt-aarch64-v1')
    try:
        second, second_control = virt_guest(args, work, 'v2', second_sock, first_sock, 'virt-aarch64-v2')
        try:
            first_mac, second_mac = derived_mac(first_sock), derived_mac(second_sock)
            assert first_mac != second_mac
            assert net(first_control)['mac'] == first_mac and net(second_control)['mac'] == second_mac
            link_up(first, FIRST, first_mac)
            link_up(second, SECOND, second_mac)
            ping(first, SECOND)
            ping(second, FIRST)
            transfer(first, second, SECOND)
            transfer(second, first, FIRST)
            status = net(first_control)['datagram']
            assert status['sent'] > 0 and status['received'] > 0, status
            assert status['dropped_foreign'] == 0 and status['dropped_size'] == 0, status
            # The virtual cable: carrier loss drops traffic until reconnected.
            assert not request(first_control, 'net link down')['network']['link_up']
            ping(second, FIRST, expect_success=False)
            assert request(first_control, 'net link up')['network']['link_up']
            ping(second, FIRST)
            # A host reset reboots the guest but keeps the bound socket.
            inode = owner_only_socket(first_sock)
            start = len(first.stdout)
            request(first_control, 'reset')
            first.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
            assert owner_only_socket(first_sock) == inode
            link_up(first, FIRST, first_mac)
            ping(second, FIRST)
            quit_guest(second, second_control)
        finally:
            if second.process.poll() is None:
                second.process.kill()
        quit_guest(first, first_control)
    finally:
        if first.process.poll() is None:
            first.process.kill()
    assert not first_sock.exists() and not second_sock.exists()
    print('virt v1 <-> v2 datagram link PASS', flush=True)


class AppleGuest:

    def __init__(self, args, work, local, remote):
        initrd = work / 'apple.cpio'
        # Linux unpacks concatenated archives in order, so the later /init opens hvc0.
        overlay = entry('init', 0o100755, init_script('hvc0'), inode=9000) + entry('TRAILER!!!', 0, inode=9001)
        initrd.write_bytes(args.initrd.read_bytes() + overlay)
        self.control = work / 'apple-control'
        self.process = subprocess.Popen([str(args.apple_virt.resolve()), '--kernel', str(args.kernel.resolve()),
                                         '--initrd', str(initrd), '--monitor-dir', str(self.control),
                                         '--net', f'dgram,local={local},remote={remote}'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.stdout = bytearray()

    def expect(self, marker, *, start=0, timeout=COMMAND_SECONDS):
        deadline = time.monotonic() + timeout
        while marker not in self.stdout[start:]:
            assert time.monotonic() < deadline, (marker, bytes(self.stdout[-2000:]), self.process.poll())
            ready, _, _ = select.select([self.process.stdout], [], [], 0.2)
            if ready:
                data = os.read(self.process.stdout.fileno(), 65536)
                assert data, (marker, bytes(self.stdout[-2000:]))
                self.stdout.extend(data)

    def send(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()


def apple_pair(args, work):
    apple_sock, virt_sock = work / 'apple.sock', work / 'virt.sock'
    apple = AppleGuest(args, work, apple_sock, virt_sock)
    try:
        apple.expect(PROMPT, timeout=BOOT_SECONDS)
        virt, virt_control = virt_guest(args, work, 'peer', virt_sock, apple_sock, 'virt-aarch64-v2')
        try:
            apple_mac = derived_mac(apple_sock)
            assert net(apple.control)['mac'] == apple_mac
            link_up(apple, FIRST, apple_mac)
            link_up(virt, SECOND, derived_mac(virt_sock))
            ping(apple, SECOND)
            ping(virt, FIRST)
            transfer(virt, apple, FIRST)
            quit_guest(virt, virt_control)
        finally:
            if virt.process.poll() is None:
                virt.process.kill()
        apple.send(b'poweroff -f\n')
        apple.process.wait(timeout=COMMAND_SECONDS)
        assert apple.process.returncode == 0, apple.process.stderr.read()
    finally:
        if apple.process.poll() is None:
            apple.process.kill()
            apple.process.wait()
    assert not apple_sock.exists() and not virt_sock.exists()
    print('apple-virt <-> virt datagram link PASS', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    parser.add_argument('--apple-virt', type=Path, help='skopjemu-apple-virt, for the Virtualization.framework peer case')
    args = parser.parse_args()
    # /tmp keeps socket and monitor paths well under sockaddr_un's 103 bytes.
    with tempfile.TemporaryDirectory(prefix='sk-dgram-os-', dir='/tmp') as temporary:
        work = Path(temporary)
        os.chmod(work, 0o700)
        virt_pair(args, work)
        if args.apple_virt:
            apple_pair(args, work)


if __name__ == '__main__':
    main()
