#!/usr/bin/env python3
"""Boot disposable real UEFI through the supported launcher, never a user disk."""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import termios
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT
from monitor import Client, MonitorError

SHELL = b'Shell>'
BOOT_SECONDS = 60  # acceptance budget only; the production launcher has no boot timeout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--manager', type=Path, help='exercise skopjemu-mgnt with the same fixture')
    parser.add_argument('--firmware', type=Path, required=True)
    parser.add_argument('--variables-template', type=Path, required=True)
    parser.add_argument('--swtpm', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='vl-', dir=ROOT / 'build') as directory:
        fixture = Path(directory)
        variables = fixture / 'vars.fd'
        shutil.copyfile(args.variables_template, variables)
        disk = fixture / 'disk.raw'
        # A blank, sector-aligned 1-MiB NVMe namespace. Shell-only acceptance
        # never writes it; this exercises the real image-lock handoff.
        disk.write_bytes(bytes(1024 * 1024))
        disk_digest = hashlib.sha256(disk.read_bytes()).digest()
        (fixture / 'tpm').mkdir()
        profile = {
            'version': 1, 'name': 'Disposable UEFI launcher acceptance',
            'binary': str(args.binary.resolve()), 'machine': 'virt-aarch64-v2',
            'cpu': {'count': 1, 'pmu': 'none'}, 'memory_mib': 512,
            'firmware': {'code': str(args.firmware.resolve()), 'variables': 'vars.fd'},
            'disk': {'path': 'disk.raw', 'interface': 'nvme', 'mode': 'persistent'},
            'display': {'backend': 'headless', 'adapter': 'ramfb', 'pointer': 'absolute'},
            'usb': True, 'network': {'mode': 'none'},
            'tpm': {'backend': 'swtpm', 'binary': str(args.swtpm.resolve()), 'state': 'tpm'} if args.swtpm else None,
            'runtime': {'directory': 'runs', 'screenshot': True},
            'monitor': 'control',
        }
        path = fixture / 'vm.json'
        path.write_text(json.dumps(profile))
        launcher = [str(args.manager.resolve())] if args.manager else [sys.executable, str(ROOT / 'scripts/vm/vm.py')]
        guest = Guest([*launcher, 'run', str(path)], tty=True)
        try:
            guest.expect(SHELL, timeout=BOOT_SECONDS)
            for image in (disk, variables):
                with image.open('rb') as probe:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        raise AssertionError(f'emulator did not retain its image lock: {image}')
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True)
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True)
            start = len(guest.stdout)
            guest.send(b'echo LAUNCHER_SERIAL_OK\r')
            guest.expect(SHELL, start=start)
            assert b'LAUNCHER_SERIAL_OK' in guest.stdout[start:]
            with Client(fixture / 'control') as client:
                # Firmware shell has no OS button driver. Delivery must remain
                # pending, duplicate presses must fail, and reset must clear it.
                assert client.request({'command': 'powerdown'})['completed']
                status = client.request({'command': 'status'})
                assert status['powerdown']['phase'] == 'delivered' and status['state'] == 'running'
                try:
                    client.request({'command': 'powerdown'})
                except MonitorError:
                    pass
                else:
                    raise AssertionError('duplicate unconsumed power-button press accepted')
                start = len(guest.stdout)
                client.request({'command': 'reset'})
                guest.expect(SHELL, start=start, timeout=BOOT_SECONDS)
                status = client.request({'command': 'status'})
                assert status['powerdown']['phase'] == 'cancelled'
                assert status['powerdown']['generation'] == 1
                assert client.request({'command': 'powerdown'})['completed']
                # A guest's explicit PSCI off is reported separately from a
                # delivered button, even when the guest never handled it.
                guest.send(b'reset -s\r')
                deadline = time.monotonic() + 10
                while True:
                    event = client.receive(deadline)
                    data = event.get('data', {})
                    if data.get('state') == 'stopped':
                        assert data['powerdown']['phase'] == 'shutdown', event
                        break
                guest.finish()
            after = termios.tcgetattr(guest.slave)
            after[3] &= ~termios.PENDIN
            guest.before[3] &= ~termios.PENDIN
            assert after == guest.before, 'launcher did not restore terminal settings'
            run, = (fixture / 'runs').glob('run-*')
            result = json.loads((run / 'result.json').read_text())
            assert result['guest_exit_code'] == 0 and result['error'] is None, result
            assert not result['forced_vm_stop'] and not result['forced_tpm_stop'], result
            assert (run / 'final.ppm').stat().st_size > 0
            assert not (fixture / 'tpm/data').exists() and not (fixture / 'tpm/ctrl').exists()
            assert json.loads(path.read_text()) == profile, 'launch rewrote its saved profile'
            assert hashlib.sha256(disk.read_bytes()).digest() == disk_digest
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-vm-launcher-uefi.log').write_bytes(
                guest.stdout + guest.stderr)
            guest.close()
    print('Launcher: real UEFI, TTY controls, ignored/duplicate power button, reset cancellation, guest poweroff event, TPM cleanup and final capture')


if __name__ == '__main__':
    main()
