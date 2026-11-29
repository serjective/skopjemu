#!/usr/bin/env python3
"""Protocol-2 paused inspection, translation, breakpoints and stepping.

Expectations come from the guests themselves: paging_spin.S's hand-written
page tables and monitor_O0.elf's symbol table (read here with an independent
ELF parser), never from the emulator's translation or capture code.
"""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, encode_bytes, decode_bytes
from test_host_monitor import until, stop
from test_linux import ROOT

# paging_spin.S: L0 at 0x40010000 points to L1 at 0x40011000. L1[0] is a
# 1-GiB device block at 0 (AF | valid, AttrIndx 0 = MAIR byte 0x00) and L1[1]
# a 1-GiB normal block at 0x40000000 (AF | AttrIndx 1 | valid).
TABLE_L0, TABLE_L1 = 0x40010000, 0x40011000
L1_ENTRIES = struct.pack('<QQ', 0x401, 0x40000405)
TCR, MAIR = 0x800010, 0xff00  # T0SZ=16, EPD1; MAIR byte 1 = normal write-back
SCRATCH = 0x40020000  # RAM above the tables and below the image


def elf_symbol(path, matches):
    data = Path(path).read_bytes()
    assert data[:4] == b'\x7fELF' and data[4] == 2 and data[5] == 1
    section_offset, = struct.unpack_from('<Q', data, 0x28)
    entry_size, count = struct.unpack_from('<HH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, section_offset + index * entry_size) for index in range(count)]
    for _, kind, _, _, offset, size, link, _, _, symbol_size in sections:
        if kind != 2:  # SHT_SYMTAB
            continue
        strings = sections[link][4]
        found = {}
        for start in range(offset, offset + size, symbol_size):
            name_offset, _, _, _, value, _ = struct.unpack_from('<IBBHQQ', data, start)
            end = data.index(b'\0', strings + name_offset)
            name = data[strings + name_offset:end].decode()
            if matches(name):
                found[name] = value
        if len(found) == 1:
            return next(iter(found.values()))
        raise AssertionError(f'expected one matching symbol in {path}, found {sorted(found)}')
    raise AssertionError(f'{path} has no symbol table')


def yugo_function(path, module, function):
    """Address of a Yugolang function. The toolchain names it yugo_<module id>_<module>_<function>;
    the module id is a build hash, so only the readable suffix is matched."""
    suffix = f'_{module}_{function}'
    return elf_symbol(path, lambda name: name.startswith('yugo_') and name.endswith(suffix))


def launch(binary, directory, backend, image, debug=True):
    command = [str(binary.resolve()), '--backend', backend, '--image', str(image),
               '--monitor-dir', str(directory), '--timeout-ms', '120000']
    if debug:
        command.append('--monitor-debug')
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    until(lambda: (directory / 'control.sock').exists() or process.poll() is not None)
    assert process.poll() is None, process.stderr.read()
    return process


def failed(client, request, code=None):
    try:
        client.request(request)
    except MonitorError as error:
        assert code is None or error.code == code, (request, error.code, str(error))
        return str(error)
    raise AssertionError(f'request unexpectedly succeeded: {request}')


def register(records, name, cpu=0):
    values = [record for record in records if record['section'] == 'aarch64.cpu'
              and record['instance'] == cpu and record['name'] == name]
    assert len(values) == 1, (name, values)
    return int(values[0]['value'], 16)


def read(client, address, length, space='physical'):
    reply = client.request({'command': 'memory.read', 'address': hex(address), 'length': length, 'space': space})
    assert reply['length'] == length and reply['space'] == space
    return decode_bytes(reply['data_base64'])


def inspection(binary, backend, root):
    directory = root / f'{backend}-paging'
    process = launch(binary, directory, backend, ROOT / 'build/guests/paging_spin.elf')
    try:
        with Client(directory) as client:
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'P'), 'offset': 0, 'timeout_ms': 10000})
            failed(client, {'command': 'cpu.state'}, 'unavailable')  # running VMs are not inspected
            client.request({'command': 'pause'})
            state = client.request({'command': 'cpu.state', 'cpu': 0, 'sections': ['aarch64.cpu']})['records']
            assert register(state, 'SCTLR_EL1') & 1 and register(state, 'TTBR0_EL1') == TABLE_L0
            assert register(state, 'TCR_EL1') == TCR and register(state, 'MAIR_EL1') == MAIR
            assert {record['section'] for record in state} == {'aarch64.cpu'}

            assert read(client, TABLE_L1, 16) == L1_ENTRIES
            assert read(client, TABLE_L1, 16, 'virtual') == L1_ENTRIES  # identity-mapped normal memory
            def translate(address, **fields):
                return client.request(dict({'command': 'memory.translate', 'address': hex(address)}, **fields))
            assert translate(TABLE_L1 + 8) == {'address': hex(TABLE_L1 + 8), 'mapped': True,
                                              'physical': hex(TABLE_L1 + 8), 'device': False}
            uart = translate(0x09000000)
            assert uart['mapped'] and uart['device'] and uart['physical'] == '0x9000000'
            hole = translate(0x80000000)  # L1[2] is invalid
            assert (hole['mapped'], hole['fault'], hole['level']) == (False, 'translation', 1), hole
            high = translate(0xffff000000000000)  # TTBR1 walks disabled by EPD1
            assert (high['mapped'], high['fault'], high['level']) == (False, 'translation', 0), high
            # The UART block is device memory: inspection never touches MMIO.
            assert 'device' in failed(client, {'command': 'memory.read', 'address': '0x9000000', 'length': 4, 'space': 'virtual'})
            assert 'RAM' in failed(client, {'command': 'memory.read', 'address': '0x0', 'length': 4})

            message = 'Македонија'.encode()
            client.request({'command': 'memory.write', 'address': hex(SCRATCH), 'data_base64': encode_bytes(message)})
            assert read(client, SCRATCH, len(message)) == message
            # A virtual write spanning a 4-KiB page boundary is checked page by page.
            boundary = SCRATCH + 0x1000 - 2
            client.request({'command': 'memory.write', 'address': hex(boundary), 'space': 'virtual',
                            'data_base64': encode_bytes(b'ABCD')})
            assert read(client, boundary, 4) == b'ABCD' and read(client, boundary, 4, 'virtual') == b'ABCD'
            failed(client, {'command': 'memory.read', 'address': '0x1', 'length': 32769}, 'invalid-command')
            failed(client, {'command': 'memory.read', 'address': '0xffffffffffffffff', 'length': 2}, 'invalid-command')
            failed(client, {'command': 'memory.translate', 'address': '0x0', 'access': 'jump'}, 'invalid-command')

            status = client.request({'command': 'debug.status'})
            assert status['enabled'] and status['execution_control'] == (backend != 'hvf'), status
            if backend == 'hvf':
                failed(client, {'command': 'debug.break.add', 'address': '0x40000000'}, 'unavailable')
                failed(client, {'command': 'debug.step'}, 'unavailable')
            else:
                # The spin loop is one branch to itself: each step stays at the same PC.
                loop = register(state, 'PC')
                stepped = client.request({'command': 'debug.step', 'count': 3})
                assert stepped['reason'] == 'step' and int(stepped['pc'], 16) == loop, stepped
            client.request({'command': 'resume'})
            client.request({'command': 'quit'})
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)


def execution(binary, backend, root):
    image = ROOT / 'build/guests/monitor_O0.elf'
    target = yugo_function(image, 'Main', 'ram_check')  # runs for the guest's 'c' command
    directory = root / f'{backend}-monitor'
    process = launch(binary, directory, backend, image)
    try:
        with Client(directory) as client:
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'skopje>'), 'offset': 0, 'timeout_ms': 20000})
            status = client.request({'command': 'debug.break.add', 'address': hex(target)})
            assert status['breakpoints'] == [hex(target)]
            client.request({'command': 'serial.write', 'data_base64': encode_bytes(b'c')})
            event = client.next_event(timeout=20)
            while event.get('event') != 'debug':
                event = client.next_event(timeout=20)
            assert event['data']['reason'] == 'breakpoint' and int(event['data']['pc'], 16) == target, event
            assert client.request({'command': 'status'})['state'] == 'paused'
            # The prologue is straight-line: sub sp; stp x29, x30; add x29.
            first = client.request({'command': 'debug.step'})
            assert (first['reason'], int(first['pc'], 16)) == ('step', target + 4), first
            second = client.request({'command': 'debug.step', 'count': 2})
            assert int(second['pc'], 16) == target + 12 and second['generation'] == first['generation'] + 1
            state = client.request({'command': 'cpu.state', 'sections': ['aarch64.cpu']})['records']
            assert register(state, 'PC') == target + 12
            # Continue past the breakpoint; the next 'c' command hits it again.
            start = client.request({'command': 'serial.read'})['end_offset']
            client.request({'command': 'debug.break.remove', 'address': hex(target)})
            client.request({'command': 'debug.break.add', 'address': hex(target)})
            identifier = client.next_id
            client.next_id += 1
            client.socket.sendall((
                '{"id":%d,"command":"debug.continue"}\n' % identifier).encode())
            accepted = client.receive(__import__('time').monotonic() + 10)
            while accepted.get('id') != identifier:
                accepted = client.receive(__import__('time').monotonic() + 10)
            assert accepted.get('accepted'), accepted
            with Client(directory) as other:
                other.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'0x43d64bc9eec23300'),
                               'offset': start, 'timeout_ms': 60000})
                other.request({'command': 'serial.write', 'data_base64': encode_bytes(b'c')})
            deadline = __import__('time').monotonic() + 30
            reply = client.receive(deadline)
            while reply.get('id') != identifier:
                reply = client.receive(deadline)
            assert reply['return']['reason'] == 'breakpoint' and int(reply['return']['pc'], 16) == target, reply
            client.request({'command': 'debug.break.remove', 'address': hex(target)})
            failed(client, {'command': 'debug.break.remove', 'address': hex(target)}, 'unavailable')
            client.request({'command': 'resume'})
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'0x43d64bc9eec23300'),
                            'offset': start + 1, 'timeout_ms': 60000})
            client.request({'command': 'serial.write', 'data_base64': encode_bytes(b'q')})  # PSCI SYSTEM_OFF
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)


def without_flag(binary, root):
    directory = root / 'no-debug'
    process = launch(binary, directory, 'interp', ROOT / 'build/guests/paging_spin.elf', debug=False)
    try:
        with Client(directory) as client:
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'P'), 'offset': 0, 'timeout_ms': 10000})
            client.request({'command': 'pause'})
            assert read(client, TABLE_L1, 16) == L1_ENTRIES  # reads stay available
            assert '--monitor-debug' in failed(client, {'command': 'memory.write', 'address': hex(SCRATCH),
                                                        'data_base64': encode_bytes(b'x')}, 'unavailable')
            failed(client, {'command': 'debug.break.add', 'address': hex(SCRATCH)}, 'unavailable')
            assert not client.request({'command': 'debug.status'})['enabled']
            client.request({'command': 'quit'})
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)
    result = subprocess.run([str(binary.resolve()), '--monitor-debug', '--image', str(ROOT / 'build/guests/spin.elf')],
                            capture_output=True, timeout=10)
    assert result.returncode != 0 and b'--monitor-debug requires --monitor-dir' in result.stderr, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--backend', action='append', choices=('interp', 'jit', 'hvf'))
    args = parser.parse_args()
    backends = args.backend or ('interp', 'jit', 'hvf')
    with tempfile.TemporaryDirectory(prefix='dbg-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        for backend in backends:
            inspection(args.binary, backend, root)
            if backend != 'hvf':
                execution(args.binary, backend, root)
        without_flag(args.binary, root)
    print('debug monitor checks passed')


if __name__ == '__main__':
    main()
