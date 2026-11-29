#!/usr/bin/env python3
"""Persistent suspend acceptance across fresh processes, including failed restores."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from diagnostic_capture import Capture
from monitor import Client, MonitorError, command_request
from test_linux import Guest, ROOT

MIB = 1024 * 1024
RAM_BASE = 0x40000000  # independent Arm virt fixture map
SCRATCH = RAM_BASE + 0x20000  # monitor.yugo's 256-word checksum buffer
MARKER_OFFSET = len(b'skopjemu-suspend-v1\n')
READY = 1
CONSUMED = 2


def connect(guest, directory):
    deadline = time.monotonic() + 15
    while not (directory / 'control.sock').exists():
        guest.pump(0.01)
        assert guest.process.poll() is None, bytes(guest.stderr)
        assert time.monotonic() < deadline, 'monitor did not start'
    client = Client(directory)
    while client.request({'command': 'status'})['state'] == 'starting':
        guest.pump(0.01)
        assert time.monotonic() < deadline, 'VM did not start'
    return client


def capture(client, prefix):
    assert client.request({'command': 'capture', 'path': str(prefix)})['completed']
    return Capture(prefix)


def saved_marker(prefix):
    return Path(str(prefix) + '.save').read_bytes()[MARKER_OFFSET]


def reject(binary, arguments, prefix, message):
    result = subprocess.run([str(binary), *arguments, '--resume', str(prefix)],
                            input=b'', capture_output=True, timeout=20)
    assert result.returncode != 0 and message in result.stderr, (result.returncode, result.stderr)
    assert not result.stdout, result.stdout  # no guest instruction before validation


def check_monitor(binary, root, backend, optimization):
    directory = root / f'{backend}-{optimization}'
    directory.mkdir()
    arguments = ['--backend', backend, '--image', str(ROOT / f'build/guests/monitor_O{optimization}.elf'),
                 '--ram-mib', '4']
    prefix = directory / 'saved'
    guest = Guest([str(binary), *arguments, '--monitor-dir', str(directory / 'source')])
    try:
        guest.expect(b'skopje> ')
        guest.send(b'ct')
        guest.expect(b'RAM checksum 0x43d64bc9eec23300')
        guest.expect(b'timer: 3 interrupts handled')
        with connect(guest, directory / 'source') as client:
            before = capture(client, directory / 'before')
            # Failure to create an output must leave a usable, paused source.
            try:
                client.request({'command': 'suspend', 'path': str(directory / 'missing' / 'save')})
                raise AssertionError('missing output parent accepted')
            except MonitorError:
                assert client.request({'command': 'status'})['state'] == 'paused'
            # Never replace an existing artifact, even if only one suffix exists.
            occupied = directory / 'occupied'
            Path(str(occupied) + '.save').write_bytes(b'keep this file')
            try:
                client.request({'command': 'suspend', 'path': str(occupied)})
                raise AssertionError('existing output accepted')
            except MonitorError:
                assert Path(str(occupied) + '.save').read_bytes() == b'keep this file'
                assert client.request({'command': 'status'})['state'] == 'paused'
            assert client.request({'command': 'suspend', 'path': str(prefix)})['completed']
        guest.finish()
        assert saved_marker(prefix) == READY
        for suffix in ('.save', '.ram'):
            assert stat.S_IMODE(Path(str(prefix) + suffix).stat().st_mode) == 0o600
        # Configuration mismatch neither runs the guest nor consumes the save.
        wrong = [*arguments]
        wrong[-1] = '8'
        reject(binary, wrong, prefix, b'configuration does not match')
        assert saved_marker(prefix) == READY
        for component in ('save', 'ram'):
            damaged = directory / f'bad-{component}'
            for suffix in ('.save', '.ram'):
                shutil.copyfile(Path(str(prefix) + suffix), Path(str(damaged) + suffix))
            path = Path(str(damaged) + '.' + component)
            with path.open('r+b') as stream:
                stream.seek(-1, 2)
                byte = stream.read(1)
                stream.seek(-1, 2)
                stream.write(bytes([byte[0] ^ 1]))
            reject(binary, arguments, damaged, b'checksum mismatch')
        # Exercise extent validation and nonblocking rejection of special files.
        damaged = directory / 'truncated'
        for suffix in ('.save', '.ram'):
            shutil.copyfile(Path(str(prefix) + suffix), Path(str(damaged) + suffix))
        with Path(str(damaged) + '.ram').open('r+b') as stream:
            stream.truncate(MIB)
        reject(binary, arguments, damaged, b'RAM length mismatch')
        fifo = directory / 'fifo'
        os.mkfifo(str(fifo) + '.save')
        Path(str(fifo) + '.ram').touch()
        reject(binary, arguments, fifo, b'regular file')
    finally:
        guest.close()
    restored = Guest([str(binary), *arguments, '--resume', str(prefix), '--monitor-dir', str(directory / 'restored')])
    try:
        with connect(restored, directory / 'restored') as client:
            after = capture(client, directory / 'after')
            assert after.read_ram(SCRATCH, 2048) == before.read_ram(SCRATCH, 2048)
            # Exact saved interrupt tally distinguishes continuation from a reboot.
            assert after.read_ram(RAM_BASE + 0x10000, 8) == (3).to_bytes(8, 'little')
            assert client.request({'command': 'resume'})['completed']
        restored.send(b'i')
        restored.expect(b'IRQs 0x0000000000000003')
        assert b'Skopjemu monitor (Yugolang)' not in restored.stdout
        restored.send(b't')
        restored.expect(b'timer: 3 interrupts handled')
        restored.send(b'i')
        restored.expect(b'IRQs 0x0000000000000006')
        restored.send(b'q')
        restored.finish()
        assert not restored.stderr, restored.stderr
    finally:
        restored.close()
    assert saved_marker(prefix) == CONSUMED
    reject(binary, arguments, prefix, b'already consumed')
    print(f'{backend} guest O{optimization}: RAM, UART, timer/GIC, failed save, corruption, mismatch, one-use resume PASS', flush=True)


def check_smp(binary, root):
    directory = root / 'smp'
    directory.mkdir()
    arguments = ['--backend', 'hvf', '--image', str(ROOT / 'build/guests/hvf_local4.elf'),
                 '--ram-mib', '4', '--machine', 'virt-aarch64-v2', '--cpus', '4', '--pmu', 'cycles']
    prefix = directory / 'saved'
    guest = Guest([str(binary), *arguments, '--monitor-dir', str(directory / 'source')])
    try:
        guest.expect(b'L4\n', timeout=20)
        with connect(guest, directory / 'source') as client:
            before = capture(client, directory / 'before')
            assert client.request({'command': 'suspend', 'path': str(prefix)})['completed']
        guest.finish()
    finally:
        guest.close()
    restored = Guest([str(binary), *arguments, '--resume', str(prefix), '--monitor-dir', str(directory / 'restored')])
    try:
        with connect(restored, directory / 'restored') as client:
            after = capture(client, directory / 'after')
            assert hashlib.sha256(after.ram_path.read_bytes()).digest() == hashlib.sha256(before.ram_path.read_bytes()).digest()
            for cpu in range(4):
                assert after.get('hvf.scheduler', cpu, 'online') == 1
                assert after.get('aarch64.cpu', cpu, 'X', 19) == cpu
                assert after.get('aarch64.cpu', cpu, 'X', 22) == 5
                for register in (25, 26, 27):
                    assert after.get('aarch64.cpu', cpu, 'X', register) == 1
            assert client.request({'command': 'resume'})['completed']
            time.sleep(0.05)
            assert client.request({'command': 'suspend', 'path': str(directory / 'again')})['completed']
        restored.finish()
        assert not restored.stdout and not restored.stderr, (restored.stdout, restored.stderr)
    finally:
        restored.close()
    print('HVF four CPUs: saved owner state, all IRQ banks, PMU, RAM and repeated suspension PASS', flush=True)


def check_disk(binary, root):
    directory = root / 'disk'
    directory.mkdir()
    disk = directory / 'raw'
    disk.write_bytes(bytes(MIB))
    arguments = ['--backend', 'hvf', '--image', str(ROOT / 'build/guests/spin.elf'), '--ram-mib', '1',
                 '--machine', 'virt-aarch64-v2', '--disk', str(disk), '--disk-interface', 'nvme', '--disk-writable']
    prefix = directory / 'saved'
    guest = Guest([str(binary), *arguments, '--monitor-dir', str(directory / 'source')])
    try:
        with connect(guest, directory / 'source') as client:
            assert client.request({'command': 'suspend', 'path': str(prefix)})['completed']
        guest.finish()
    finally:
        guest.close()
    with disk.open('r+b') as stream:
        stream.write(b'changed')
    reject(binary, arguments, prefix, b'configuration does not match')
    assert saved_marker(prefix) == READY
    print('NVMe: intervening disk modification rejects restore before guest entry PASS', flush=True)


def check_cancel(binary, root):
    directory = root / 'cancel'
    directory.mkdir()
    prefix = directory / 'partial'
    # Enough RAM to observe the chunked copy boundary before commit. The guest
    # spins without touching devices; another client cancels by resuming it.
    guest = Guest([str(binary), '--backend', 'hvf', '--image',
                   str(ROOT / 'build/guests/spin.elf'), '--ram-mib', '512',
                   '--monitor-dir', str(directory / 'control')])
    try:
        with connect(guest, directory / 'control') as saving, \
                Client(directory / 'control') as control, ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(saving.request, {'command': 'suspend', 'path': str(prefix)})
            deadline = time.monotonic() + 10
            while not Path(str(prefix) + '.ram').exists():
                assert not pending.done(), 'suspend finished before cancellation boundary'
                assert time.monotonic() < deadline, 'suspend did not start copying RAM'
                time.sleep(0.001)
            assert control.request({'command': 'resume'})['completed']
            try:
                pending.result(timeout=10)
                raise AssertionError('cancelled save committed')
            except MonitorError as error:
                assert 'cancelled' in str(error), error
            assert control.request({'command': 'status'})['state'] == 'running'
            header = Path(str(prefix) + '.save').read_bytes()
            assert len(header) <= MARKER_OFFSET or header[MARKER_OFFSET] != READY
            control.request({'command': 'quit'})
        guest.finish()
    finally:
        guest.close()
    print('Cancellation during RAM copy: source resumes and partial image is unusable PASS', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve()
    assert command_request('suspend "example"')['command'] == 'suspend'
    with tempfile.TemporaryDirectory(prefix='suspend-', dir=ROOT / 'build') as tmp:
        root = Path(tmp)
        for backend in ('interp', 'jit', 'hvf'):
            for optimization in (0, 2):
                check_monitor(binary, root, backend, optimization)
        check_smp(binary, root)
        check_disk(binary, root)
        check_cancel(binary, root)


if __name__ == '__main__':
    main()
