#!/usr/bin/env python3
"""CDC-NCM Linux acceptance through xHCI and loopback-only host services.

Use a Debian Arm64 kernel and build_installer_shell.py with modules
xhci-pci,usbhid,hid-generic,cdc_ncm. No external network is contacted.
"""
import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import shlex
import socketserver
import tempfile
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, command_request
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT, ROOT
from test_linux_forwarding import TCP_SERVICE, tcp_echo
from test_linux_network import DIGEST, HttpHandler, Traffic, UploadHandler, await_event, command

BUSYBOX = '/usr/local/bin/busybox'
EXPECTED_MAC = '02:53:4b:00:00:09'
BOOT_SECONDS = 60
CARRIER_SECONDS = 5


def configure(guest, start=0):
    guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
    # USB enumeration runs asynchronously after /init reaches its shell.
    report = command(guest, 'for n in $(seq 1 200); do '
                     'for p in /sys/class/net/*; do '
                     '[ "$(cat "$p/address")" = "' + EXPECTED_MAC + '" ] && '
                     'echo NCM_INTERFACE=${p##*/} && break 2; '
                     f'done; {BUSYBOX} sleep 0.05; done; echo ENUM_DONE', b'\r\nENUM_DONE\r\n')
    match = re.search(rb'\r\nNCM_INTERFACE=([a-z0-9]+)\r\n', report)
    assert match, report
    interface = match.group(1).decode()
    report = command(guest, f'readlink -f /sys/class/net/{interface}/device/driver; '
                     f'cat /sys/class/net/{interface}/mtu; echo DRIVER_DONE', b'\r\nDRIVER_DONE\r\n')
    assert b'/cdc_ncm\r\n' in report and b'\r\n1500\r\n' in report, report
    script = '\n'.join([
        '#!/bin/sh',
        '[ "$1" = bound ] || [ "$1" = renew ] || exit 0',
        f'{BUSYBOX} ifconfig "$interface" "$ip" netmask "$subnet" up',
        f'{BUSYBOX} route add default gw "$router" dev "$interface"',
        'echo "nameserver $dns" >/etc/resolv.conf',
        '',
    ])
    command(guest, f'printf %s {shlex.quote(script)} >/tmp/ncm-dhcp; chmod +x /tmp/ncm-dhcp; '
            f'{BUSYBOX} ifconfig {interface} up; '
            f'{BUSYBOX} udhcpc -i {interface} -q -n -t 5 -T 1 -s /tmp/ncm-dhcp && echo DHCP_OK',
            b'\r\nDHCP_OK\r\n')
    report = command(guest, f'{BUSYBOX} ifconfig {interface}; cat /etc/resolv.conf; echo ADDRESS_DONE',
                     b'\r\nADDRESS_DONE\r\n')
    assert b'10.0.2.15' in report and b'nameserver 10.0.2.3' in report, report
    return interface


def download(port, path='data'):
    return (f'{BUSYBOX} wget -q -O /tmp/ncm-packet http://10.0.2.2:{port}/{path} && '
            f'{BUSYBOX} sha256sum /tmp/ncm-packet')


def wait_carrier(guest, interface, expected):
    deadline = time.monotonic() + CARRIER_SECONDS
    while True:
        report = command(guest, f'cat /sys/class/net/{interface}/carrier; echo CARRIER_DONE',
                         b'\r\nCARRIER_DONE\r\n')
        if f'\r\n{int(expected)}\r\nCARRIER_DONE'.encode() in report:
            return
        assert time.monotonic() < deadline, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--cpus', type=int, choices=(1, 4), default=1)
    parser.add_argument('--intx', action='store_true')
    args = parser.parse_args()
    traffic = Traffic()
    forwarded = available_port()
    with ThreadingHTTPServer(('127.0.0.1', 0), HttpHandler) as http, \
            socketserver.ThreadingTCPServer(('127.0.0.1', 0), UploadHandler) as upload, \
            tempfile.TemporaryDirectory(prefix='usb-network-', dir=ROOT / 'build') as temporary:
        http.traffic = upload.traffic = traffic
        threads = [threading.Thread(target=server.serve_forever) for server in (http, upload)]
        for thread in threads:
            thread.start()
        monitor = Path(temporary) / 'monitor'
        options = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--ram-mib', '1024',
                   '--cpus', str(args.cpus), '--kernel', str(args.kernel.resolve()),
                   '--initrd', str(args.initrd.resolve()), '--device',
                   f'usb-net,hostfwd=tcp::{forwarded}-:{TCP_SERVICE}',
                   '--monitor-dir', str(monitor), '--timeout-ms', '180000']
        if args.intx:
            options += ['--append', 'console=ttyAMA0 rdinit=/init pci=nomsi']
        guest = Guest(options, tty=True)
        try:
            interface = configure(guest)
            command(guest, f'{BUSYBOX} ping -c 2 -W 2 10.0.2.2', b'2 packets received')
            command(guest, download(http.server_port), DIGEST)
            command(guest, f'{BUSYBOX} nc -w 10 10.0.2.2 {upload.server_address[1]} </tmp/ncm-packet', DIGEST)
            assert traffic.uploads == [DIGEST], traffic.uploads
            command(guest, f'{BUSYBOX} nc -lk -p {TCP_SERVICE} -e /bin/cat >/tmp/ncm-server.log 2>&1 &', PROMPT)
            tcp_echo(forwarded)
            with Client(monitor, timeout=10) as client:
                networks = client.request(command_request('status'))['networks']
                assert len(networks) == 1 and networks[0]['id'] == 'usbnet0', networks
                assert networks[0]['transport'] == 'usb-ncm' and networks[0]['usb_port'] == 6, networks
                assert networks[0]['mac'].lower() == EXPECTED_MAC, networks
                client.request(command_request('net link down usbnet0'))
                wait_carrier(guest, interface, False)
                client.request(command_request('net link up usbnet0'))
                wait_carrier(guest, interface, True)
            command(guest, download(http.server_port), DIGEST)
            report = command(guest, 'cat /proc/interrupts; echo IRQS_DONE', b'\r\nIRQS_DONE\r\n')
            if args.intx:
                # Slot7 INTA swizzles to GIC INTID38.
                assert re.search(rb'GICv3\s+38\s+Level\s+xhci', report), report
            else:
                assert b'ITS-PCI-MSIX-0000:00:07.0' in report and b'xhci_hcd' in report, report
            start = len(guest.stdout)
            guest.send(download(http.server_port, 'pause').encode() + b'\n')
            await_event(guest, traffic.pause_started)
            with Client(monitor, timeout=10) as client:
                client.request(command_request('pause'))
                traffic.pause_release.set()
                guest.pump(0.25)
                assert DIGEST not in guest.stdout[start:], 'receive completed while paused'
                client.request(command_request('resume'))
            guest.expect(DIGEST, start=start, timeout=20)
            guest.expect(PROMPT, start=start)
            # Both guest and host reset construct a fresh backend and preserve
            # the configured identity/listener. Verify new traffic after each.
            for host_reset in (False, True):
                start = len(guest.stdout)
                if host_reset:
                    with Client(monitor, timeout=10) as client:
                        client.request(command_request('reset'))
                else:
                    guest.send(b'reboot -f\n')
                configure(guest, start=start)
                command(guest, download(http.server_port), DIGEST)
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert not traffic.errors, traffic.errors
            assert b'HC died' not in guest.stdout and b'failed' not in guest.stderr, guest.stderr
        finally:
            traffic.pause_release.set()
            suffix = f'{args.cpus}cpu-' + ('intx' if args.intx else 'msix')
            (ROOT / 'build' / f'{args.binary.parent.name}-usb-network-{suffix}.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
            for server in (http, upload):
                server.shutdown()
            for thread in threads:
                thread.join()
        released(forwarded)
    print('USB CDC-NCM: enumeration, DHCP/MAC/MTU, ping, TCP RX/TX hashes, forwarding, '
          f'link notifications, pause/resume, guest/host reset; {suffix}')


if __name__ == '__main__':
    main()
