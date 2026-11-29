#!/usr/bin/env python3
"""Local monitor framing, lifecycle, isolation, shutdown and socket ownership."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_linux import ROOT

# monitor_wire.maximum_line_bytes: the longest request line, without its LF.
MAXIMUM_LINE_BYTES = 64 * 1024


def until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'condition timed out'
        time.sleep(0.01)


def response(client, identifier):
    deadline = time.monotonic() + 5
    while True:
        result = client.receive(deadline)
        if result.get('id') == identifier:
            return result


def running(binary, directory, backend='interp', extra=()):
    return subprocess.Popen([str(binary.resolve()), '--backend', backend,
                             '--image', str(ROOT / 'build/guests/spin.elf'),
                             '--ram-mib', '1', '--monitor-dir', str(directory), *extra],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    assert command_request('powerdown') == {'command': 'powerdown'}
    with tempfile.TemporaryDirectory(prefix='mon-', dir=ROOT / 'build') as tmp:
        root = Path(tmp)
        for backend in ('interp', 'jit', 'hvf'):
            directory = root / backend
            process = running(args.binary, directory, backend)
            try:
                until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
                assert process.poll() is None, process.stderr.read()
                assert stat.S_IMODE(directory.stat().st_mode) == 0o700
                assert stat.S_IMODE((directory / 'control.sock').stat().st_mode) == 0o600
                with Client(directory) as client:
                    until(lambda: client.request({'command': 'status'})['state'] == 'running')
                    first = client.request({'command': 'status'})['epoch']
                    assert not client.request({'command': 'status'})['powerdown']['supported']
                    try:
                        client.request({'command': 'powerdown'})
                    except MonitorError:
                        pass
                    else:
                        raise AssertionError('bare guest accepted an ACPI power-button request')
                    assert client.request({'command': 'pause'})['completed']
                    assert client.request({'command': 'status'})['state'] == 'paused'
                    assert client.request({'command': 'resume'})['completed']
                    assert client.request({'command': 'reset'})['completed']
                    assert client.request({'command': 'status'})['epoch'] > first
                    # A capture is complete only after files are written; it leaves
                    # the VM paused. A failed second capture must not overwrite it.
                    prefix = root / (backend + '-capture')
                    assert client.request({'command': 'capture', 'path': str(prefix)})['completed']
                    status = client.request({'command': 'status'})
                    assert status['state'] == 'paused' and status['capture']['state'] == 'complete'
                    saved = Path(str(prefix) + '.state').read_bytes()
                    try:
                        client.request({'command': 'capture', 'path': str(prefix)})
                    except MonitorError:
                        pass
                    else:
                        raise AssertionError('capture overwrote an existing file')
                    assert Path(str(prefix) + '.state').read_bytes() == saved
                    client.request({'command': 'resume'})
                # Disconnecting does not stop the emulator or its TPM/session.
                assert process.poll() is None
                with Client(directory) as raw:
                    raw.socket.sendall(b'{"id":1,"command":"sta')
                    with Client(directory) as other:
                        assert other.request({'command': 'status'})['state'] == 'running'
                    raw.socket.sendall(b'tus"}\n{"id":2,"command":"status"}\n')
                    assert response(raw, 1)['return']['state'] == 'running'
                    assert response(raw, 2)['return']['state'] == 'running'
                    raw.socket.sendall(b'{"id":3,"command":"status","command":"quit"}\n')
                    assert 'error' in response(raw, None)
                    raw.socket.sendall(b'{"id":4,"command":"unknown"}\n')
                    assert response(raw, 4)['error']['code'] == 'invalid-command'
                    raw.socket.sendall(b'{"id":4,"command":"quit"}\n')
                    assert response(raw, 4)['error']['code'] == 'invalid-id'
                    raw.socket.sendall(b'{"id":5,"command":"status","path":"unused"}\n')
                    assert 'error' in response(raw, 5)
                    raw.socket.sendall(b'{"id":6,"command":"usb.attach","mode":"rw","path":"missing"}\n')
                    assert 'error' in response(raw, 6)  # USB absent on this VM
                    # The last lifecycle request wins, with an explicit failed
                    # completion for the superseded one rather than a silent loss.
                    raw.socket.sendall(b'{"id":7,"command":"pause"}\n{"id":8,"command":"resume"}\n')
                    replies = []
                    deadline = time.monotonic() + 5
                    while not any(r.get('event') == 'completed' and r.get('id') == 8 for r in replies):
                        replies.append(raw.receive(deadline))
                    assert any(r.get('event') == 'completed' and r.get('id') == 7 for r in replies)
                    for identifier, request in enumerate((
                            {'command': 'cdrom.insert'},
                            {'command': 'cdrom.insert', 'path': ''},
                            {'command': 'cdrom.insert', 'path': '/unused.iso', 'mode': 'ro'},
                            {'command': 'cdrom.eject', 'path': '/unused.iso'},
                            {'command': 'cdrom.insert', 'path': '/unused.iso'},
                            {'command': 'cdrom.eject'}), start=9):
                        raw.socket.sendall(json.dumps(dict(request, id=identifier)).encode() + b'\n')
                        reply = response(raw, identifier)
                        expected = 'invalid-command' if identifier < 13 else 'unavailable'
                        assert reply['error']['code'] == expected, reply
                    raw.socket.sendall(b'{"id":15,"command":"cdrom.status"}\n')
                    assert not response(raw, 15)['return']['cdrom']['enabled']
                # Excess input closes only its client (a disconnect, not a
                # timeout). The VM and other clients remain responsive,
                # including when a peer never drains replies.
                with Client(directory) as oversized:
                    try:
                        oversized.socket.sendall(b'x' * (MAXIMUM_LINE_BYTES + 1) + b'\n')
                        while True:
                            oversized.receive(time.monotonic() + 5)
                    except ConnectionError:  # reset or broken pipe while writing
                        pass
                    except MonitorError as error:
                        assert 'disconnected' in str(error), error
                with Client(directory) as slow, Client(directory) as client:
                    try:
                        slow.socket.sendall(b''.join(json.dumps({'id': i, 'command': 'status'}).encode() + b'\n'
                                                     for i in range(1, 2001)))
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # dropping the undrained client is the intended bound
                    assert client.request({'command': 'pause'})['completed']
                    assert client.request({'command': 'resume'})['completed']
                # Command client uses the same protocol and exits independently.
                result = subprocess.run([sys.executable, str(ROOT / 'scripts/vm/monitor.py'), str(directory),
                                         '-c', 'status'], capture_output=True, timeout=10)
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout)['state'] == 'running'
                if backend != 'hvf':
                    with ExitStack() as clients:
                        for _ in range(4):
                            clients.enter_context(Client(directory))
                        try:
                            with Client(directory, timeout=2):
                                raise AssertionError('accepted a fifth monitor client')
                        except (MonitorError, ConnectionResetError):
                            pass
                    # Complete silence while idle is allowed; an unfinished
                    # request instead has a fixed ten-second framing deadline.
                    with Client(directory) as partial:
                        partial.socket.sendall(b'{"id":1')
                        try:
                            while True:
                                partial.receive(time.monotonic() + 12)
                        except MonitorError as error:
                            assert 'disconnected' in str(error), error
                with Client(directory) as client:
                    assert client.request({'command': 'quit'})['accepted']
                stdout, stderr = process.communicate(timeout=5)
                assert process.returncode == 0 and not stdout and not stderr, (stdout, stderr)
                assert not directory.exists(), 'monitor did not remove its owned endpoint'
            finally:
                stop(process)
        # A pre-existing directory and any contents are preserved on rejection.
        occupied = root / 'occupied'
        occupied.mkdir()
        marker = occupied / 'control.sock'
        marker.write_bytes(b'not a socket')
        process = running(args.binary, occupied)
        try:
            _, diagnostic = process.communicate(timeout=5)
            assert process.returncode != 0 and b'must be new' in diagnostic, diagnostic
            assert marker.read_bytes() == b'not a socket'
        finally:
            stop(process)
        # Monitor setup does not turn pipe bytes into terminal escape commands.
        directory = root / 'pipe'
        result = subprocess.run([str(args.binary.resolve()), '--image', str(ROOT / 'build/guests/uart_irq.elf'),
                                 '--monitor-dir', str(directory), '--timeout-ms', '3000'],
                                input=b'\x01ustatus\n', capture_output=True, timeout=5)
        assert result.returncode == 0 and result.stdout == b'\x01\n', (result.returncode, result.stdout, result.stderr)
        assert not directory.exists()
    print('Monitor: interpreter/HVF lifecycle, capture, framing, IDs, reconnect, bounded clients, pipe isolation, quit and endpoint ownership')


if __name__ == '__main__':
    main()
