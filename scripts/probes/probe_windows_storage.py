#!/usr/bin/env python3
"""Capture Windows inbox NVMe/TPM/Secure Boot and private NTFS write evidence.

Creates its own sparse disk. It never formats a supplied disk. Console captures
require review; reaching Setup and recording screenshots are not install success.
"""
import argparse
import json
from pathlib import Path
import shutil
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from probe_windows_setup import Probe, digest, MEDIA_SHA256, DISK_BYTES, BOOT_SECONDS
from test_input import InputGuest, KEY, ENTER, LEFT_SHIFT, STOP
from test_tpm_backend import Sidecar


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'media', 'swtpm', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--boot-seconds', type=int, default=BOOT_SECONDS,
                        help='bounded time to reach Setup after the optical boot prompt')
    args = parser.parse_args()
    if not 30 <= args.boot_seconds <= 360:
        parser.error('--boot-seconds must be between 30 and 360')
    inputs = {name: {'path': str(getattr(args, name).resolve()), 'sha256': digest(getattr(args, name))}
              for name in ('binary', 'firmware', 'variables_template', 'media')}
    if inputs['media']['sha256'] != MEDIA_SHA256:
        parser.error('navigation is pinned to the documented English Arm64 media')
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    shutil.copyfile(args.variables_template, output / 'vars.fd')
    disk = output / 'scratch.raw'
    with disk.open('xb') as stream:
        stream.truncate(DISK_BYTES)
    state = output / 'tpm'
    state.mkdir(mode=0o700)
    sidecar = Sidecar(args.swtpm.resolve(), state)
    try:
        command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--pmu', 'cycles',
                   '--cpus', '4', '--ram-mib', '4096', '--display', 'headless', '--gpu', 'ramfb',
                   '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(output / 'vars.fd'),
                   '--cdrom', str(args.media.resolve()), '--disk', str(disk), '--disk-interface', 'nvme', '--disk-writable',
                   '--screenshot', str(output / 'current.ppm'), '--timeout-ms', '600000',
                   '--tpm-swtpm', str(sidecar.data), '--tpm-control', str(sidecar.control)]
        (output / 'launch.json').write_text(json.dumps(dict(inputs=inputs, command=command, boot_seconds=args.boot_seconds), indent=2) + '\n')
        guest = InputGuest(command)
        probe = Probe(guest, output)
        try:
            guest.expect(b'BdsDxe: starting Boot', timeout=30)
            for _ in range(25):
                guest.send(b' ')
                probe.wait(1)
            assert b'Shell>' not in guest.stdout, 'firmware selected its shell; inspect boot order before retrying'
            probe.page('language', 'language', args.boot_seconds)
            guest.operation(KEY, LEFT_SHIFT, 1)
            guest.press(14)  # Shift-F10: supported WinPE diagnostics console
            guest.operation(KEY, LEFT_SHIFT, 0)
            probe.wait(3)
            probe.command(r'reg query hklm\system\currentcontrolset\control\secureboot\state /v uefisecurebootenabled', 'secure-boot')
            probe.command('pnputil /enum-devices /class scsiadapter /drivers', 'storage-driver')
            probe.command('pnputil /enum-devices /class scsiadapter', 'storage-devices')
            probe.command('pnputil /enum-devices /class securitydevices /drivers', 'tpm-driver')
            probe.command('diskpart', 'diskpart')
            probe.command('list disk', 'disks')
            probe.command('select disk 0', 'select-disk')
            probe.command('detail disk', 'disk-details')
            probe.command('convert gpt', 'gpt')
            probe.command('create partition primary size=128', 'partition')
            probe.command('format fs=ntfs quick', 'format')
            probe.wait(5)
            probe.command('assign letter=n', 'assign')
            probe.command('exit', 'diskpart-exit')
            probe.command(r'echo skopjemunvme>n:\probe.txt', 'write')
            probe.command(r'type n:\probe.txt', 'readback')
            probe.command('diskpart', 'diskpart-flush')
            probe.command('select disk 0', 'select-flush')
            # Taking the private test disk offline forces filesystem dismount;
            # later host reads can inspect durable bytes, not just WinPE cache.
            probe.command('offline disk', 'offline')
            probe.command('online disk', 'online')
            probe.command('exit', 'diskpart-end')
            probe.command(r'type n:\probe.txt', 'remount-readback')
            guest.operation(STOP)
            guest.finish()
            assert abs((time.time() - probe.wall_started) - (time.monotonic() - probe.started)) < 3
            assert b'INPUT_OVERFLOW' not in guest.stderr and b'INPUT_INACTIVE' not in guest.stderr
            # The disk was just created and its test volume is only128MiB.
            # Check persisted host bytes after shutdown, independently of the
            # console's file cache. Screenshots still establish filesystem/driver
            # results; finding a marker alone is not an installation assertion.
            marker = b'skopjemunvme\r\n'
            marker_offset = None
            chunk_bytes = 1024 * 1024
            with disk.open('rb') as stream:
                for chunk in range(256):
                    payload = stream.read(chunk_bytes)
                    found = payload.find(marker)
                    if found >= 0:
                        marker_offset = chunk * chunk_bytes + found
                        break
            assert marker_offset is not None, 'Windows marker was not persisted in the scratch disk'
            probe.record('host_persisted_marker', offset=marker_offset, marker_hex=marker.hex())
            print('Windows storage probe completed; review captures for driver, Secure Boot, formatting and durable readback results')
        finally:
            guest.close()
            (output / 'serial.log').write_bytes(guest.stdout)
            (output / 'diagnostics.log').write_bytes(guest.stderr)
            (output / 'result.json').write_text(json.dumps(dict(exit_code=guest.process.returncode,
                events=probe.events, awake_seconds=time.monotonic() - probe.started), indent=2) + '\n')
    finally:
        sidecar.close()


if __name__ == '__main__':
    main()
