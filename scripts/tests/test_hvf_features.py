#!/usr/bin/env python3
"""Check elapsed-cycle and native guest-debug behavior on HVF, including SMP reset."""
import argparse
from pathlib import Path
import subprocess
import termios
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest

ROOT = Path(__file__).resolve().parents[2]
TRANSITION_SECONDS = 15  # includes bounded vCPU scheduling and CPU_ON handoff


def terminal_restored(guest):
    after = termios.tcgetattr(guest.slave)
    before = list(guest.before)
    # Darwin's PENDIN is transient input bookkeeping, not a terminal mode change.
    after[3] &= ~termios.PENDIN
    before[3] &= ~termios.PENDIN
    assert after == before, 'terminal settings not restored'


def lifecycle(binary, image, ready, cpus):
    command = [str(binary), '--backend', 'hvf', '--pmu', 'cycles',
               '--image', str(ROOT / 'build/guests' / image), '--timeout-ms', '60000']
    if cpus > 1:
        command += ['--machine', 'virt-aarch64-v2', '--cpus', str(cpus)]
    guest = Guest(command, tty=True)
    expected = ready
    try:
        guest.expect(ready, timeout=TRANSITION_SECONDS)
        if image in ('hvf_cycles.elf', 'hvf_clocks.elf'):
            before_pause = b's' if image == 'hvf_cycles.elf' else b'c'
            guest.send(before_pause)
            guest.expect(before_pause + b'\n')
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True)
            time.sleep(0.15)  # substantially exceeds the guest's ordinary read interval
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True)
            start = len(guest.stdout)
            guest.send(b'c')
            guest.expect(b'c\n', start=start)  # counters agree after offset changes
            expected += before_pause + b'\nc\n'
        for reset in (b'\x01r', b'r'):
            start = len(guest.stdout)
            guest.send(reset)
            guest.expect(ready, start=start, timeout=TRANSITION_SECONDS)
            expected += ready
        guest.send(b'q')
        guest.finish()
        assert bytes(guest.stdout) == expected, guest.stdout
        terminal_restored(guest)
    finally:
        prefix = ROOT / 'build' / f'{binary.parent.name}-{Path(image).stem}'
        prefix.with_suffix('.log').write_bytes(guest.stdout)
        prefix.with_suffix('.err').write_bytes(guest.stderr)
        guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve()
    denied = subprocess.run([str(binary), '--pmu', 'cycles', '--backend', 'interp',
                             '--image', 'missing.elf'], capture_output=True, timeout=TRANSITION_SECONDS)
    assert denied.returncode == 2 and b'cycles requires --backend hvf' in denied.stderr, denied
    debug = subprocess.run([str(binary), '--backend', 'hvf', '--image',
                            str(ROOT / 'build/guests/hvf_debug_enable.elf'), '--timeout-ms', '10000'],
                           capture_output=True, timeout=TRANSITION_SECONDS)
    assert debug.returncode == 0 and debug.stdout == b'D\n' and not debug.stderr, debug
    for image, diagnostic in (
            ('hvf_debug_step_io.elf', b'single-step of host-emulated instructions'),
            ('hvf_debug_watch_io.elf', b'MMIO with enabled guest watchpoints')):
        result = subprocess.run([str(binary), '--backend', 'hvf', '--image',
                                 str(ROOT / 'build/guests' / image), '--timeout-ms', '10000'],
                                capture_output=True, timeout=TRANSITION_SECONDS)
        # Both fixtures attempt to send X. Unsupported debug behavior must fail
        # before the device side effect, not silently skip the expected event.
        assert result.returncode == 1 and not result.stdout and diagnostic in result.stderr, result
    # The guest enforces two seconds. Allow the old ~10-second regression to
    # report F itself, with a 20-second VM limit and five seconds of host grace.
    scheduling = subprocess.run([str(binary), '--backend', 'hvf', '--pmu', 'cycles',
                                 '--machine', 'virt-aarch64-v2', '--cpus', '2',
                                 '--image', str(ROOT / 'build/guests/hvf_pmu_scheduling.elf'),
                                 '--timeout-ms', '20000'], capture_output=True, timeout=25)
    assert scheduling.returncode == 0 and scheduling.stdout == b'P\n' and not scheduling.stderr, scheduling
    lifecycle(binary, 'hvf_cycles.elf', b'C\n', 1)
    lifecycle(binary, 'hvf_clocks.elf', b'K\n', 2)
    for cpus in (2, 4):
        lifecycle(binary, f'hvf_state{cpus}.elf', b'S\n', cpus)
    print('HVF cycles/debug: counter/permissions/overflow/pause, hardware exceptions, scheduling, CPU_ON isolation, host/guest reset PASS')


if __name__ == '__main__':
    main()
