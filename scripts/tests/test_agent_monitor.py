#!/usr/bin/env python3
"""Protocol-2 screen, input and serial monitor control against an independent guest.

The bare-metal virtio_input fixture (tests/guests/virtio_input.S) paints a
16-pixel magenta square at the upper-left for KEY_A, a yellow square at the
pointer for a left click and a cyan square at the upper-right for a vertical
wheel event, printing K, P and W. Expected colours and square geometry below
come from that assembly source, not from the emulator's encoders.
"""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile
import threading

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, encode_bytes, decode_bytes
from test_host_monitor import until, stop
from test_linux import ROOT
from test_gpu import read_ppm

WIDTH, HEIGHT = 320, 240  # virtio_gpu.S resource size
PATCH = 16  # PATCH_SIZE in virtio_input.S
MAGENTA, YELLOW, CYAN = (255, 0, 255), (255, 255, 0), (0, 255, 255)  # BGRX words read as RGB
WAIT_MS = 10000


def pixel(picture, x, y):
    width, _, rgb = picture
    offset = (y * width + x) * 3
    return tuple(rgb[offset:offset + 3])


def serial_wait(client, text, offset=0):
    return client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(text),
                           'offset': offset, 'timeout_ms': WAIT_MS})


def capture(client, path):
    client.request({'command': 'screen.wait', 'condition': 'stable', 'stable_ms': 100, 'timeout_ms': WAIT_MS})
    reply = client.request({'command': 'screen.capture', 'path': str(path), 'cursor': False})
    assert (reply['width'], reply['height'], reply['format']) == (WIDTH, HEIGHT, 'ppm'), reply
    return read_ppm(path)


def rejected(client, request, code=None):
    try:
        client.request(request)
    except MonitorError as error:
        assert code is None or error.code == code, (request, error.code, str(error))
        return str(error)
    raise AssertionError(f'request unexpectedly accepted: {request}')


def protocol_checks(directory):
    # Every connection speaks protocol 2 from the greeting on; `protocol`
    # confirms version 2 and refuses the removed version 1.
    with Client(directory) as client:
        assert client.greeting['versions'] == [2]
        assert 'screen.info' in client.commands and 'serial.wait' in client.commands
        confirmed = client.request({'command': 'protocol', 'version': 2})
        assert confirmed == {'version': 2, 'commands': client.commands}, confirmed
        rejected(client, {'command': 'protocol', 'version': 1}, 'unavailable')
        assert client.request({'command': 'status'})['state'] in ('starting', 'running')
        rejected(client, {'command': 'status', 'version': 2}, 'invalid-command')
        schema = {entry['name']: entry for entry in client.request({'command': 'describe'})['commands']}
        fields = {field['name']: field for field in schema['input.pointer.move']['fields']}
        assert fields['x'] == {'name': 'x', 'type': 'integer', 'required': True}
        rejected(client, {'command': 'status', 'x': 1}, 'invalid-command')
        rejected(client, {'command': 'input.pointer.move', 'x': 1}, 'invalid-command')
        rejected(client, {'command': 'protocol', 'version': 3}, 'unavailable')


def interrupted_typing(directory):
    # A long hold keeps the script pending; a pause on another connection
    # changes the input generation and must fail it explicitly.
    outcome = {}
    with Client(directory) as typist, Client(directory) as controller:
        def type_slowly():
            try:
                typist.request({'command': 'input.type', 'text': 'aaaa', 'hold_ms': 2000})
                outcome['result'] = 'completed'
            except MonitorError as error:
                outcome['result'] = str(error)
        worker = threading.Thread(target=type_slowly)
        worker.start()
        until(lambda: controller.request({'command': 'input.status'})['pending'])
        controller.request({'command': 'pause'})
        worker.join(timeout=WAIT_MS / 1000)
        assert 'interrupted' in outcome.get('result', ''), outcome
        status = controller.request({'command': 'input.status'})
        assert not status['enabled'] and not status['pending'], status
        rejected(controller, {'command': 'input.key', 'keys': ['a']}, 'unavailable')
        controller.request({'command': 'resume'})


def exercise(binary, backend, root):
    directory = root / backend
    process = subprocess.Popen([str(binary.resolve()), '--backend', backend, '--display', 'headless',
                                '--image', str(ROOT / 'build/guests/virtio_input.elf'),
                                '--monitor-dir', str(directory), '--timeout-ms', '120000'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
        assert process.poll() is None, process.stderr.read()
        protocol_checks(directory)
        with Client(directory) as client:
            assert serial_wait(client, b'GI')['match_offset'] == 0
            until(lambda: client.request({'command': 'screen.info'})['active'])
            info = client.request({'command': 'screen.info'})
            assert (info['width'], info['height'], info['pointer'], info['keyboard']) == (WIDTH, HEIGHT, 'absolute', True), info
            before = capture(client, root / f'{backend}-before.ppm')
            assert pixel(before, 4, 4) != MAGENTA and pixel(before, 104, 64) != YELLOW

            client.request({'command': 'input.key', 'keys': ['A']})  # names are case-insensitive
            serial_wait(client, b'K')
            # The upper-left 16x16 square is magenta; ask the screen for its digest.
            expected = hashlib.sha256(bytes(MAGENTA) * PATCH * PATCH).hexdigest()
            digest = client.request({'command': 'screen.wait', 'condition': 'digest', 'digest': expected,
                                     'left': 0, 'top': 0, 'width': PATCH, 'height': PATCH, 'timeout_ms': WAIT_MS})
            assert digest['digest'] == expected

            client.request({'command': 'input.pointer.move', 'x': 100, 'y': 60})
            client.request({'command': 'input.button', 'button': 'left'})
            serial_wait(client, b'P')
            client.request({'command': 'input.scroll', 'dy': 1})
            serial_wait(client, b'W')
            after = capture(client, root / f'{backend}-after.ppm')
            assert pixel(after, 4, 4) == MAGENTA and pixel(after, PATCH - 1, PATCH - 1) == MAGENTA
            # The guest maps the axis with (value * WIDTH) >> 15; pixel 100/60 stays 100/60.
            assert pixel(after, 100, 60) == YELLOW and pixel(after, 100 + PATCH - 1, 60 + PATCH - 1) == YELLOW
            assert pixel(after, 99, 60) != YELLOW and pixel(after, 100 + PATCH, 60) != YELLOW
            assert pixel(after, WIDTH - PATCH, 0) == CYAN and pixel(after, WIDTH - 1, PATCH - 1) == CYAN

            read = client.request({'command': 'serial.read', 'offset': 0})
            assert decode_bytes(read['data_base64']) == b'GIKPW' and read['next_offset'] == 5, read
            assert not read['truncated'] and read['oldest_offset'] == 0

            message = rejected(client, {'command': 'input.pointer.relative', 'dx': 1, 'dy': 0}, 'invalid-command')
            assert 'input.pointer.move' in message
            rejected(client, {'command': 'input.pointer.move', 'x': WIDTH, 'y': 0}, 'invalid-command')
            rejected(client, {'command': 'input.type', 'text': 'Македонија'}, 'invalid-command')
            rejected(client, {'command': 'input.key', 'keys': ['hyper']}, 'invalid-command')
            rejected(client, {'command': 'serial.write', 'data_base64': '!!'}, 'invalid-command')
            try:
                client.request({'command': 'screen.wait', 'condition': 'changed', 'timeout_ms': 300})
                raise AssertionError('a settled screen reported a change')
            except MonitorError as error:
                assert error.code == 'failed' and 'timeout' in str(error)

        interrupted_typing(directory)

        with Client(directory) as client:
            # Guest reboot through the serial path; the tap keeps its offsets.
            start = client.request({'command': 'serial.read'})['end_offset']
            assert client.request({'command': 'serial.write', 'data_base64': encode_bytes(b'b')})['accepted_bytes'] == 1
            assert serial_wait(client, b'GI', start)['match_offset'] >= start
            client.request({'command': 'input.key', 'keys': ['a']})
            serial_wait(client, b'K', start)
            client.request({'command': 'serial.write', 'data_base64': encode_bytes(b'q')})  # PSCI SYSTEM_OFF
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)
        assert stdout.startswith(b'GIKPW') and stdout.count(b'GI') == 2, stdout
    finally:
        stop(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--backend', action='append', choices=('interp', 'jit', 'hvf'))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='agent-', dir=ROOT / 'build') as temporary:
        for backend in args.backend or ('interp', 'jit', 'hvf'):
            exercise(args.binary, backend, Path(temporary))
    print('agent monitor screen/input/serial checks passed')


if __name__ == '__main__':
    main()
