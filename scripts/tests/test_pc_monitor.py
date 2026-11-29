#!/usr/bin/env python3
"""PC monitor lifecycle, capability errors, PCI presence and private socket policy."""
import argparse
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, encode_bytes, decode_bytes
from test_host_monitor import until, response, stop
from test_linux import ROOT


def rejected(client, request):
    try:
        client.request(request)
    except MonitorError:
        return
    raise AssertionError(f'request unexpectedly accepted: {request}')


# Real-mode COM1 echo: program the 16550 divisor latch for 115200 baud 8N1,
# print 'R', then echo every received byte, polling LSR.DR (bit 0) before
# reading and LSR.THRE (bit 5) before each write. Raw encodings keep this
# oracle independent of the emulator's x86 decoder tables.
ECHO_CODE = bytes.fromhex(
    'ba fb 03 b0 80 ee'  # LCR (0x3fb) = 0x80: DLAB selects the divisor latches
    'ba f8 03 b0 01 ee'  # DLL (0x3f8) = 1: 1.8432 MHz / (16 * 1) = 115200 baud
    'ba f9 03 b0 00 ee'  # DLM (0x3f9) = 0
    'ba fb 03 b0 03 ee'  # LCR = 0x03: 8 data bits, no parity, one stop bit
    'ba fd 03 ec a8 20 74 fb'  # wait for THRE
    'ba f8 03 b0 52 ee'  # out 'R'
    'ba fd 03 ec a8 01 74 fb'  # loop: wait for DR
    'ba f8 03 ec 88 c4'  # in al, then keep it in ah
    'ba fd 03 ec a8 20 74 fb'  # wait for THRE
    'ba f8 03 88 e0 ee eb e2')  # out the byte; jmp loop


def echo_bios(path):
    rom = bytearray(65536)
    rom[0xfff0:0xfff5] = bytes.fromhex('ea 00 00 00 f0')  # JMP FAR F000:0000
    rom[:len(ECHO_CODE)] = ECHO_CODE
    path.write_bytes(rom)


def agent_checks(binary, bios, directory):
    process = subprocess.Popen([str(binary.resolve()), '--bios', str(bios), '--ram-mib', '16', '--backend', 'jit',
                                '--monitor-dir', str(directory), '--timeout-ms', '30000'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
        with Client(directory) as client:
            # The first event uses the Arm-compatible state shape.
            assert client.next_event()['event'] == 'state'
            assert 'usb.attach' not in client.commands and 'serial.write' in client.commands
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'R'), 'offset': 0, 'timeout_ms': 10000})
            assert client.request({'command': 'serial.write', 'data_base64': encode_bytes(b'Skopje\n')})['accepted_bytes'] == 7
            match = client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'Skopje\n'), 'offset': 0, 'timeout_ms': 10000})
            assert match == {'match_offset': 1, 'next_offset': 8, 'truncated': False}, match
            read = client.request({'command': 'serial.read', 'offset': 0})
            assert decode_bytes(read['data_base64']) == b'RSkopje\n' and read['dropped'] == 0
            status = client.request({'command': 'input.status'})
            assert status['keyboard'] and status['pointer'] == 'relative' and status['enabled'], status
            # PS/2 is relative-only: absolute positions are refused, not dropped.
            rejected(client, {'command': 'input.pointer.move', 'x': 1, 'y': 1})
            client.request({'command': 'input.pointer.relative', 'dx': 5, 'dy': -3})
            client.request({'command': 'input.key', 'keys': ['ctrl', 'alt', 'delete']})
            client.request({'command': 'input.type', 'text': 'pc'})
            info = client.request({'command': 'screen.info'})
            assert info['pointer'] == 'relative'
            if not info['active']:  # this ROM never programs VGA
                rejected(client, {'command': 'screen.capture', 'path': str(directory.parent / 'none.ppm')})
            client.request({'command': 'quit'})
        stdout, _ = process.communicate(timeout=10)
        assert process.returncode == 0 and stdout == b'RSkopje\n', stdout
    finally:
        stop(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, action='append', required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='pc-mon-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        rom = bytearray(65536)  # Architectural 64-KiB BIOS window.
        rom[0xfff0:0xfff5] = bytes.fromhex('ea 00 00 00 f0')  # JMP FAR F000:0000.
        # Real-mode PCI config mechanism 1: select bus0/slot9/function0,
        # read vendor/device, compare the modern console identity, print P/F
        # through debugcon, then CLI/HLT. Raw encodings keep this oracle independent.
        code = bytes.fromhex('fa ba f8 0c 66 b8 00 48 00 80 66 ef ba fc 0c 66 ed '
                             '66 3d f4 1a 43 10 75 04 b0 50 eb 02 b0 46 ba 02 04 ee f4')
        rom[:len(code)] = code
        bios = root / 'bios.bin'
        bios.write_bytes(rom)
        for number, binary in enumerate(args.binary):
            for backend in ('interp', 'jit'):
                directory = root / f'{number}-{backend}'
                process = subprocess.Popen([str(binary.resolve()), '--bios', str(bios), '--ram-mib', '16',
                    '--backend', backend, '--guest-agent', '--clipboard', '--rng', 'host', '--balloon', '--share-profile', '--monitor-dir', str(directory), '--timeout-ms', '30000'],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
                    assert process.poll() is None, process.stderr.read()
                    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
                    assert stat.S_IMODE((directory / 'control.sock').stat().st_mode) == 0o600
                    with Client(directory) as client:
                        until(lambda: client.request({'command': 'status'})['pc'] == len(code))
                        state = client.request({'command': 'guest.status'})
                        assert state['guest']['enabled'] and not state['guest']['driver_ready'] and not state['guest']['connected']
                        balloon = client.request({'command': 'balloon.status'})['balloon']
                        assert balloon['enabled'] and not balloon['driver_ready']
                        clipboard = client.request({'command': 'clipboard.status'})['clipboard']
                        assert clipboard['enabled'] and not clipboard['ready'] and not clipboard['guest_text']
                        profile = client.request({'command': 'fs.stats'})
                        assert profile['filesystems'] == [] and profile['backend_run']['samples'] > 0
                        rejected(client, {'command': 'fs.stats', 'text': 'extra'})
                        for request in ({'command': 'guest.ping'}, {'command': 'guest.shutdown'},
                                        {'command': 'guest.put', 'path': '/tmp/a'}, {'command': 'capture'},
                                        {'command': 'status', 'path': '/tmp/a'},
                                        {'command': 'balloon.target', 'target_mib': 16},
                                        {'command': 'balloon.target'},
                                        {'command': 'balloon.target', 'target_mib': 16, 'path': '/tmp/a'}):
                            rejected(client, request)
                        for request in ({'command': 'clipboard.copy'}, {'command': 'clipboard.take'},
                                        {'command': 'clipboard.paste', 'text': 'offline'},
                                        {'command': 'clipboard.paste'}, {'command': 'clipboard.copy', 'text': 'extra'},
                                        {'command': 'clipboard.status', 'path': '/tmp/a'},
                                        {'command': 'status', 'text': 'extra'}):
                            rejected(client, request)
                        client.request({'command': 'pause'})
                        assert client.request({'command': 'status'})['state'] == 'paused'
                        rejected(client, {'command': 'guest.info'})
                        paused_epoch = client.request({'command': 'status'})['epoch']
                        client.request({'command': 'reset'})
                        after = client.request({'command': 'status'})
                        assert after['state'] == 'paused' and after['epoch'] > paused_epoch

                        client.request({'command': 'resume'})
                        until(lambda: client.request({'command': 'status'})['pc'] == len(code))
                        epoch = client.request({'command': 'status'})['epoch']
                        client.request({'command': 'reset'})
                        assert client.request({'command': 'status'})['epoch'] > epoch
                        until(lambda: client.request({'command': 'status'})['pc'] == len(code))
                        # Framing split across writes; stale IDs are rejected on
                        # this connection without affecting other peers or the VM.
                        identifier = client.next_id
                        client.next_id += 1
                        wire = json.dumps({'id': identifier, 'command': 'status'}).encode() + b'\n'
                        client.socket.sendall(wire[:7])
                        client.socket.sendall(wire[7:])
                        assert 'return' in response(client, identifier)
                        client.socket.sendall(wire)
                        assert response(client, identifier)['error']['code'] == 'invalid-id'
                        client.request({'command': 'quit'})
                    stdout, stderr = process.communicate(timeout=10)
                    assert process.returncode == 0 and stdout == b'', (stdout, stderr)
                    assert stderr == b'PPP', stderr  # One successful PCI probe per epoch.
                    until(lambda: not directory.exists())
                finally:
                    stop(process)
            # Disabled agent remains queryable, with no pretend readiness.
            directory = root / f'{number}-off'
            process = subprocess.Popen([str(binary.resolve()), '--bios', str(bios), '--ram-mib', '16',
                '--monitor-dir', str(directory), '--timeout-ms', '30000'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                until(lambda: (directory / 'control.sock').exists())
                with Client(directory) as client:
                    until(lambda: client.request({'command': 'status'})['pc'] == len(code))
                    assert not client.request({'command': 'guest.status'})['guest']['enabled']
                    assert not client.request({'command': 'balloon.status'})['balloon']['enabled']
                    assert not client.request({'command': 'clipboard.status'})['clipboard']['enabled']
                    assert client.request({'command': 'fs.stats'}) == {'filesystems': []}
                    rejected(client, {'command': 'guest.ping'})
                    client.request({'command': 'quit'})
                stdout, stderr = process.communicate(timeout=10)
                assert process.returncode == 0 and stdout == b'' and stderr == b'F', (stdout, stderr)
            finally:
                stop(process)
            echo = root / 'echo.bin'
            echo_bios(echo)
            agent_checks(binary, echo, root / f'{number}-agent')
            for flags in (['--monitor-dir', ''], ['--monitor-dir', 'a', '--monitor-dir', 'b']):
                result = subprocess.run([str(binary.resolve()), '--help', *flags], capture_output=True, timeout=10)
                assert result.returncode == 2
    print('PC monitor/guest-agent PCI and lifecycle checks passed')


if __name__ == '__main__':
    main()
