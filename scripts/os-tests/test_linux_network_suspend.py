#!/usr/bin/env python3
"""Suspend and resume a virt-aarch64-v2 Linux guest that uses --net user.

The user network runs on its own service thread, so its checkpoint is a request
to that thread. Checks:
- the saved configuration comes back in a new process: the launch rule, a rule
  added through the monitor before suspend, and a disconnected cable;
- the guest continues where it stopped (no new boot) and sees the cable down;
- after reconnecting, both forwarding rules reach the guest service and a
  download from a loopback host server succeeds.
Host TCP sessions are not migrated; nothing here depends on one surviving.
Host services bind loopback only.
"""
import argparse
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, command_request
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT
from test_linux_forwarding import TCP_SERVICE, tcp_echo
from test_linux_network import DIGEST, HttpHandler, Traffic, command

BOOT_SECONDS = 90
RESTORE_SECONDS = 60


def carrier(guest):
    report = command(guest, 'cat /sys/class/net/eth0/carrier; echo CARRIER', b'\r\nCARRIER\r\n')
    return b'\r\n1\r\nCARRIER' in report


def await_carrier(guest, up, seconds=5):
    deadline = time.monotonic() + seconds
    while carrier(guest) != up:
        assert time.monotonic() < deadline, ('carrier', up)


def service(guest):
    command(guest, f'/bin/busybox nc -lk -p {TCP_SERVICE} -e /bin/cat >/tmp/tcp.log 2>&1 &', PROMPT)
    for _ in range(50):
        report = command(guest, 'cat /proc/net/tcp; echo LISTENING', b'\r\nLISTENING\r\n')
        if f':{TCP_SERVICE:04X}'.encode() in report:
            return
        time.sleep(0.1)
    raise AssertionError('guest TCP service did not start')


def connect(guest, control, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return Client(control, timeout=10)
        except (FileNotFoundError, ConnectionRefusedError):
            assert time.monotonic() < deadline and guest.process.poll() is None, bytes(guest.stderr)
            guest.pump(0.05)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    binary, kernel, initrd = (str(path.resolve()) for path in (args.binary, args.kernel, args.initrd))
    traffic = Traffic()
    with ThreadingHTTPServer(('127.0.0.1', 0), HttpHandler) as http, \
            tempfile.TemporaryDirectory(prefix='sk-net-suspend-', dir='/tmp') as temporary:
        http.traffic = traffic
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        work = Path(temporary)
        os.chmod(work, 0o700)
        launch, live = available_port(), available_port()
        options = [binary, '--machine', 'virt-aarch64-v2', '--kernel', kernel, '--initrd', initrd,
                   '--net', 'user', '--hostfwd', f'tcp::{launch}-:{TCP_SERVICE}', '--timeout-ms', '300000']
        prefix = work / 'saved'
        source = Guest(options + ['--monitor-dir', str(work / 'source')], tty=True)
        restored = None
        try:
            source.expect(PROMPT, timeout=BOOT_SECONDS)
            command(source, '/bin/busybox udhcpc -i eth0 -q -n -t 3 -T 1 -s /etc/udhcpc.script && echo DHCP_OK',
                    b'\r\nDHCP_OK\r\n')
            service(source)
            tcp_echo(launch)
            with connect(source, work / 'source', 10) as client:
                client.request(command_request(f'net forward add tcp::{live}-:{TCP_SERVICE}'))
                tcp_echo(live)
                client.request(command_request('net link down'))
                await_carrier(source, False)
                assert client.request({'command': 'suspend', 'path': str(prefix)})['completed']
            source.finish()
            released(launch)
            released(live)

            restored = Guest(options + ['--resume', str(prefix), '--monitor-dir', str(work / 'restored')], tty=True)
            with connect(restored, work / 'restored', RESTORE_SECONDS) as client:
                deadline = time.monotonic() + RESTORE_SECONDS
                while client.request({'command': 'status'})['state'] != 'running':
                    assert time.monotonic() < deadline, 'restore did not finish'
                    restored.pump(0.05)
                network = client.request({'command': 'net.status'})['network']
                assert sorted(rule['host_port'] for rule in network['forwards']) == sorted((launch, live)), network
                assert not network['link_enabled'], network
                # The same shell, not a new boot, and the cable it last saw.
                command(restored, 'echo CONTINUED', b'\r\nCONTINUED\r\n')
                assert b'SKOPJEMU_LINUX_READY' not in restored.stdout
                await_carrier(restored, False)
                client.request(command_request('net link up'))
                await_carrier(restored, True)
            tcp_echo(launch)
            tcp_echo(live)
            command(restored, f'/bin/busybox wget -q -O /tmp/after http://10.0.2.2:{http.server_port}/data && '
                              '/bin/busybox sha256sum /tmp/after', DIGEST)
            restored.send(b'poweroff -f\n')
            restored.finish()
        finally:
            source.close()
            if restored is not None:
                restored.close()
            http.shutdown()
            thread.join()
        released(launch)
        released(live)
    assert not traffic.errors, traffic.errors
    print('linux network suspend: forwarding rules and cable state restored on the user network thread, '
          'guest continued, traffic after reconnect')


if __name__ == '__main__':
    main()
