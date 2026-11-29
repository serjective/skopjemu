#!/usr/bin/env python3
"""GDB remote protocol stub (--gdb) on the Arm machine.

A minimal Remote Serial Protocol client written here, independently of the
emulator, checks framing, acknowledgements, the target description, registers,
memory, breakpoints, stepping, interrupts, detach and the HVF refusals.
Expectations come from the guest ELF files (read with an independent parser),
paging_spin.S's hand-written page tables and GDB's documented AArch64 register
numbering. When LLDB is installed (it ships with the Xcode command-line tools),
it also attaches as a real client through `process connect`.
"""
import argparse
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ElementTree

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, encode_bytes, decode_bytes
from test_host_monitor import until, stop
from test_linux import ROOT
from test_debug_monitor import TABLE_L0, TABLE_L1, L1_ENTRIES, TCR, MAIR, SCRATCH

# GDB's AArch64 numbering (org.gnu.gdb.aarch64.core and .fpu): x0..x30 are
# 0..30, then sp, pc and the 32-bit cpsr; v0..v31 are 34..65, then fpsr, fpcr.
SP, PC, CPSR, V0, FPSR, FPCR = 31, 32, 33, 34, 66, 67
# The read-only org.skopjemu.aarch64.system feature that follows them.
SYSTEM = ['sp_el0', 'sp_el1', 'elr_el1', 'spsr_el1', 'esr_el1', 'far_el1', 'vbar_el1',
          'sctlr_el1', 'tcr_el1', 'ttbr0_el1', 'ttbr1_el1', 'mair_el1', 'cntkctl_el1']
FIRST_SYSTEM = 68
# Architectural reset PSTATE for an EL1 entry: D, A, I and F masked, EL1h.
RESET_PSTATE = 0x3c5
RAM_BASE, RAM_BYTES = 0x40000000, 64 << 20  # bare images default to 64 MiB
UART = 0x09000000  # PL011 on the virt machine: MMIO, never RAM
# An `m` read stops at the next 4 KiB page boundary and replies
# with the partial transfer; GDB then asks again for the rest.
READ_PAGE_BYTES = 4096


class Remote:

    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(20)
        self.socket.connect(str(path))
        self.buffer = b''
        self.acknowledge = True

    def close(self):
        self.socket.close()

    def byte(self):
        while not self.buffer:
            chunk = self.socket.recv(65536)
            if not chunk:
                raise EOFError('stub closed the connection')
            self.buffer += chunk
        value, self.buffer = self.buffer[:1], self.buffer[1:]
        return value

    def send(self, payload):
        data = payload.encode() if isinstance(payload, str) else payload
        self.socket.sendall(b'$' + data + b'#%02x' % (sum(data) % 256))
        if self.acknowledge:
            assert self.byte() == b'+', 'stub did not acknowledge'

    def reply(self):
        while self.byte() != b'$':
            pass
        payload = b''
        while (value := self.byte()) != b'#':
            payload += value
        checksum = int(self.byte() + self.byte(), 16)
        assert checksum == sum(payload) % 256, (payload, checksum)
        if self.acknowledge:
            self.socket.sendall(b'+')
        return payload.decode('latin-1')

    def request(self, payload):
        self.send(payload)
        return self.reply()

    def interrupt(self):
        self.socket.sendall(b'\x03')


def little(text):
    return int.from_bytes(bytes.fromhex(text), 'little')


def target_description(remote):
    data, offset = '', 0
    while True:
        part = remote.request('qXfer:features:read:target.xml:%x,200' % offset)
        assert part[0] in 'ml', part[:40]
        data += part[1:]
        offset += len(part) - 1
        if part[0] == 'l':
            return ElementTree.fromstring(data)


def check_description(root):
    assert root.findtext('architecture') == 'aarch64'
    features = [feature.get('name') for feature in root.findall('feature')]
    assert features == ['org.gnu.gdb.aarch64.core', 'org.gnu.gdb.aarch64.fpu', 'org.skopjemu.aarch64.system'], features
    registers = {reg.get('name'): (int(reg.get('regnum')), int(reg.get('bitsize'))) for reg in root.iter('reg')}
    expected = {f'x{index}': (index, 64) for index in range(31)}
    expected.update({'sp': (SP, 64), 'pc': (PC, 64), 'cpsr': (CPSR, 32), 'fpsr': (FPSR, 32), 'fpcr': (FPCR, 32)})
    expected.update({f'v{index}': (V0 + index, 128) for index in range(32)})
    expected.update({name: (FIRST_SYSTEM + index, 64) for index, name in enumerate(SYSTEM)})
    assert registers == expected, set(registers.items()) ^ set(expected.items())
    return [bits // 8 for _, bits in sorted(registers.values())]


def split_registers(text, sizes):
    values, offset = [], 0
    for size in sizes:
        values.append(text[offset:offset + size * 2])
        offset += size * 2
    assert offset == len(text), (offset, len(text))
    return values


def elf_bytes(path, address, count):
    data = Path(path).read_bytes()
    header_offset, = struct.unpack_from('<Q', data, 0x20)
    entry_size, count_headers = struct.unpack_from('<HH', data, 0x36)
    for index in range(count_headers):
        kind, _, offset, virtual, _, file_size, _, _ = struct.unpack_from('<IIQQQQQQ', data, header_offset + index * entry_size)
        if kind == 1 and virtual <= address and address + count <= virtual + file_size:  # PT_LOAD
            start = offset + address - virtual
            return data[start:start + count]
    raise AssertionError(f'{address:#x} is not file-backed in {path}')


def elf_entry(path):
    return struct.unpack_from('<Q', Path(path).read_bytes(), 0x18)[0]


def suffix_symbol(path, suffix):
    """Yugo mangles module-private functions; match the readable suffix."""
    data = Path(path).read_bytes()
    section_offset, = struct.unpack_from('<Q', data, 0x28)
    entry_size, count = struct.unpack_from('<HH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, section_offset + index * entry_size) for index in range(count)]
    for _, kind, _, _, offset, size, link, _, _, symbol_size in sections:
        if kind != 2:  # SHT_SYMTAB
            continue
        strings = sections[link][4]
        for start in range(offset, offset + size, symbol_size):
            name_offset, _, _, _, value, _ = struct.unpack_from('<IBBHQQ', data, start)
            end = data.index(b'\0', strings + name_offset)
            if data[strings + name_offset:end].decode().endswith(suffix):
                return value
    raise AssertionError(f'*{suffix} not found in {path}')


def launch(binary, directory, backend, image, *extra):
    command = [str(binary.resolve()), '--backend', backend, '--image', str(image),
               '--monitor-dir', str(directory), '--gdb', '--timeout-ms', '120000', *extra]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    until(lambda: (directory / 'gdb.sock').exists() or process.poll() is not None)
    assert process.poll() is None, process.stderr.read()
    assert (directory / 'gdb.sock').stat().st_mode & 0o777 == 0o600
    return process


def common_queries(remote):
    supported = remote.request('qSupported:multiprocess+;swbreak+;hwbreak+;xmlRegisters=i386')
    assert set(supported.split(';')) == {'PacketSize=4000', 'qXfer:features:read+', 'QStartNoAckMode+'}, supported
    sizes = check_description(target_description(remote))
    assert remote.request('qXfer:features:read:aarch64-core.xml:0,200').startswith('E')
    assert remote.request('qfThreadInfo') == 'm1' and remote.request('qsThreadInfo') == 'l'
    assert remote.request('qC') == 'QC1' and remote.request('qAttached') == '1'
    assert bytes.fromhex(remote.request('qThreadExtraInfo,1')) == b'CPU 0'
    assert remote.request('Hg1') == 'OK' and remote.request('Hc-1') == 'OK' and remote.request('Hg0') == 'OK'
    assert remote.request('Hg2') == 'E16' and remote.request('T2') == 'E16' and remote.request('T1') == 'OK'
    # Unimplemented packets get the empty "unsupported" reply; GDB then falls back.
    for packet in ('vCont?', 'vMustReplyEmpty', 'qTStatus', 'X40000000,0:', 'Z2,40000000,4', 'z4,40000000,4'):
        assert remote.request(packet) == '', packet
    assert remote.request('mxyz') == 'E16' and remote.request('m40000000,0') == 'E16'
    assert remote.request('P20=0000000000000000') == 'E01' and remote.request('G' + '00' * 8) == 'E01'
    assert remote.request('c40000000') == 'E01'  # resuming elsewhere would need a register write
    return sizes


def inspection(binary, backend, root):
    directory = root / f'{backend}-paging'
    process = launch(binary, directory, backend, ROOT / 'build/guests/paging_spin.elf')
    try:
        with Client(directory) as client:
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'P'), 'offset': 0, 'timeout_ms': 10000})
            remote = Remote(directory / 'gdb.sock')
            sizes = common_queries(remote)
            # A second debugger is accepted and closed at once while one is attached.
            other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            other.settimeout(5)
            other.connect(str(directory / 'gdb.sock'))
            assert other.recv(16) == b''
            other.close()
            assert remote.request('?') == 'T05thread:1;'  # attaching pauses the running VM
            until(lambda: client.request({'command': 'status'})['state'] == 'paused')
            values = split_registers(remote.request('g'), sizes)
            system = {name: little(values[FIRST_SYSTEM + index]) for index, name in enumerate(SYSTEM)}
            assert system['ttbr0_el1'] == TABLE_L0 and system['tcr_el1'] == TCR and system['mair_el1'] == MAIR
            assert system['sctlr_el1'] & 1, system  # SCTLR_EL1.M
            fp = values[V0:FPCR + 1]
            if backend == 'hvf':
                assert all(set(value) == {'x'} for value in fp), fp  # HVF captures no FP/SIMD state
            else:
                assert not any('x' in value for value in values), values
            assert remote.request('m%x,10' % TABLE_L1) == L1_ENTRIES.hex()
            assert remote.request('m%x,4' % UART) == 'E0e'  # device block: MMIO is never accessed
            assert remote.request('m80000000,4') == 'E0e'  # L1[2] is invalid
            # A read stops at the 4-KiB page boundary; GDB asks again for the rest.
            assert len(remote.request('m%x,8' % (SCRATCH + 0xffe))) == 4
            message = 'Македонија'.encode()
            assert remote.request('M%x,%x:%s' % (SCRATCH, len(message), message.hex())) == 'OK'
            reply = client.request({'command': 'memory.read', 'address': hex(SCRATCH), 'length': len(message)})
            assert decode_bytes(reply['data_base64']) == message
            assert remote.request('M%x,1:41' % UART) == 'E0e'
            if backend == 'hvf':
                # Errors, not empty replies: GDB must not fall back to writing BRK.
                assert remote.request('Z0,%x,4' % SCRATCH) == 'E01' and remote.request('Z1,%x,4' % SCRATCH) == 'E01'
                assert remote.request('z0,%x,4' % SCRATCH) == 'OK'
                assert remote.request('s') == 'E01'
            else:
                loop = little(values[PC])  # the spin loop branches to itself
                assert remote.request('s') == 'T05thread:1;' and little(remote.request('p20')) == loop
            remote.send('c')
            until(lambda: client.request({'command': 'status'})['state'] == 'running')
            remote.interrupt()
            assert remote.reply() == 'T02thread:1;'
            remote.send('k')  # GDB does not wait for a reply
            remote.close()
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)


def execution(binary, backend, root):
    image = ROOT / 'build/guests/monitor_O0.elf'
    entry = elf_entry(image)
    prompt = suffix_symbol(image, '_Main_prompt')
    ram_check = suffix_symbol(image, '_ram_check')
    directory = root / f'{backend}-execution'
    process = launch(binary, directory, backend, image, '--start-paused')
    try:
        with Client(directory) as client:
            remote = Remote(directory / 'gdb.sock')
            sizes = common_queries(remote)
            assert remote.request('QStartNoAckMode') == 'OK'
            remote.acknowledge = False
            assert remote.request('?') == 'T05thread:1;'
            values = split_registers(remote.request('g'), sizes)
            assert little(values[PC]) == entry and little(values[CPSR]) == RESET_PSTATE, values[PC:CPSR + 1]
            assert little(remote.request('p%x' % PC)) == entry and little(remote.request('p%x' % CPSR)) == RESET_PSTATE
            assert remote.request('p%x' % (FIRST_SYSTEM + len(SYSTEM))) == 'E16'
            # The MMU is still off: data accesses are Device, yet RAM is readable.
            assert bytes.fromhex(remote.request('m%x,8' % entry)) == elf_bytes(image, entry, 8)
            # An 8-byte read starting 2 bytes before a page boundary returns
            # only those 2 bytes; the continuation returns the next page's.
            # Use the first boundary after the entry so both sides come from
            # the image's file-backed segment (elf_bytes fails if it shrinks).
            boundary = (entry // READ_PAGE_BYTES + 1) * READ_PAGE_BYTES
            assert bytes.fromhex(remote.request('m%x,8' % (boundary - 2))) == elf_bytes(image, boundary - 2, 2)
            assert bytes.fromhex(remote.request('m%x,6' % boundary)) == elf_bytes(image, boundary, 6)
            assert client.request({'command': 'status'})['state'] == 'paused'
            # Breakpoints this debugger inserts are its own.
            assert remote.request('Z0,%x,4' % prompt) == 'OK'
            assert client.request({'command': 'debug.status'})['breakpoints'] == [hex(prompt)]
            remote.send('c')
            assert remote.reply() == 'T05thread:1;'
            assert little(remote.request('p%x' % PC)) == prompt
            assert remote.request('z0,%x,4' % prompt) == 'OK'
            assert client.request({'command': 'debug.status'})['breakpoints'] == []
            assert remote.request('s') == 'T05thread:1;'
            assert little(remote.request('p%x' % PC)) == prompt + 4
            # A JSON-monitor breakpoint survives GDB's insert/remove of the same address.
            client.request({'command': 'debug.break.add', 'address': hex(ram_check)})
            assert remote.request('Z1,%x,4' % ram_check) == 'OK' and remote.request('z1,%x,4' % ram_check) == 'OK'
            assert client.request({'command': 'debug.status'})['breakpoints'] == [hex(ram_check)]
            client.request({'command': 'debug.break.remove', 'address': hex(ram_check)})
            # RAM writes, and Ctrl-C while the guest waits for serial input.
            scratch = RAM_BASE + RAM_BYTES - (1 << 20)  # well below the boot stack at the top of RAM
            assert remote.request('M%x,4:deadbeef' % scratch) == 'OK'
            assert remote.request('m%x,4' % scratch) == 'deadbeef'
            remote.send('c')
            client.request({'command': 'serial.wait', 'pattern_base64': encode_bytes(b'skopje>'), 'offset': 0, 'timeout_ms': 20000})
            remote.interrupt()
            assert remote.reply() == 'T02thread:1;'
            # Detach removes this debugger's breakpoints and resumes the VM.
            assert remote.request('Z0,%x,4' % ram_check) == 'OK'
            assert remote.request('D') == 'OK'
            remote.close()
            until(lambda: client.request({'command': 'status'})['state'] == 'running')
            until(lambda: client.request({'command': 'debug.status'})['breakpoints'] == [])
            # A later debugger attaches, pausing the VM again, and kill quits it.
            remote = Remote(directory / 'gdb.sock')
            assert remote.request('?') == 'T05thread:1;'
            assert client.request({'command': 'status'})['state'] == 'paused'
            remote.send('k')
            remote.close()
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)


def lldb_client(binary, root):
    lldb = shutil.which('lldb')
    if lldb is None:
        print('lldb not found; skipped the LLDB client check')
        return
    image = ROOT / 'build/guests/monitor_O0.elf'
    prompt = suffix_symbol(image, '_Main_prompt')
    directory = root / 'lldb'
    process = launch(binary, directory, 'interp', image, '--start-paused')
    try:
        result = subprocess.run([lldb, '--no-lldbinit', '--batch',
                                 '-o', f'target create {image}',
                                 '-o', f'process connect -p gdb-remote unix-connect://{directory / "gdb.sock"}',
                                 '-o', 'register read pc',
                                 '-o', f'breakpoint set -a {prompt:#x}',
                                 '-o', 'process continue',
                                 '-o', 'register read pc sctlr_el1',
                                 '-o', 'process kill'],
                                capture_output=True, text=True, timeout=60)
        pcs = [int(value, 16) for value in re.findall(r'\bpc = (0x[0-9a-f]+)', result.stdout)]
        assert pcs == [elf_entry(image), prompt], result.stdout + result.stderr
        assert re.search(r'sctlr_el1 = 0x[0-9a-f]+', result.stdout), result.stdout
        assert process.wait(timeout=30) == 0
    finally:
        stop(process)


def option_errors(binary):
    result = subprocess.run([str(binary.resolve()), '--gdb', '--image', str(ROOT / 'build/guests/spin.elf')],
                            capture_output=True, timeout=10)
    assert result.returncode != 0 and b'--gdb requires --monitor-dir' in result.stderr, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--backend', action='append', choices=('interp', 'jit', 'hvf'))
    args = parser.parse_args()
    backends = args.backend or ('interp', 'jit', 'hvf')
    option_errors(args.binary)
    with tempfile.TemporaryDirectory(prefix='gdb-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        for backend in backends:
            inspection(args.binary, backend, root)
            if backend != 'hvf':
                execution(args.binary, backend, root)
        lldb_client(args.binary, root)
    print('gdb stub checks passed')


if __name__ == '__main__':
    main()
