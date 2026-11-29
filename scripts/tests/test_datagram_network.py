#!/usr/bin/env python3
"""--net dgram host checks without a guest operating system.

Covers command-line errors, socket ownership (creation mode, refusal of an
existing name, the same socket across machine reset, removal at exit) and the
monitor's status and controls, on every Arm CPU backend and on the PC
launcher. Every socket is a Unix datagram socket in a new private directory
under /tmp; no network interface or host port is touched.

Guest frame delivery needs a guest virtio-net driver, which the spin and BIOS
fixtures do not have; the datagram_net core suite and the tests/os
linux_datagram test cover traffic.
"""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_host_monitor import running, stop, until
from test_linux import ROOT
from test_pc_cli import bios_fixture

SPIN = ROOT / 'build/guests/spin.elf'
# Skopjemu's locally administered MAC prefix: 0x02 (U/L bit set, unicast),
# then ASCII 'S' and 'K' (src/devices/network/mac.yugo).
MAC_PREFIX = bytes((0x02, 0x53, 0x4B))
OWNER_READ_WRITE = 0o600
TIMED_OUT = 124  # launcher exit status when --timeout-ms expires


def derived_mac(path):
    # Independent oracle for network_select.derived_mac: the prefix and the
    # first three bytes of SHA-256 over the path as written.
    octets = MAC_PREFIX + hashlib.sha256(str(path).encode()).digest()[:3]
    return ':'.join(f'{octet:02x}' for octet in octets)


def request(client, text):
    return client.request(command_request(text))


def net(client):
    return request(client, 'net status')['network']


def rejected(client, operation, reason):
    try:
        client.request(operation)
    except MonitorError as error:
        assert reason in str(error), error
    else:
        raise AssertionError(('accepted invalid network change', operation))


def owner_only_socket(path):
    info = os.lstat(path)
    assert stat.S_ISSOCK(info.st_mode), oct(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == OWNER_READ_WRITE, oct(info.st_mode)
    return info.st_ino


def cli_errors(binary, root):
    local, remote = root / 'cli-a.sock', root / 'cli-b.sock'
    too_long = '/tmp/' + 'x' * 100  # 105 bytes; sockaddr_un holds 103 plus NUL
    cases = [
        (['--net', f'dgram,local=a.sock,remote={remote}'], b'must be absolute'),
        (['--net', f'dgram,local={local},remote={local}'], b'must differ'),
        (['--net', f'dgram,local={local}'], b'requires remote=PATH'),
        (['--net', f'dgram,local={too_long},remote={remote}'], b'at most 103 bytes'),
        (['--net', f'dgram,local={local},remote={remote},mac=03:00:00:00:00:01'], b'unicast'),
        (['--net', f'dgram,local={local},remote={remote}', '--hostfwd', 'tcp::2222-:22'], b'requires --net user'),
        (['--net', f'dgram,local={local},remote={remote}', '--device', 'virtio-net'], b'only one network device'),
        (['--net', 'tap'], b'--net must be user or dgram'),
    ]
    for options, expected in cases:
        result = subprocess.run([binary, '--image', str(SPIN), *options], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5)
        assert result.returncode == 2 and expected in result.stderr and not result.stdout, (options, result)
        assert not local.exists()


def occupied(binary, root, backend):
    # Skopjemu never replaces an existing name, and fails before the guest runs.
    local = root / f'occupied-{backend}'
    local.write_bytes(b'not a socket')
    result = subprocess.run([binary, '--backend', backend, '--image', str(SPIN), '--ram-mib', '1',
                             '--net', f'dgram,local={local},remote={root / "peer.sock"}', '--timeout-ms', '5000'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert result.returncode == 1 and b'already exists' in result.stderr, result
    assert local.read_bytes() == b'not a socket'
    local.unlink()


def lifecycle(binary, root, backend, *, usb=False):
    name = backend + ('-usb' if usb else '')
    directory = root / f'monitor-{name}'
    local, remote = root / f'{name}.sock', root / 'peer.sock'
    link = f'dgram,local={local},remote={remote}'
    options = (['--machine', 'virt-aarch64-v2', '--device', 'usb-net,backend=' + link]
               if usb else ['--net', link])
    process = running(Path(binary), directory, backend, options)
    try:
        until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
        # The machine worker binds `local` after the session starts, so the
        # monitor socket can appear first.
        until(lambda: local.exists() or process.poll() is not None)
        assert process.poll() is None, process.stderr.read()
        inode = owner_only_socket(local)
        with Client(directory, timeout=5) as client:
            until(lambda: request(client, 'status')['state'] == 'running')
            status = net(client)
            assert status['backend'] == 'dgram' and status['enabled'] and status['available'], status
            assert status['link_up'] and status['forwards'] == [], status
            assert status['mac'] == derived_mac(local), status
            if usb:
                adapters = request(client, 'status')['networks']
                assert len(adapters) == 1 and adapters[0]['id'] == 'usbnet0', adapters
                assert adapters[0]['transport'] == 'usb-ncm' and adapters[0]['usb_port'] == 6, adapters
            link = status['datagram']
            assert link['local'] == str(local) and link['remote'] == str(remote), link
            assert link['sent'] == 0 and link['received'] == 0 and link['last_foreign_sender'] is None, link
            # Forwarding exists only for the user network; refused before pending.
            rejected(client, command_request('net forward add tcp::2222-:22'), 'requires --net user')
            assert net(client)['phase'] == 'idle'
            # The virtual cable works without a guest driver.
            assert not request(client, 'net link down')['network']['link_up']
            assert request(client, 'net link up')['network']['link_up']
            # A machine reset keeps the bound socket: no window where the name is free.
            request(client, 'reset')
            until(lambda: net(client)['available'])
            assert owner_only_socket(local) == inode
            request(client, 'quit')
        process.wait(timeout=5)
        assert process.returncode == 0, process.stderr.read()
        assert not local.exists()
    finally:
        stop(process)


def pc(binary, root):
    bios = root / 'fixture.rom'
    bios.write_bytes(bios_fixture())
    local, remote = root / 'pc.sock', root / 'pc-peer.sock'
    base = [binary, '--bios', str(bios), '--ram-mib', '16']
    for options, expected in (
            (['--net', f'dgram,local=pc.sock,remote={remote}'], b'must be absolute'),
            (['--net', f'dgram,local={local},remote={local}'], b'must differ'),
            (['--net', 'tap'], b'PC network must be none, user or dgram'),
            # User-network settings share the Arm launcher's decoder.
            (['--net', 'user,net=10.0.2.0/28'], b'prefix length must be from 8 to 27'),
            (['--net', 'user,dhcp=off,hostname=pc'], b'need dhcp=on'),
            (['--net', 'user,hostfwd=tcp::2222-:22'], b'unknown property')):
        result = subprocess.run([*base, *options], stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        assert result.returncode == 2 and expected in result.stderr, (options, result)
    # Valid settings open the libslirp backend; the BIOS fixture then runs
    # until the timeout, so no guest network traffic is involved.
    result = subprocess.run([*base, '--net', 'user,net=10.9.8.0/24,hostname=pc,restrict=on,ipv6=on',
                             '--timeout-ms', '500'], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert result.returncode == TIMED_OUT, result
    local.write_bytes(b'not a socket')
    result = subprocess.run([*base, '--net', f'dgram,local={local},remote={remote}', '--timeout-ms', '500'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert result.returncode != 0 and b'already exists' in result.stderr, result
    assert local.read_bytes() == b'not a socket'
    local.unlink()
    process = subprocess.Popen([*base, '--net', f'dgram,local={local},remote={remote}', '--timeout-ms', '2000'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until(lambda: local.exists() or process.poll() is not None)
        assert process.poll() is None, process.stderr.read()
        owner_only_socket(local)
        process.wait(timeout=10)
        assert process.returncode == TIMED_OUT, process.stderr.read()
        assert not local.exists()
    finally:
        stop(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True, help='Arm virt launcher (skopjemu)')
    parser.add_argument('--pc', type=Path, required=True, help='PC launcher (skopjemu-x64)')
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    # /tmp keeps every socket path well under sockaddr_un's 103 bytes.
    with tempfile.TemporaryDirectory(prefix='sk-dgram-', dir='/tmp') as temporary:
        root = Path(temporary)
        os.chmod(root, 0o700)
        cli_errors(binary, root)
        for backend in ('interp', 'jit', 'hvf'):
            occupied(binary, root, backend)
            lifecycle(binary, root, backend)
            lifecycle(binary, root, backend, usb=True)
        pc(str(args.pc.resolve()), root)
    print('datagram network host checks PASS')


if __name__ == '__main__':
    main()
