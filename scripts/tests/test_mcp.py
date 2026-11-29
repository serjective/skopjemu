#!/usr/bin/env python3
"""MCP stdio adapter acceptance: JSON-RPC framing, tool groups, screenshots and input.

Drives scripts/vm/skopjemu_mcp.py exactly as an MCP client would, against the
independent virtio_input guest (see test_agent_monitor.py for its contract).
PNG results are decoded here with zlib, independently of the adapter's encoder.
"""
import argparse
import base64
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import zlib

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import ROOT

MCP = ROOT / 'scripts/vm/skopjemu_mcp.py'
WIDTH, HEIGHT, PATCH = 320, 240, 16
MAGENTA, YELLOW, CYAN = (255, 0, 255), (255, 255, 0), (0, 255, 255)


def decode_png(data):
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    offset, idat, header = 8, b'', None
    while offset < len(data):
        length, kind = struct.unpack('>I4s', data[offset:offset + 8])
        payload = data[offset + 8:offset + 8 + length]
        assert zlib.crc32(kind + payload) & 0xffffffff == struct.unpack('>I', data[offset + 8 + length:offset + 12 + length])[0]
        if kind == b'IHDR':
            header = struct.unpack('>IIBBBBB', payload)
        elif kind == b'IDAT':
            idat += payload
        offset += 12 + length
    width, height, depth, colour = header[:4]
    assert (depth, colour) == (8, 2), header  # 8-bit RGB
    raw = zlib.decompress(idat)
    stride = width * 3
    rows = []
    for y in range(height):
        start = y * (stride + 1)
        assert raw[start] == 0  # filter type None
        rows.append(raw[start + 1:start + 1 + stride])
    return width, height, b''.join(rows)


def pixel(image, x, y):
    width, _, rgb = image
    return tuple(rgb[(y * width + x) * 3:(y * width + x) * 3 + 3])


class Session:
    def __init__(self, arguments, trace=None):
        command = [sys.executable, str(MCP), *arguments]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
        self.next_id = 1

    def send(self, payload):
        self.process.stdin.write(payload + '\n')
        self.process.stdin.flush()

    def rpc(self, method, params=None):
        identifier = self.next_id
        self.next_id += 1
        message = {'jsonrpc': '2.0', 'id': identifier, 'method': method}
        if params is not None:
            message['params'] = params
        self.send(json.dumps(message))
        reply = json.loads(self.process.stdout.readline())
        assert reply['jsonrpc'] == '2.0' and reply['id'] == identifier, reply
        return reply

    def call(self, name, **arguments):
        reply = self.rpc('tools/call', {'name': name, 'arguments': arguments})
        assert 'result' in reply, reply
        return reply['result']

    def ok(self, name, **arguments):
        result = self.call(name, **arguments)
        assert not result['isError'], (name, result)
        return result

    def image(self, result):
        images = [item for item in result['content'] if item['type'] == 'image']
        assert len(images) == 1 and images[0]['mimeType'] == 'image/png'
        return decode_png(base64.b64decode(images[0]['data']))

    def close(self):
        self.process.stdin.close()
        code = self.process.wait(timeout=30)
        return code, self.process.stderr.read()


def initialize(session, version='2025-06-18'):
    reply = session.rpc('initialize', {'protocolVersion': version, 'capabilities': {},
                                       'clientInfo': {'name': 'skopjemu-test', 'version': '1'}})
    session.send(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
    return reply['result']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mcp-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        trace = root / 'trace'
        emulator = [str(args.binary.resolve()), '--backend', 'interp', '--display', 'headless',
                    '--image', str(ROOT / 'build/guests/virtio_input.elf'), '--timeout-ms', '120000', '--monitor-debug']
        launched = Session(['--allow', 'observe,input,control,debug', '--on-exit', 'leave',
                            '--trace-dir', str(trace), '--', *emulator])
        result = initialize(launched)
        assert result['protocolVersion'] == '2025-06-18' and result['serverInfo']['name'] == 'skopjemu'
        assert result['capabilities'] == {'tools': {'listChanged': False}}
        assert launched.rpc('ping')['result'] == {}
        names = {entry['name'] for entry in launched.rpc('tools/list')['result']['tools']}
        assert {'screenshot', 'left_click', 'key', 'serial_wait', 'quit'} <= names
        # Media is not allowed; this bare VM has no power button, guest agent or clipboard.
        assert not names & {'guest_upload', 'cdrom_insert', 'powerdown', 'guest_shutdown', 'clipboard_copy'}, names
        # Protocol errors versus tool errors.
        assert launched.rpc('no/such')['error']['code'] == -32601
        assert launched.rpc('tools/call', {'name': 'guest_upload', 'arguments': {}})['error']['code'] == -32602
        launched.send('{not json')
        assert json.loads(launched.process.stdout.readline())['error']['code'] == -32700
        bad = launched.call('left_click', x='10', y=1)
        assert bad['isError'] and 'integer' in bad['content'][0]['text']

        launched.ok('serial_wait', text='GI', offset=0)
        launched.ok('wait_for_screen', condition='stable', stable_ms=100)
        first = launched.image(launched.ok('screenshot', cursor=False))
        assert first[:2] == (WIDTH, HEIGHT) and pixel(first, 4, 4) != MAGENTA
        launched.ok('key', keys='A')
        launched.ok('serial_wait', text='K', offset=0)
        clicked = launched.ok('left_click', x=100, y=60, settle_ms=100, return_screenshot=True)
        launched.ok('serial_wait', text='P', offset=0)
        launched.ok('scroll', dy=1)
        launched.ok('serial_wait', text='W', offset=0)
        launched.ok('wait_for_screen', condition='stable', stable_ms=100)
        after = launched.image(launched.ok('screenshot', cursor=False))
        assert pixel(after, 0, 0) == MAGENTA and pixel(after, 100, 60) == YELLOW
        assert pixel(after, 115, 75) == YELLOW and pixel(after, WIDTH - 1, 0) == CYAN
        assert launched.image(clicked)[:2] == (WIDTH, HEIGHT)
        zoom = launched.image(launched.ok('screenshot', region={'left': 100, 'top': 60, 'width': 16, 'height': 16}, cursor=False))
        assert zoom[:2] == (16, 16) and all(pixel(zoom, x, y) == YELLOW for x in (0, 15) for y in (0, 15))
        serial = launched.ok('serial_read', offset=0)
        assert serial['content'][0]['text'] == 'GIKPW'
        assert launched.call('mouse_move', x=WIDTH, y=0)['isError']
        assert launched.call('relative_mouse', dx=1, dy=1)['isError']
        assert launched.call('type', text='Македонија')['isError']

        # Paused inspection through the debug group. The fixture's first RAM
        # word is its entry instruction; any value proves a RAM read happened.
        launched.ok('pause')
        state = json.loads(launched.ok('cpu_state', sections=['aarch64.cpu'])['content'][0]['text'])
        assert any(record['name'] == 'PC' for record in state['records'])
        memory = json.loads(launched.ok('memory_read', address='0x40000000', length=4)['content'][0]['text'])
        assert len(bytes.fromhex(memory['hex'])) == 4
        launched.ok('memory_write', address='0x40100000', hex='4d4b')
        assert json.loads(launched.ok('memory_read', address='0x40100000', length=2)['content'][0]['text'])['hex'] == '4d4b'
        stepped = json.loads(launched.ok('step', count=2)['content'][0]['text'])
        assert stepped['reason'] == 'step'
        launched.ok('resume')

        monitor = Path(launched.process.stderr.readline().split(' monitor ')[1].split(';')[0])
        # A second adapter attaches to the same VM with opt-in downscaling.
        scaled = Session(['--attach', str(monitor), '--screenshot-max-edge', '160'])
        initialize(scaled, version='1999-01-01')
        small = scaled.image(scaled.ok('screenshot', cursor=False))
        assert small[:2] == (160, 120)
        # Screenshot pixel 50,30 samples (and clicks) guest pixel 101,61.
        assert pixel(small, 50, 30) == YELLOW
        scaled.ok('left_click', x=55, y=35)
        names = {entry['name'] for entry in scaled.rpc('tools/list')['result']['tools']}
        assert 'quit' not in names and 'left_click' in names  # control is not a default group
        code, _ = scaled.close()
        assert code == 0

        launched.ok('quit')
        code, stderr = launched.close()
        assert code == 0, stderr
        records = [json.loads(line) for line in (trace / 'tools.jsonl').read_text().splitlines()]
        assert [record['tool'] for record in records][-1] == 'quit'
        screenshots = [record for record in records if record['tool'] == 'screenshot']
        digest = screenshots[0]['result'][0]['image_sha256']
        assert (trace / f'{digest}.png').exists()
    print('MCP adapter checks passed')


if __name__ == '__main__':
    main()
