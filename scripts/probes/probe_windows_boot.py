#!/usr/bin/env python3
"""Repeat pinned Windows boot, capturing stopped CPU/device/RAM state on failure.

Each attempt has private variables, TPM state and a blank sparse NVMe disk.
No debugger is attached. A captured timeout is evidence, never a passing boot.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from diagnostic_capture import capture
from probe_windows_setup import Probe, digest, MEDIA_SHA256, DISK_BYTES, BOOT_SECONDS
from test_input import InputGuest, STOP
from test_tpm_backend import Sidecar

FIRMWARE_SECONDS = 90  # separately reported; shared-host scheduling allowance
OPTICAL_KEY_SECONDS = 25  # covers the media's "press any key" window
LIFETIME_MS = 600000  # includes firmware, page budget and failure capture
HOST_SLEEP_TOLERANCE_SECONDS = 3


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


class BootProbe(Probe):
    def record(self, action, **fields):
        super().record(action, host_load_average=list(os.getloadavg()), **fields)
        save_json(self.output / 'events.json', self.events)


def attempt(args, output):
    output.mkdir(mode=0o700)
    shutil.copyfile(args.variables_template, output / 'vars.fd')
    disk = output / 'scratch.raw'
    with disk.open('xb') as stream:
        stream.truncate(DISK_BYTES)
    state = output / 'tpm'
    state.mkdir(mode=0o700)
    prefix = output / 'stopped'
    result = dict(outcome='not_started', capture=None)
    sidecar = None
    guest = None
    probe = None
    try:
        sidecar = Sidecar(args.swtpm, state)
        command = [str(args.binary), '--machine', 'virt-aarch64-v2', '--cpus', '4',
                   '--ram-mib', '4096', '--pmu', 'cycles', '--display', 'headless', '--gpu', 'ramfb',
                   '--firmware', str(args.firmware), '--uefi-vars', str(output / 'vars.fd'),
                   '--cdrom', str(args.media), '--disk', str(disk), '--disk-interface', 'nvme', '--disk-writable',
                   '--tpm-swtpm', str(sidecar.data), '--tpm-control', str(sidecar.control),
                   '--screenshot', str(output / 'current.ppm'), '--diagnostic-prefix', str(prefix),
                   '--timeout-ms', str(LIFETIME_MS)]
        save_json(output / 'launch.json', dict(command=command, firmware_seconds=args.firmware_seconds,
                                             page_seconds=args.boot_seconds, optical_key_seconds=OPTICAL_KEY_SECONDS))
        guest = InputGuest(command)
        probe = BootProbe(guest, output)
        stage = 'firmware'
        try:
            probe.record('launch', pid=guest.process.pid)
            guest.expect(b'BdsDxe: starting Boot', timeout=args.firmware_seconds)
            probe.record('optical_start')
            stage = 'optical_keys'
            for _ in range(OPTICAL_KEY_SECONDS):
                guest.send(b' ')
                probe.wait(1)
            stage = 'language_page'
            probe.record('page_wait_start', budget_seconds=args.boot_seconds)
            probe.page('language', 'language', args.boot_seconds)
            result['outcome'] = 'pass'
            probe.record('boot_passed')
        except AssertionError as error:
            result.update(outcome='boot_failure', stage=stage, error=str(error))
            probe.record('boot_failure', stage=stage)
        result['boot_awake_seconds'] = time.monotonic() - probe.started
        result['boot_wall_seconds'] = time.time() - probe.wall_started
        result['host_sleep_detected'] = abs(result['boot_wall_seconds'] - result['boot_awake_seconds']) > HOST_SLEEP_TOLERANCE_SECONDS
        if result['host_sleep_detected']:
            result['outcome'] = 'host_sleep_interrupted'
        if result['outcome'] != 'pass' or args.capture_on_success:
            try:
                # Acceptance is asynchronous. The capture command itself pauses
                # the worker; completion additionally verifies worker-paused state.
                # No resume command is sent after a failed boot.
                probe.record('capture_requested')
                captured = capture(guest, prefix)
                result['capture'] = captured.summary()
                probe.record('capture_complete')
                result['capture_files'] = {
                    path.name: dict(sha256=digest(path), logical_bytes=path.stat().st_size,
                                    allocated_bytes=path.stat().st_blocks * 512)
                    for path in (captured.state_path, captured.ram_path)
                }  # POSIX st_blocks counts 512-byte blocks, independent of filesystem block size.
                # Keep the last published frame; this never accesses live RAM.
                if not (output / 'current.ppm').exists():
                    probe.capture('stopped-display')
            except (AssertionError, OSError, ValueError, KeyError) as error:
                result['capture_error'] = str(error)
                probe.record('capture_failed', error=str(error))
                if result['outcome'] == 'pass':
                    result['outcome'] = 'capture_failure_after_boot_pass'
        if guest.process.poll() is None:
            # A screenshot request can time out after creating current.ppm.
            # Preserve that evidence and leave the final-capture path unused.
            current = output / 'current.ppm'
            if current.exists():
                current.rename(output / 'pending-display.ppm')
            guest.operation(STOP)
            guest.finish()
        result['exit_code'] = guest.process.returncode
        if result['exit_code'] != 0 and result['outcome'] == 'pass':
            result['outcome'] = 'process_failure_after_boot_pass'
    except Exception as error:
        # A teardown problem must not erase the original failed-boot outcome.
        if result['outcome'] in ('not_started', 'pass'):
            result['outcome'] = 'harness_failure'
        result['harness_error'] = repr(error)
    finally:
        if guest is not None:
            guest.close()
            (output / 'serial.log').write_bytes(guest.stdout)
            (output / 'diagnostics.log').write_bytes(guest.stderr)
            result['exit_code'] = guest.process.returncode
        if sidecar is not None:
            sidecar.close()
        if probe is not None:
            result['events'] = probe.events
            result['total_awake_seconds'] = time.monotonic() - probe.started
        save_json(output / 'result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = ('binary', 'firmware', 'variables-template', 'media', 'swtpm')
    for name in (*inputs, 'output'):
        parser.add_argument('--' + name, type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument('--attempts', type=int, default=3)
    parser.add_argument('--boot-seconds', type=int, default=BOOT_SECONDS)
    parser.add_argument('--firmware-seconds', type=int, default=FIRMWARE_SECONDS)
    parser.add_argument('--capture-on-success', action='store_true', help='also validate capture on a successful Setup boot')
    args = parser.parse_args()
    if not 1 <= args.attempts <= 10 or not 30 <= args.boot_seconds <= 360 or not 10 <= args.firmware_seconds <= 90:
        parser.error('attempts must be 1..10, page budget 30..360 seconds, firmware budget 10..90 seconds')
    identities = {name: dict(path=str(getattr(args, name.replace('-', '_'))),
                             sha256=digest(getattr(args, name.replace('-', '_')))) for name in inputs}
    if identities['media']['sha256'] != MEDIA_SHA256:
        parser.error('page pixels are pinned to the documented English Arm64 media')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    save_json(args.output / 'inputs.json', dict(inputs=identities, host=platform.platform(),
        logical_cpus=os.cpu_count(), initial_load_average=os.getloadavg(),
        free_bytes=shutil.disk_usage(args.output).free))
    results = []
    for index in range(args.attempts):
        result = attempt(args, args.output / f'attempt-{index:02}')
        results.append(result)
        save_json(args.output / 'results.json', results)
        print(f"attempt {index}: {result['outcome']}, boot {result.get('boot_awake_seconds', 0):.2f}s", flush=True)
        # Retain the first failure intact; avoid burying it under later passes or
        # filling host storage with several multi-GiB captures of the same stall.
        if result['outcome'] != 'pass':
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
