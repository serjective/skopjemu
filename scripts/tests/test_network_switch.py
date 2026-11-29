#!/usr/bin/env python3
"""skopjemu-switch host checks with Python peers instead of guests.

Each port is a Unix datagram socket bound by this script, as a VM's --net dgram
`local` socket would be. Checks the command line, socket ownership (mode 0600,
an existing name refused and left alone, removal at exit), the forwarding
rules (flooding, learning, filtering, unlisted senders), the monitor (greeting,
protocol confirmation, describe, status counters, refusal of VM commands and
of fields, quit),
SIGUSR1 and SIGTERM, and the pcap capture, parsed independently here. Frames
use locally administered addresses 02:00:00:00:00:NN. Everything lives in a new
private directory under /tmp; no network interface or port is touched.
"""
import argparse
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError

USAGE = 2
FAILURE = 1
OWNER_READ_WRITE = 0o600
BROADCAST = b'\xff' * 6
RESERVED = bytes((0x01, 0x80, 0xc2, 0x00, 0x00, 0x0e))  # LLDP: an 802.1Q reserved address
PCAP_HEADER = struct.Struct('<IHHiIII')
PCAP_RECORD = struct.Struct('<IIII')
PCAP_MAGIC_NANOSECONDS = 0xa1b23c4d
LINKTYPE_ETHERNET = 1
QUIET_SECONDS = 0.3


def station(number):
    return bytes((0x02, 0, 0, 0, 0, number))


def frame(destination, source, payload=b'', size=60):
    body = destination + source + b'\x08\x00' + payload
    return body + bytes(max(0, size - len(body)))


def until(condition, seconds=5, what='condition'):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def bound_socket(path, timeout=QUIET_SECONDS):
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    peer.bind(str(path))
    peer.settimeout(timeout)
    return peer


def received(peer):
    try:
        return peer.recv(4096)
    except socket.timeout:
        return None


def cli_errors(binary, work):
    good = str(work / 'cli.sock')
    port = str(work / 'cli-port.sock')
    cases = [
        ([], b'--socket is required'),
        (['--socket', good], b'at least one --port is required'),
        (['--socket', good, '--port', port, '--port', port], b'a --port path is given twice'),
        (['--socket', good, '--port', good], b'a --port path equals the --socket path'),
        (['--socket', 'relative.sock', '--port', port], b'--socket path must be absolute'),
        (['--socket', good, '--port', 'relative'], b'--port path must be absolute'),
        (['--socket', good, '--socket', good, '--port', port], b'--socket is given twice'),
        (['--socket', good, '--port'], b'missing its value'),
        (['--socket', good, '--port', port, '--frobnicate'], b'unknown argument'),
        (['--socket', good] + sum([['--port', str(work / f'p{index}.sock')] for index in range(33)], []),
         b'at most 32 --port paths are supported'),
    ]
    for arguments, message in cases:
        result = subprocess.run([str(binary), *arguments], capture_output=True, timeout=10)
        assert result.returncode == USAGE and message in result.stderr, (arguments, result.returncode, result.stderr)
        assert b"--help" in result.stderr
        assert not Path(good).exists()
    result = subprocess.run([str(binary), '--help'], capture_output=True, timeout=10)
    assert result.returncode == 0 and b'usage: skopjemu-switch --socket PATH' in result.stdout, result


def existing_name(binary, work):
    occupied = work / 'occupied.sock'
    occupied.write_bytes(b'keep')
    result = subprocess.run([str(binary), '--socket', str(occupied), '--port', str(work / 'x.sock')],
                            capture_output=True, timeout=10)
    assert result.returncode == FAILURE and b'already exists' in result.stderr, result
    assert occupied.read_bytes() == b'keep'
    occupied.unlink()


def start(binary, switch, ports, *extra):
    arguments = [str(binary), '--socket', str(switch)]
    for port in ports:
        arguments += ['--port', str(port)]
    process = subprocess.Popen([*arguments, *extra], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    until(lambda: switch.exists() or process.poll() is not None, what='switch socket')
    assert process.poll() is None, process.stderr.read()
    return process


def forwarding(binary, work):
    switch = work / 'switch.sock'
    ports = [work / f'port{index}.sock' for index in range(3)]
    monitor_dir = work / 'monitor'
    capture = work / 'lan.pcap'
    process = start(binary, switch, ports, '--monitor-dir', str(monitor_dir), '--pcap', str(capture))
    peers = [bound_socket(path) for path in ports]
    sent = []

    def send(index, data):
        peers[index].sendto(data, str(switch))
        sent.append(data)
    try:
        assert stat.S_IMODE(switch.stat().st_mode) == OWNER_READ_WRITE
        # A broadcast from station 1 on port 0 reaches ports 1 and 2.
        hello = frame(BROADCAST, station(1), b'hello')
        send(0, hello)
        assert received(peers[1]) == hello and received(peers[2]) == hello
        assert received(peers[0]) is None  # never back to its own port
        # Station 2 on port 1 answers station 1, now learned on port 0.
        reply = frame(station(1), station(2), b'reply')
        send(1, reply)
        assert received(peers[0]) == reply and received(peers[2]) is None
        # Station 3 has never sent: a frame for it floods.
        unknown = frame(station(3), station(1), b'unknown')
        send(0, unknown)
        assert received(peers[1]) == unknown and received(peers[2]) == unknown
        # A frame for a station on its own port, a reserved destination and an
        # oversized datagram go nowhere.
        send(0, frame(BROADCAST, station(4)))       # station 4 joins port 0
        assert received(peers[1]) is not None and received(peers[2]) is not None
        send(0, frame(station(4), station(1)))
        send(0, frame(RESERVED, station(1)))
        oversized = frame(BROADCAST, station(1), size=1515)
        peers[0].sendto(oversized, str(switch))
        for peer in peers:
            assert received(peer) is None
        # A socket that is not a listed port is ignored, and its path kept.
        stranger_path = work / 'stranger.sock'
        stranger = bound_socket(stranger_path)
        stranger.sendto(frame(BROADCAST, station(9)), str(switch))
        for peer in peers:
            assert received(peer) is None

        with Client(monitor_dir, timeout=10) as client:
            assert sorted(client.commands) == ['describe', 'protocol', 'quit', 'status'], client.commands
            status = client.request({'command': 'status'})['switch']
        assert status['socket'] == str(switch)
        first, second, third = status['ports']
        assert first['path'] == str(ports[0]) and first['index'] == 0
        assert first['received'] == 6 and first['flooded'] == 3 and first['unicast'] == 0, first
        assert first['dropped'] == {'size': 1, 'source_group': 0, 'reserved': 1, 'same_port': 1,
                                    'congested': 0, 'unreachable': 0}, first['dropped']
        assert second['received'] == 1 and second['unicast'] == 1 and third['received'] == 0
        assert first['sent'] == 1 and second['sent'] == 3 and third['sent'] == 3
        learned = {entry['mac'] for entry in first['addresses']}
        assert learned == {'02:00:00:00:00:01', '02:00:00:00:00:04'}, first['addresses']
        assert [entry['mac'] for entry in second['addresses']] == ['02:00:00:00:00:02']
        assert status['foreign'] == {'count': 1, 'last_sender': str(stranger_path)}, status['foreign']
        assert status['table'] == {'entries': 3, 'capacity': 1024, 'ageing_s': 300}, status['table']
        assert status['capture']['path'] == str(capture) and status['capture']['failed'] is None

        with Client(monitor_dir, timeout=10) as client:
            assert client.request({'command': 'protocol', 'version': 2})['version'] == 2
            described = {entry['name'] for entry in client.request({'command': 'describe'})['commands']}
            assert described == {'describe', 'protocol', 'quit', 'status'}, described
            for request, reason in (({'command': 'pause'}, 'not supported'),
                                    ({'command': 'net.status'}, 'not supported'),
                                    ({'command': 'status', 'path': '/tmp/x'}, 'does not accept')):
                try:
                    client.request(request)
                    raise AssertionError(f'the switch accepted {request}')
                except MonitorError as error:
                    assert reason in str(error), (request, error)

        process.send_signal(signal.SIGUSR1)
        diagnostics = bytearray()

        def summary_printed():
            if select_ready(process.stderr):
                diagnostics.extend(os.read(process.stderr.fileno(), 65536))
            return b'1 datagrams from unlisted senders, last ' + bytes(stranger_path) in diagnostics
        until(summary_printed, what='SIGUSR1 summary')
        assert f'port 0 {ports[0]}: received 6'.encode() in diagnostics, diagnostics

        with Client(monitor_dir, timeout=10) as client:
            assert client.request({'command': 'quit'}).get('accepted')
        assert process.wait(timeout=10) == 0
        assert not switch.exists() and not monitor_dir.exists()
        check_capture(capture, [data for data in sent if 14 <= len(data) <= 1514])
        stranger.close()
        stranger_path.unlink()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        for peer, path in zip(peers, ports):
            peer.close()
            path.unlink()
    capture.unlink()


def select_ready(stream):
    import select
    return bool(select.select([stream], [], [], 0.05)[0])


def check_capture(path, frames):
    assert stat.S_IMODE(path.stat().st_mode) == OWNER_READ_WRITE
    data = path.read_bytes()
    magic, major, minor, zone, sigfigs, snaplen, link = PCAP_HEADER.unpack_from(data)
    assert (magic, major, minor, zone, sigfigs, snaplen, link) == (PCAP_MAGIC_NANOSECONDS, 2, 4, 0, 0, 65535, LINKTYPE_ETHERNET)
    offset = PCAP_HEADER.size
    records = []
    now = time.time()
    while offset < len(data):
        seconds, nanoseconds, captured, original = PCAP_RECORD.unpack_from(data, offset)
        offset += PCAP_RECORD.size
        assert captured == original and nanoseconds < 1000000000
        assert abs(seconds - now) < 600, seconds  # wall-clock timestamps
        records.append(data[offset:offset + captured])
        offset += captured
    assert records == frames, (len(records), len(frames))


def terminated(binary, work):
    switch = work / 'term.sock'
    process = start(binary, switch, [work / 'term-port.sock'])
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=10) == 0
    assert not switch.exists()
    assert b'0 datagrams from unlisted senders' in process.stderr.read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve()
    # sockaddr_un paths are at most 103 bytes, so the sockets live under /tmp.
    with tempfile.TemporaryDirectory(prefix='sk-switch-', dir='/tmp') as temporary:
        work = Path(temporary)
        os.chmod(work, 0o700)
        cli_errors(binary, work)
        existing_name(binary, work)
        forwarding(binary, work)
        terminated(binary, work)
    print('network switch: command line, socket ownership, flooding, learning, filtering, unlisted senders, '
          'the monitor and its refusals, SIGUSR1, SIGTERM, quit and pcap capture')


if __name__ == '__main__':
    main()
