#!/usr/bin/env python3
"""Run Debian's installer against a private build_debian_install.py VM.

This explicitly requested operation downloads Debian packages and overwrites the
VM's system.raw. It is intentionally separate from CTest. Subsequent acceptance
uses test_distribution.py to boot only the installed disk, without this initrd.
"""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest
from test_tpm_backend import Sidecar

INSTALL_TIMEOUT_MS = 30 * 60 * 1000  # package downloads and installation: 30 minutes
LOG_INTERVAL_SECONDS = 2
# PL011's guest physical address belongs to the AArch64 virt board. The installer
# uses ACPI for device discovery; earlycon only supplies pre-driver diagnostics.
INSTALL_APPEND = ('console=ttyAMA0,115200 earlycon=pl011,0x09000000 acpi=force '
                  'auto=true priority=critical preseed/file=/preseed.cfg DEBIAN_FRONTEND=text')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'vm'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--swtpm', type=Path)
    args = parser.parse_args()
    work = args.vm.resolve()
    manifest = json.loads((work / 'manifest.json').read_text())
    assert manifest['purpose'] == 'disposable Debian installation and key-only SSH acceptance'
    kernel = Path(manifest['inputs']['kernel']['path'])
    assert hashlib.sha256(kernel.read_bytes()).hexdigest() == manifest['inputs']['kernel']['sha256']
    assert hashlib.sha256((work / 'installer.cpio').read_bytes()).hexdigest() == manifest['installer_sha256']
    inputs = {name: {'path': str(getattr(args, name).resolve()),
                     'sha256': hashlib.sha256(getattr(args, name).read_bytes()).hexdigest()}
              for name in ('binary', 'firmware')}
    if (work / 'installed.json').exists():
        parser.error('this VM was already installed; choose a fresh prepared directory')
    # Prevent two copies of this driver from writing the same private disk.
    lock = (work / 'vm.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
               '--ram-mib', '4096', '--cpus', '4',
               '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(work / 'vars.fd'),
               '--kernel', str(kernel), '--initrd', str(work / 'installer.cpio'),
               '--append', INSTALL_APPEND, '--disk', str(work / 'system.raw'), '--disk-writable',
               '--net', 'user', '--rng', 'host', '--usb', '--timeout-ms', str(INSTALL_TIMEOUT_MS)]
    engine = guest = None
    try:
        if args.swtpm:
            (work / 'tpm').mkdir(mode=0o700, exist_ok=True)
            engine = Sidecar(args.swtpm, work / 'tpm')
            command += ['--tpm-swtpm', str(engine.data), '--tpm-control', str(engine.control)]
        (work / 'install-command.json').write_text(json.dumps(command, indent=2) + '\n')
        guest = Guest(command, tty=True)
        last_log = 0
        while guest.process.poll() is None or guest.streams:
            guest.pump()
            now = time.monotonic()
            if now - last_log >= LOG_INTERVAL_SECONDS:
                (work / 'install.log').write_bytes(guest.stdout)
                (work / 'install.err').write_bytes(guest.stderr)
                last_log = now
        guest.finish()
        assert b'reboot: Power down' in guest.stdout, 'installer did not power off; inspect install.log'
        (work / 'installed.json').write_text(json.dumps({
            'installer_sha256': manifest['installer_sha256'],
            'inputs': inputs,
            'result': 'installer powered off; disk-only acceptance still required',
        }, indent=2) + '\n')
        print('Installer powered off. Run test_distribution.py for disk-only boot and persistence checks.')
    finally:
        if guest:
            (work / 'install.log').write_bytes(guest.stdout)
            (work / 'install.err').write_bytes(guest.stderr)
            guest.close()
        if engine:
            engine.close()
        lock.close()


if __name__ == '__main__':
    main()
