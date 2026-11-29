#!/usr/bin/env python3
"""Independent stopped-state, owner-thread and capture lifecycle acceptance."""
import argparse
import hashlib
from pathlib import Path
import stat
import struct
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from diagnostic_capture import Capture, CAPTURE_STATE, QUERY_STATE, capture, wait_paused
from test_input import InputGuest, PAUSE, RESET, STOP
from test_linux import ROOT

RAM_BASE = 0x40000000  # independent Arm virt RAM fixture layout
PAGING_L0 = RAM_BASE + 0x10000  # paging_spin's level0 table in scratch RAM
PAGING_L1 = RAM_BASE + 0x11000  # its next 4-KiB page contains the level1 table
TABLE_DESCRIPTOR = 3  # AArch64 stage1 descriptor Valid[0] and Table[1]
SCTLR_M = 1 << 0  # SCTLR_EL1.M enables stage1 address translation
MIB = 1024 * 1024
CONTROL_SECONDS = 5


def guest_command(binary, image, prefix, backend, cpus=1, ram_mib=4):
    command = [str(binary), '--backend', backend, '--image', str(ROOT / 'build/guests' / image),
               '--display', 'headless', '--diagnostic-prefix', str(prefix),
               '--ram-mib', str(ram_mib), '--timeout-ms', '60000']
    if cpus > 1:
        command += ['--machine', 'virt-aarch64-v2', '--cpus', str(cpus), '--pmu', 'cycles']
    return command


def resume(guest):
    guest.operation(PAUSE, 0)
    start = len(guest.stderr)
    guest.operation(QUERY_STATE)
    deadline = time.monotonic() + CONTROL_SECONDS
    while b'STATE_RUNNING' not in guest.stderr[start:]:
        assert time.monotonic() < deadline, guest.stderr
        guest.pump(timeout=0.02)
        guest.operation(QUERY_STATE)


def check(binary, directory, backend, cpus):
    prefix = directory / f'{backend}-{cpus}'
    image = f'hvf_local{cpus}.elf' if cpus > 1 else 'paging_spin.elf'
    marker = f'L{cpus}\n'.encode() if cpus > 1 else b'P'
    guest = InputGuest(guest_command(binary, image, prefix, backend, cpus))
    try:
        guest.expect(marker, timeout=15)
        state = capture(guest, prefix)
        assert state.instances('aarch64.cpu') == list(range(cpus))
        assert state.instances('gic.cpu') == list(range(cpus))
        assert state.get('session', 0, 'cpu_count') == cpus
        assert state.regions == [dict(gpa=RAM_BASE, size=4 * MIB, offset=0)]
        if backend == 'hvf':
            assert state.get('hvf.gate', 0, 'native_run_cpu_mask') == 0
            assert state.get('hvf.gate', 0, 'batch') == 0
        if cpus > 1:
            assert state.get('hvf.pool', 0, 'independent') == 1
            assert state.get('hvf.pool', 0, 'quiescence_requests') >= 1
            assert state.instances('hvf.requests') == list(range(cpus))
            request_kinds = ('memory', 'system', 'timer', 'idle', 'firmware', 'fault', 'checkpoint')
            for cpu in range(cpus):
                requests = state.get('hvf.requests', cpu, 'requests')
                assert requests > 0
                assert sum(state.get('hvf.requests', cpu, kind) for kind in request_kinds) == requests
                assert state.get('hvf.requests', cpu, 'longest_queue_nanoseconds') <= state.get('hvf.requests', cpu, 'queue_nanoseconds')
                assert state.get('hvf.requests', cpu, 'batched_completions') <= requests
            # These session-driven GIC/PSCI/UART operations must use the queued
            # protocol dispatch, not accidentally fall back to synchronous completion.
            assert sum(state.get('hvf.requests', cpu, 'batched_completions') for cpu in range(cpus)) > 0
            # The independent assembly fixture preserves Aff0 in X19, phase5
            # in X22, and one completed IRQ of each kind in X25..X27.
            for cpu in range(cpus):
                assert state.get('aarch64.cpu', cpu, 'X', 19) == cpu
                assert state.get('aarch64.cpu', cpu, 'X', 22) == 5
                for register in (25, 26, 27):
                    assert state.get('aarch64.cpu', cpu, 'X', register) == 1
                assert state.get('hvf.scheduler', cpu, 'online') == 1
                assert state.get('gic.cpu', cpu, 'active') == 0
        else:
            # paging_spin independently installs this L0 entry and enables M.
            assert state.get('aarch64.cpu', 0, 'TTBR0_EL1') == PAGING_L0
            assert state.get('aarch64.cpu', 0, 'SCTLR_EL1') & SCTLR_M
            assert struct.unpack('<Q', state.read_ram(PAGING_L0, 8))[0] == (PAGING_L1 | TABLE_DESCRIPTOR)
        # Text is immutable and the final region is untouched demand-zero RAM.
        binary_bytes = (ROOT / 'build/guests' / image.replace('.elf', '.bin')).read_bytes()
        # virt.ld starts the guest image at RAM+0x80000, independent of writer.
        assert state.read_ram(RAM_BASE + 0x80000, 128) == binary_bytes[:128]
        assert state.read_ram(RAM_BASE + 3 * MIB, MIB) == bytes(MIB)
        for path in (state.state_path, state.ram_path):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        prior = {path: hashlib.sha256(path.read_bytes()).digest() for path in (state.state_path, state.ram_path)}
        start = len(guest.stderr)
        guest.operation(CAPTURE_STATE)
        guest.expect(b'STATE_CAPTURE_FAILED', diagnostic=True, start=start, timeout=10)
        assert all(hashlib.sha256(path.read_bytes()).digest() == checksum for path, checksum in prior.items())
        wait_paused(guest)
        resume(guest)
        start = len(guest.stdout)
        guest.operation(RESET)
        guest.expect(marker, start=start, timeout=15)
        guest.operation(STOP)
        guest.finish()
        # A partial write must never be accepted as a successful capture.
        truncated = directory / 'truncated'
        Path(str(truncated) + '.state').write_text(state.state_path.read_text().removesuffix('complete\n'))
        try:
            Capture(truncated)
        except ValueError:
            pass
        else:
            raise AssertionError('reader accepted an incomplete capture')
    finally:
        guest.close()


def cancellation(binary, directory):
    # Supply resume in the same input poll as the request. Usually this cancels
    # before the first copy. If the host deschedules the frontend long enough,
    # completion may legitimately win; it must then be a complete valid artifact.
    prefix = directory / 'cancelled'
    guest = InputGuest(guest_command(binary, 'paging_spin.elf', prefix, 'hvf', ram_mib=1024))
    try:
        guest.expect(b'P')
        start = len(guest.stderr)
        # One pipe write ensures both controls are available at the same poll.
        records = struct.pack('<8I', CAPTURE_STATE, 0, 0, 0, PAUSE, 0, 0, 0)
        guest.process.stdin.write(records)
        guest.process.stdin.flush()
        deadline = time.monotonic() + CONTROL_SECONDS
        while not any(marker in guest.stderr[start:] for marker in (b'STATE_CAPTURE_FAILED', b'STATE_CAPTURED')):
            assert time.monotonic() < deadline, 'capture cancellation exceeded the control bound'
            guest.pump(timeout=0.02)
        resume(guest)
        state_path = Path(str(prefix) + '.state')
        if b'STATE_CAPTURED' in guest.stderr[start:]:
            Capture(prefix)
        elif state_path.exists():
            assert not state_path.read_bytes().endswith(b'complete\n')
        guest.operation(STOP)
        guest.finish()
    finally:
        guest.close()


def rejected_output(binary, directory):
    for prefix in (directory / 'missing-parent' / 'state', directory / 'existing-ram'):
        existing = Path(str(prefix) + '.ram')
        if prefix.parent == directory:
            existing.write_bytes(b'KEEP EXISTING EVIDENCE')
        guest = InputGuest(guest_command(binary, 'paging_spin.elf', prefix, 'hvf'))
        try:
            guest.expect(b'P')
            guest.operation(CAPTURE_STATE)
            guest.expect(b'STATE_CAPTURE_FAILED', diagnostic=True, timeout=10)
            wait_paused(guest)
            resume(guest)
            guest.operation(STOP)
            guest.finish()
            if existing.exists():
                assert existing.read_bytes() == b'KEEP EXISTING EVIDENCE'
            state = Path(str(prefix) + '.state')
            if state.exists():
                assert not state.read_bytes().endswith(b'complete\n')
        finally:
            guest.close()


def reader_regions(directory):
    # Independent two-region artifact: GPA0 and a range above4GiB, separated by
    # a physical hole but adjacent in the file. The reader must preserve that map.
    prefix = directory / 'regions'
    rows = ['skopjemu-state-v1']
    for index, gpa in enumerate((0, 8 * 1024**3)):
        for name, value in (('gpa', gpa), ('bytes', 16), ('file_offset', index * 16)):
            rows.append(f'memory.region\t{index:016x}\t{name}\t{0:016x}\t{value:016x}')
    state_path = Path(str(prefix) + '.state')
    ram_path = Path(str(prefix) + '.ram')
    state_path.write_text('\n'.join([*rows, 'complete', '']))
    ram_path.write_bytes(bytes(range(32)))
    state = Capture(prefix)
    assert state.read_ram(0, 16) == bytes(range(16))
    assert state.read_ram(8 * 1024**3, 16) == bytes(range(16, 32))
    for address, size in ((15, 2), (16, 1), (-1, 1)):
        try:
            state.read_ram(address, size)
        except ValueError:
            pass
        else:
            raise AssertionError('reader crossed a physical hole')
    ram_path.write_bytes(bytes(31))
    try:
        Capture(prefix)
    except ValueError:
        pass
    else:
        raise AssertionError('reader accepted truncated RAM')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='diagnostic-acceptance-', dir=ROOT / 'build') as temporary:
        directory = Path(temporary)
        for backend, cpus in (('interp', 1), ('hvf', 1), ('hvf', 4)):
            check(args.binary.resolve(), directory, backend, cpus)
        cancellation(args.binary.resolve(), directory)
        rejected_output(args.binary.resolve(), directory)
        reader_regions(directory)
    print('diagnostic capture: CPU owners, paging/RAM, pause/resume/reset, cancellation, no-overwrite PASS')


if __name__ == '__main__':
    main()
